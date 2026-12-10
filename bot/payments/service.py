"""
付费订单服务（P3）：下单 start_order、到账处理 handle_paid、查单确认 confirm_by_query（供 P4 对账）、开通钩子注册表。

时钟：订单的 created_at / paid_at / expired_at 与 emby 表的 cr/ex、scheduler 一样使用 datetime.now()（进程本地时间、naive），
超时判断也用同一时钟。部署时须统一进程时区（Dockerfile 已设 TZ=Asia/Shanghai；裸机/systemd 部署需自行保证）。

事务与钩子：handle_paid 在一个事务里 SELECT ... FOR UPDATE 锁单、核对金额、迁移状态并提交；提交之后先发「已收到付款」
私聊通知（P4），再调用开通钩子。两者都只在本次真正迁移为 paid 时执行一次（幂等命中不执行），失败只记日志，不回滚 paid
（订单停在 paid，由 P5 的补偿逻辑重试开通）。

日志：订单号、trade_no 等外部输入一律经 base.log_safe 转义后再写日志，防止换行伪造日志行。

下单限流（P5）：每个用户同时最多 MAX_PENDING_PER_USER 个未超时的 pending 订单，已有时直接返回该订单（复用下单时保存的
支付链接/二维码，reused=True）；另限制频率：同一用户 ORDER_MIN_INTERVAL_SECONDS 秒内最多新建 1 单、每小时最多
MAX_ORDERS_PER_HOUR 单。计数直接查 pay_order（按 tg 有索引），不用内存计数：重启不清零，也不需要额外的清理逻辑。
同一用户并发下单（连点按钮）由进程内的按用户 asyncio 锁串行化，避免两次检查都看到「没有 pending」。

trade_no 比对（P6 评审）：下单时已保存网关返回的 trade_no（set_order_payment）；到账时若回调/查单的 trade_no 与之不一致，
只记 warning、不阻断到账（金额、pid、签名已校验），并以到账时的 trade_no 覆盖（与 P5 行为一致）。
"""
import asyncio
import json
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Tuple

from bot import LOGGER
from bot.payments.base import CreateResult, PaymentConfigError, PaymentError, PaymentGateway, log_safe
from bot.payments.epay_gateway import PAY_TYPES, EpayGateway
from bot.payments.pricing import validate_days
from bot.sql_helper import Session
from bot.sql_helper import sql_order
from bot.sql_helper.sql_order import (KIND_REGISTER, ORDER_KINDS, STATUS_EXPIRED, STATUS_FULFILLED, STATUS_PAID,
                                      STATUS_PENDING, PayOrder)

SOURCE_NOTIFY = "notify"
SOURCE_RECONCILE = "reconcile"
SOURCES = (SOURCE_NOTIFY, SOURCE_RECONCILE)

# handle_paid / confirm_by_query 的结果
RESULT_PAID = "paid"                # 本次把订单迁移为 paid（并已调用开通钩子）
RESULT_DUPLICATE = "duplicate"      # 订单已是 paid/fulfilled，幂等返回，不重复开通
RESULT_NOT_FOUND = "not_found"
RESULT_AMOUNT_MISMATCH = "amount_mismatch"
RESULT_PID_MISMATCH = "pid_mismatch"
RESULT_NOT_PAID = "not_paid"        # 查单显示未支付
RESULT_ERROR = "error"              # 数据库等内部错误，可重试
OK_RESULTS = (RESULT_PAID, RESULT_DUPLICATE)

# 开通钩子的返回值（P6）：订单需要用户提供信息（购买注册要用户输入用户名/密码/安全码）才能开通，本次只发了提醒。
# 对账的补偿重试据此把这次调用计为「提醒」而不是「开通成功」，到达次数上限时转人工。
FULFILL_AWAITING_INPUT = "awaiting_input"

# 原始回调/查单参数入库前去掉的字段（大小写不敏感）
_RAW_EXCLUDED = ("sign", "sign_type", "key")

Fulfiller = Callable[[PayOrder], Awaitable[Any]]
_fulfillers: Dict[str, Fulfiller] = {}

# 下单限流（P5）
MAX_PENDING_PER_USER = 1
ORDER_MIN_INTERVAL_SECONDS = 60
MAX_ORDERS_PER_HOUR = 5

