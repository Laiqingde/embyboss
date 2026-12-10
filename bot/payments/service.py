"""
付费订单服务（P3）：下单 start_order、到账处理 handle_paid、查单确认 confirm_by_query（供 P4 对账）、开通钩子注册表。

时钟：订单的 created_at / paid_at / expired_at 与 emby 表的 cr/ex、scheduler 一样使用 datetime.now()（进程本地时间、naive），
超时判断也用同一时钟。部署时须统一进程时区（Dockerfile 已设 TZ=Asia/Shanghai；裸机/systemd 部署需自行保证）。

事务与钩子：handle_paid 在一个事务里 SELECT ... FOR UPDATE 锁单、核对金额、迁移状态并提交；提交之后先发「已收到付款」
私聊通知（P4），再调用开通钩子。两者都只在本次真正迁移为 paid 时执行一次（幂等命中不执行），失败只记日志，不回滚 paid
（订单停在 paid，由 P5 的补偿逻辑重试开通）。

日志：订单号、trade_no 等外部输入一律经 base.log_safe 转义后再写日志，防止换行伪造日志行。
"""
import asyncio
import json
from dataclasses import dataclass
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

# 原始回调/查单参数入库前去掉的字段（大小写不敏感）
_RAW_EXCLUDED = ("sign", "sign_type", "key")

Fulfiller = Callable[[PayOrder], Awaitable[Any]]
_fulfillers: Dict[str, Fulfiller] = {}

PaidNotifier = Callable[[PayOrder], Awaitable[Any]]
# 到账通知的超时：Pyrogram 遇到 FloodWait 会就地等待，不能让它拖住后面的开通钩子
NOTIFY_TIMEOUT_SECONDS = 15


def _pay_config():
    # 延迟读取 bot.pay，便于测试替换配置，也避免导入期依赖 config.json
    import bot
    return bot.pay


# 注册某类订单（register / renew）付款成功后的开通协程；同一 kind 重复注册以后者为准。P5/P6 调用。
def register_fulfiller(kind: str, fn: Fulfiller) -> None:
    if kind not in ORDER_KINDS:
        raise ValueError(f"未知订单类型: {kind!r}")
    _fulfillers[kind] = fn


def unregister_fulfiller(kind: str) -> None:
    _fulfillers.pop(kind, None)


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


# 下单：校验开关和天数 → 建 pending 订单 → 调网关。网关失败时把订单置为 expired 后抛出原异常（不留 pending 垃圾单）。
# 参数非法抛 ValueError；配置/开关问题抛 PaymentConfigError；网关失败抛 PaymentGatewayError；建单失败抛 PaymentError。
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
    LOGGER.info(f"下单成功 out_trade_no={log_safe(out_trade_no)} tg={tg} kind={kind} days={days} amount={order.amount}")
    return StartedOrder(out_trade_no=out_trade_no, amount=order.amount, result=result)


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