PaidNotifier = Callable[[PayOrder], Awaitable[Any]]
UserMessenger = Callable[[int, str], Awaitable[Any]]
# 到账通知的超时：Pyrogram 遇到 FloodWait 会就地等待，不能让它拖住后面的开通钩子
NOTIFY_TIMEOUT_SECONDS = 15


def _pay_config():
    # 延迟读取 bot.pay，便于测试替换配置，也避免导入期依赖 config.json
    import bot
    return bot.pay


# 当前付费配置（面板等外部模块用）。
def pay_config():
    return _pay_config()


# 注册某类订单（register / renew）付款成功后的开通协程；同一 kind 重复注册以后者为准。P5/P6 调用。
def register_fulfiller(kind: str, fn: Fulfiller) -> None:
    if kind not in ORDER_KINDS:
        raise ValueError(f"未知订单类型: {kind!r}")
    _fulfillers[kind] = fn


def unregister_fulfiller(kind: str) -> None:
    _fulfillers.pop(kind, None)


def get_fulfiller(kind: str) -> Optional[Fulfiller]:
    return _fulfillers.get(kind)


# 「已收到付款」私聊通知文案。只确认收款，不承诺已开通（开通由 P5/P6 的钩子负责，可能失败后补偿）。
def paid_notice_text(order: PayOrder) -> str:
    return (f"已收到付款\n订单号：{order.out_trade_no}\n金额：{order.amount} 元\n"
            f"正在为你处理，结果会另行通知。")


async def _default_paid_notifier(order: PayOrder) -> None:
    from bot import bot as client  # 延迟导入：测试和导入期不创建 Pyrogram Client
    await client.send_message(order.tg, paid_notice_text(order))


_paid_notifier: Optional[PaidNotifier] = _default_paid_notifier


# 替换到账通知函数（测试注入假发送函数；传 None 关闭通知）。返回原来的函数，便于恢复。
def set_paid_notifier(fn: Optional[PaidNotifier]) -> Optional[PaidNotifier]:
    global _paid_notifier
    old, _paid_notifier = _paid_notifier, fn
    return old


async def _default_user_messenger(tg: int, text: str) -> None:
    from bot import bot as client  # 延迟导入：测试和导入期不创建 Pyrogram Client
    await client.send_message(tg, text)


_user_messenger: Optional[UserMessenger] = _default_user_messenger


# 替换通用私聊发送函数（开通结果通知等，P5）。测试注入假函数；传 None 关闭。返回原函数。
def set_user_messenger(fn: Optional[UserMessenger]) -> Optional[UserMessenger]:
    global _user_messenger
    old, _user_messenger = _user_messenger, fn
    return old


# 私聊用户一条消息：带超时（FloodWait 会就地等待），失败只记 warning，返回是否发送成功。
async def send_user_message(tg: int, text: str, what: str = "") -> bool:
    fn = _user_messenger
    if fn is None:
        return False
    try:
        await asyncio.wait_for(fn(tg, text), timeout=NOTIFY_TIMEOUT_SECONDS)
        return True
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"私聊通知发送失败 tg={tg} {what}: {type(e).__name__}: {log_safe(e, 200)}")
        return False


# 原始参数脱敏并序列化为 JSON：去掉 sign、sign_type 和任何名为 key 的字段。
def sanitize_raw(params: Mapping[str, Any]) -> str:
    clean = {str(k): v for k, v in params.items() if str(k).lower() not in _RAW_EXCLUDED}
    return json.dumps(clean, ensure_ascii=False, sort_keys=True, default=str)


def build_notify_url(notify_domain: str) -> str:
    domain = (notify_domain or "").strip()
    for prefix in ("https://", "http://"):
        if domain.lower().startswith(prefix):
            domain = domain[len(prefix):]
    domain = domain.strip("/")
    if not domain:
        raise PaymentConfigError("pay.notify_domain 未配置")
    return f"https://{domain}/pay/notify"


def _order_name(kind: str, days: int) -> str:
    return f"Emby {'注册' if kind == KIND_REGISTER else '续期'} {days} 天"


def _to_money(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, (bool, float)):
        return None
    try:
        money = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return money if money.is_finite() else None


@dataclass(frozen=True)
class StartedOrder:
    out_trade_no: str
    amount: Decimal
    result: CreateResult
    # P5：面板展示用。reused=True 表示用户已有未超时的待支付订单，返回的是那一单（天数/支付方式可能与本次请求不同）
    days: int = 0
    pay_type: Optional[str] = None
    expire_at: Optional[datetime] = None
    reused: bool = False


class OrderLimitError(PaymentError):
    """下单被限流（已有待支付订单但无法复用，或下单过于频繁）。消息可直接展示给用户。"""


_order_locks: "OrderedDict[int, asyncio.Lock]" = OrderedDict()
_MAX_ORDER_LOCKS = 1024


# 按用户的下单锁（进程内）。超过上限时淘汰未持有的旧锁，避免字典无限增长。
def _order_lock(tg: int) -> asyncio.Lock:
    lock = _order_locks.get(tg)
    if lock is None:
        lock = _order_locks[tg] = asyncio.Lock()
        if len(_order_locks) > _MAX_ORDER_LOCKS:
            for uid in [u for u, lk in _order_locks.items() if not lk.locked() and u != tg]:
                if len(_order_locks) <= _MAX_ORDER_LOCKS:
                    break
                _order_locks.pop(uid, None)
    else:
        _order_locks.move_to_end(tg)
    return lock


def _reuse_or_limit(tg: int, pay, now: datetime) -> Optional[StartedOrder]:
    """已有未超时 pending 时返回可复用的订单；无法复用或频率超限时抛 OrderLimitError；可以新建时返回 None。"""
    expire = timedelta(minutes=pay.order_expire_minutes)
    active = sql_order.get_active_pending_orders(tg, now - expire)
    if len(active) >= MAX_PENDING_PER_USER:
        latest = active[0]
        expire_at = latest.created_at + expire
        if latest.pay_kind and latest.pay_value:
            result = CreateResult(trade_no=latest.trade_no or "", kind=latest.pay_kind, value=latest.pay_value)
            return StartedOrder(out_trade_no=latest.out_trade_no, amount=latest.amount, result=result,
                                days=latest.days, pay_type=latest.pay_type, expire_at=expire_at, reused=True)
        minutes = max(1, int((expire_at - now).total_seconds() // 60) + 1)
        raise OrderLimitError(f"你有一笔订单正在创建或待支付，请先完成支付，或约 {minutes} 分钟后订单过期再试")
    count, latest_at = sql_order.get_order_stats_since(tg, now - timedelta(hours=1))
    if latest_at is not None and (now - latest_at).total_seconds() < ORDER_MIN_INTERVAL_SECONDS:
        wait = ORDER_MIN_INTERVAL_SECONDS - int((now - latest_at).total_seconds())
        raise OrderLimitError(f"下单太频繁，请 {max(wait, 1)} 秒后再试")
    if count >= MAX_ORDERS_PER_HOUR:
        raise OrderLimitError(f"一小时内最多下单 {MAX_ORDERS_PER_HOUR} 次，请稍后再试")
    return None


# 下单：校验开关和天数 → 限流（已有待支付订单时直接返回它）→ 建 pending 订单 → 调网关 → 保存支付链接。
# 网关失败时把订单置为 expired 后抛出原异常（不留 pending 垃圾单）。
# 参数非法抛 ValueError；配置/开关问题抛 PaymentConfigError；限流抛 OrderLimitError；网关失败抛 PaymentGatewayError；
# 建单失败抛 PaymentError。
async def start_order(tg: int, kind: str, days, pay_type: str, clientip: str,
                      gateway: Optional[PaymentGateway] = None) -> StartedOrder:
    pay = _pay_config()
    if not pay.status:
        raise PaymentConfigError("付费功能未开启")
    if kind not in ORDER_KINDS:
        raise ValueError(f"未知订单类型: {kind!r}")
    if pay_type not in PAY_TYPES:
        raise ValueError(f"不支持的支付方式: {pay_type!r}")
    days = validate_days(days, pay.min_days, pay.max_days)
    notify_url = build_notify_url(pay.notify_domain)
    gateway = gateway or EpayGateway.from_config(pay)  # 配置不完整在建单前就失败

    async with _order_lock(tg):
        now = datetime.now()
        reused = _reuse_or_limit(tg, pay, now)
        if reused is not None:
            LOGGER.info(f"用户已有待支付订单，复用 out_trade_no={log_safe(reused.out_trade_no)} tg={tg}")
            return reused
        return await _create_and_submit(tg, kind, days, pay_type, clientip, pay, gateway, notify_url)


async def _create_and_submit(tg: int, kind: str, days: int, pay_type: str, clientip: str, pay,
                             gateway: PaymentGateway, notify_url: str) -> StartedOrder:
    order = sql_order.create_order(tg, kind, days, pay.unit_price)
    if order is None:
        raise PaymentError("创建订单失败")
    out_trade_no = order.out_trade_no
    try:
        result = await gateway.create_order(out_trade_no=out_trade_no, pay_type=pay_type,
                                            name=_order_name(kind, days), amount=order.amount,
                                            notify_url=notify_url, clientip=clientip)
    except Exception as e:
        # 没有单独的 failed 状态：expired 已表示「未支付关闭」，且若网关其实已建单、用户仍付了款，
        # 回调还能走 expired -> paid 不丢单。新增状态需要迁移，收益不大。
        closed = sql_order.mark_order_expired(out_trade_no)
        LOGGER.warning(f"网关下单失败，订单置为 expired={closed} out_trade_no={log_safe(out_trade_no)}: {type(e).__name__}")
        raise
    # 保存失败不影响本次支付，只是之后无法复用链接（用户会被提示等待订单过期）
    sql_order.set_order_payment(out_trade_no, result.trade_no, pay_type, result.kind, result.value)
    LOGGER.info(f"下单成功 out_trade_no={log_safe(out_trade_no)} tg={tg} kind={kind} days={days} amount={order.amount}")
    return StartedOrder(out_trade_no=out_trade_no, amount=order.amount, result=result, days=days, pay_type=pay_type,
                        expire_at=order.created_at + timedelta(minutes=pay.order_expire_minutes))


# P6 评审：到账时比对下单时保存的网关 trade_no。不一致只记 warning、不阻断到账——金额、pid、签名都已校验，
# 订单号也匹配；trade_no 不一致更可能是网关重新建单/换通道，拒收会让已付款的用户开不了通。两边任一为空时不比对。
def _check_trade_no(order: PayOrder, trade_no: Optional[str], source: str) -> bool:
    saved = order.trade_no
    if not saved or not trade_no or str(trade_no) == str(saved):
        return True
    LOGGER.warning(f"到账 trade_no 与下单时网关返回的不一致（不阻断到账）out_trade_no={log_safe(order.out_trade_no)} "
                   f"source={source} saved={log_safe(saved)} got={log_safe(trade_no)}")
    return False


# 事务内：锁单 → 核对金额 → 迁移为 paid → 提交。返回 (结果, 提交后的订单快照)。
def _mark_paid_tx(out_trade_no: str, trade_no: Optional[str], money: Decimal, pay_type: Optional[str],
                  notify_raw: Optional[str], source: str) -> Tuple[str, Optional[PayOrder]]:
    with Session() as session:
        try:
            order = sql_order.get_order_for_update(session, out_trade_no)
            if order is None:
                session.rollback()
                return RESULT_NOT_FOUND, None
            if money != order.amount:
                session.rollback()
                LOGGER.warning(f"到账金额不符 out_trade_no={log_safe(out_trade_no)} source={source} "
                               f"money={money} amount={order.amount}")
                return RESULT_AMOUNT_MISMATCH, None
            _check_trade_no(order, trade_no, source)
            status = order.status
            if status in (STATUS_PAID, STATUS_FULFILLED):
                session.rollback()
                return RESULT_DUPLICATE, None
            values = dict(trade_no=trade_no, pay_type=pay_type, notify_raw=notify_raw, session=session)
            if status == STATUS_PENDING:
                ok = sql_order.mark_order_paid(out_trade_no, **values)
            elif status == STATUS_EXPIRED:
                LOGGER.warning(f"已过期订单收到到账确认，转为 paid out_trade_no={log_safe(out_trade_no)} source={source}")
                ok = sql_order.mark_expired_order_paid(out_trade_no, **values)
            else:
                ok = False
            if not ok:
                session.rollback()
                LOGGER.error(f"订单状态迁移失败 out_trade_no={log_safe(out_trade_no)} status={status} source={source}")
                return RESULT_ERROR, None
            session.commit()
            session.refresh(order)
            session.expunge(order)
            return RESULT_PAID, order
        except Exception as e:
            session.rollback()
            LOGGER.error(f"到账处理异常 out_trade_no={log_safe(out_trade_no)} source={source}: "
                         f"{type(e).__name__}: {log_safe(e, 200)}")
            return RESULT_ERROR, None


async def _run_paid_notifier(order: PayOrder, source: str) -> None:
    fn = _paid_notifier
    if fn is None:
        return
    try:
        await asyncio.wait_for(fn(order), timeout=NOTIFY_TIMEOUT_SECONDS)
    except Exception as e:  # noqa: BLE001  通知失败不影响订单状态
        LOGGER.warning(f"到账通知发送失败 out_trade_no={log_safe(order.out_trade_no)} tg={order.tg} source={source}: "
                       f"{type(e).__name__}: {log_safe(e, 200)}")


async def _run_fulfiller(order: PayOrder, source: str) -> None:
    fn = _fulfillers.get(order.kind)
    if fn is None:
        LOGGER.info(f"订单已付款，{order.kind} 尚未注册开通钩子 out_trade_no={log_safe(order.out_trade_no)} source={source}")
        return
    try:
        await fn(order)
    except Exception as e:  # noqa: BLE001  钩子失败不能回滚 paid
        LOGGER.error(f"开通钩子失败，订单保持 paid 待补偿 out_trade_no={log_safe(order.out_trade_no)} kind={order.kind}: "
                     f"{type(e).__name__}: {log_safe(e, 200)}")


# 到账处理（回调与对账共用）：金额一致时 pending/expired -> paid，提交后发到账通知、调用开通钩子；已 paid/fulfilled 幂等返回。
# notify_raw 传原始参数 dict 时会先脱敏；传 str 视为已脱敏。返回 RESULT_* 之一。
async def handle_paid(out_trade_no: str, trade_no: Optional[str], money: Any, pay_type: Optional[str],
                      notify_raw: Any, source: str) -> str:
    if source not in SOURCES:
        raise ValueError(f"未知来源: {source!r}")
    if not out_trade_no:
        return RESULT_NOT_FOUND
    amount = _to_money(money)
    if amount is None:
        LOGGER.warning(f"到账金额不合法 out_trade_no={log_safe(out_trade_no)} source={source}")
        return RESULT_AMOUNT_MISMATCH
    raw = sanitize_raw(notify_raw) if isinstance(notify_raw, Mapping) else notify_raw
    # 同步数据库操作放到线程里，等行锁时不阻塞事件循环
    result, order = await asyncio.to_thread(_mark_paid_tx, out_trade_no, trade_no, amount, pay_type, raw, source)
    LOGGER.info(f"到账处理 out_trade_no={log_safe(out_trade_no)} source={source} result={result}")
    if result == RESULT_PAID and order is not None:
        await _run_paid_notifier(order, source)
        await _run_fulfiller(order, source)
    return result


# 主动查单确认到账（P4 对账用）：查单 paid、返回 pid == 配置 pid、money == 订单 amount 全部满足才走 handle_paid(reconcile)。
async def confirm_by_query(out_trade_no: str, gateway: Optional[PaymentGateway] = None) -> str:
    pay = _pay_config()
    order = sql_order.get_order(out_trade_no)
    if order is None:
        return RESULT_NOT_FOUND
    gateway = gateway or EpayGateway.from_config(pay)
    q = await gateway.query_order(out_trade_no)
    if not q.paid:  # QueryResult.paid 由 is_query_paid（status == 1）得出
        return RESULT_NOT_PAID
    returned_pid = q.raw.get("pid")
    if returned_pid is None or str(returned_pid) != str(pay.pid):
        LOGGER.warning(f"查单返回 pid 与配置不符，不改订单 out_trade_no={log_safe(out_trade_no)} pid={returned_pid!r}")
        return RESULT_PID_MISMATCH
    if q.money is None or q.money != order.amount:
        LOGGER.warning(f"查单金额与订单不符，不改订单 out_trade_no={log_safe(out_trade_no)} "
                       f"money={q.money} amount={order.amount}")
        return RESULT_AMOUNT_MISMATCH
    return await handle_paid(out_trade_no, q.trade_no, q.money, q.pay_type, q.raw, SOURCE_RECONCILE)


# ---------- 用户取消待支付订单（P7） ----------

CANCEL_OK = "cancelled"            # pending -> expired
CANCEL_PAID = "paid"               # 查单发现已付款，已走到账流程（或之前已到账），不能取消
CANCEL_NOT_FOUND = "not_found"     # 订单不存在或不属于该用户
CANCEL_NOT_PENDING = "not_pending"  # 订单已不是 pending（已过期、已取消、已付款）
CANCEL_UNKNOWN = "unknown"         # 查单失败或金额/pid 不符，无法确认未付款，本次不取消


# 用户主动取消自己的待支付订单。先查一次单：已付款就走到账流程（confirm_by_query → handle_paid，复用幂等和开通钩子）
# 并拒绝取消；查单失败或金额/pid 不符时不取消（宁可让订单按时过期，也不把可能已付款的订单关掉）；确认未付款才用
# 带状态条件的 UPDATE 把 pending 改为 expired。即使取消后用户才付款，回调或对账（过期窗口内）仍会走 expired -> paid，不丢单。
# 返回 (CANCEL_*, 订单快照)。
async def cancel_order(tg: int, out_trade_no: str,
                       gateway: Optional[PaymentGateway] = None) -> Tuple[str, Optional[PayOrder]]:
    order = await asyncio.to_thread(sql_order.get_order, out_trade_no)
    if order is None or order.tg != tg:
        return CANCEL_NOT_FOUND, None
    if order.status in (STATUS_PAID, STATUS_FULFILLED):
        return CANCEL_PAID, order
    if order.status != STATUS_PENDING:
        return CANCEL_NOT_PENDING, order
    try:
        result = await confirm_by_query(out_trade_no, gateway=gateway)
    except Exception as e:  # noqa: BLE001  查单失败：无法确认未付款，不取消
        LOGGER.warning(f"取消订单前查单失败，不取消 out_trade_no={log_safe(out_trade_no)} tg={tg}: {type(e).__name__}")
        return CANCEL_UNKNOWN, order
    if result in OK_RESULTS:
        LOGGER.info(f"用户取消订单时查单发现已付款 out_trade_no={log_safe(out_trade_no)} tg={tg} result={result}")
        return CANCEL_PAID, order
    if result != RESULT_NOT_PAID:
        return CANCEL_UNKNOWN, order
    if await asyncio.to_thread(sql_order.mark_order_expired, out_trade_no):
        LOGGER.info(f"用户取消订单 out_trade_no={log_safe(out_trade_no)} tg={tg}")
        return CANCEL_OK, order
    # 条件 UPDATE 没命中：查单之后状态被回调/对账改了，以最新状态为准
    latest = await asyncio.to_thread(sql_order.get_order, out_trade_no)
    if latest is not None and latest.status in (STATUS_PAID, STATUS_FULFILLED):
        return CANCEL_PAID, latest
    return CANCEL_NOT_PENDING, latest or order


def cancel_result_text(result: str, order: Optional[PayOrder]) -> str:
    no = order.out_trade_no if order is not None else ""
    return {
        CANCEL_OK: f"✅ 订单已取消\n订单号：`{no}`\n如已在支付页面付款，请联系管理员并提供订单号。",
        CANCEL_PAID: f"💰 该订单已付款，不能取消，正在为你处理（结果会另行通知）。\n订单号：`{no}`",
        CANCEL_NOT_FOUND: "⚠️ 没有找到这笔订单。",
        CANCEL_NOT_PENDING: f"ℹ️ 该订单已不是待支付状态（已过期或已取消），无需取消。\n订单号：`{no}`",
        CANCEL_UNKNOWN: f"⚠️ 暂时无法确认支付状态，本次没有取消。请稍后再试；未支付的订单到期会自动关闭。\n订单号：`{no}`",
    }.get(result, "⚠️ 取消失败，请稍后再试。")
