"""
付费功能的管理员逻辑（P7）：支付设置的校验与写回、打开开关前的检查、按订单号查单、需人工处理的订单列表、重试开通。
不依赖 Pyrogram，便于单测；Telegram 交互在 bot/modules/panel/pay_admin_panel.py（只对 owner/admins 开放）。

约束：
- 面板只改 status、unit_price、min_days、max_days、order_expire_minutes；不显示、不修改 key（只显示「已配置/未配置」）。
  写回走 config.save_config()，Pay 的序列化器保证 key 以明文写回而不是 **********。
- 校验与 Pay 模型的校验器一致：改一个字段时用「当前配置 + 新值」重新构造 Pay 做一次完整校验，避免出现
  min_days > max_days 这类组合非法的配置。写盘失败时回滚内存里的值。
- 回显和日志不出现 key：订单详情、查单结果只列出固定字段，不输出网关原始响应；异常只显示类型名和已脱敏的信息
  （EpayGateway 的异常文本本身不含 key，见 base.PaymentError）。
"""
import asyncio
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Callable, List, Optional, Tuple

from bot import LOGGER
from bot.payments import service
from bot.payments.base import log_safe
from bot.payments.epay_gateway import EpayGateway
from bot.schemas.schemas import Pay
from bot.sql_helper import sql_order
from bot.sql_helper.sql_order import PayOrder, STATUS_PAID

# 面板可修改的字段 -> 显示名
SETTING_FIELDS = {
    "unit_price": "单价（元/天）",
    "min_days": "最少天数",
    "max_days": "最多天数",
    "order_expire_minutes": "订单有效分钟数",
}
MAX_EXPIRE_MINUTES = 1440
_PRICE_RE = re.compile(r"^\d+(\.\d{1,2})?$")

ORDER_NO_RE = re.compile(r"^[0-9A-Za-z]{1,64}$")
ATTENTION_LIMIT = 30

KIND_NAMES = {"register": "注册", "renew": "续期"}
STATUS_NAMES = {"pending": "待支付", "paid": "已付款未开通", "fulfilled": "已开通", "expired": "已过期/已取消"}


# ---------- 支付设置 ----------

def _parse_int(text: str, name: str) -> int:
    t = (text or "").strip()
    if not t.isdigit():
        raise ValueError(f"{name}必须是正整数")
    return int(t)


# 解析并校验面板输入的新值；不合法抛 ValueError（文案可直接给管理员看）。不修改 pay。
def parse_setting(pay, field: str, text: str):
    if field not in SETTING_FIELDS:
        raise ValueError(f"不支持修改的字段：{field}")
    t = (text or "").strip()
    if field == "unit_price":
        if not _PRICE_RE.match(t):
            raise ValueError("单价必须是大于 0 的数字，最多 2 位小数，例如 0.5 或 1.20")
        try:
            value = Decimal(t)
        except InvalidOperation:
            raise ValueError("单价格式不正确") from None
        if value <= 0:
            raise ValueError("单价必须大于 0")
    elif field == "min_days":
        value = _parse_int(t, "最少天数")
        if value < 1:
            raise ValueError("最少天数必须 >= 1")
        if value > pay.max_days:
            raise ValueError(f"最少天数不能大于当前最多天数（{pay.max_days}），请先调大最多天数")
    elif field == "max_days":
        value = _parse_int(t, "最多天数")
        if value < pay.min_days:
            raise ValueError(f"最多天数不能小于当前最少天数（{pay.min_days}）")
    else:
        value = _parse_int(t, "订单有效分钟数")
        if not 1 <= value <= MAX_EXPIRE_MINUTES:
            raise ValueError(f"订单有效分钟数必须在 1–{MAX_EXPIRE_MINUTES} 之间")
    # 与 config.json 加载时的校验保持一致（金额上限、2 位小数、天数组合等）
    data = pay.model_dump()
    data[field] = value
    try:
        checked = Pay.model_validate(data)
    except Exception as e:  # pydantic.ValidationError
        raise ValueError(f"配置校验失败：{_first_error(e)}") from None
    return getattr(checked, field)


def _first_error(e: Exception) -> str:
    errors = getattr(e, "errors", None)
    if callable(errors):
        try:
            return str(errors()[0].get("msg", ""))
        except Exception:  # noqa: BLE001
            pass
    return type(e).__name__


# 校验后写入内存配置并保存到 config.json；保存失败时恢复原值并抛出。返回新值。
def apply_setting(pay, field: str, text: str, save: Callable[[], None]):
    value = parse_setting(pay, field, text)
    old = getattr(pay, field)
    setattr(pay, field, value)
    try:
        save()
    except Exception:
        setattr(pay, field, old)
        raise
    LOGGER.info(f"【支付设置】{field}: {old} -> {value}")
    return value


def _key_configured(pay) -> bool:
    key = getattr(pay, "key", None)
    if key is None:
        return False
    secret = key.get_secret_value() if hasattr(key, "get_secret_value") else str(key)
    return bool(secret and secret.strip())


# 打开付费开关前的检查：返回缺少/不合格的项目（空列表表示可以打开）。
def enable_missing(pay, api) -> List[str]:
    missing = []
    url = (pay.gateway_url or "").strip()
    if not url:
        missing.append("pay.gateway_url（易支付网关地址）")
    elif not url.lower().startswith("https://"):
        missing.append("pay.gateway_url 必须是 https:// 开头（查单时商户密钥在请求参数里）")
    if not (str(pay.pid).strip() if pay.pid is not None else ""):
        missing.append("pay.pid（商户 ID）")
    if not _key_configured(pay):
        missing.append("pay.key（商户密钥）")
    if not (pay.notify_domain or "").strip():
        missing.append("pay.notify_domain（公网 HTTPS 回调域名）")
    if not getattr(api, "status", False):
        missing.append("api.status（支付回调 /pay/notify 由内置 Web 服务接收，需要开启）")
    return missing


# 切换付费总开关。打开前检查配置，缺项时拒绝并返回 (False, 提示)；保存失败时恢复原值并抛出。
def toggle_status(pay, api, save: Callable[[], None]) -> Tuple[bool, str]:
    if not pay.status:
        missing = enable_missing(pay, api)
        if missing:
            return False, "无法打开付费功能，以下配置缺失或不合格：\n" + "\n".join(f"- {m}" for m in missing) + \
                "\n\n请在 config.json 中补齐后重启 Bot，再来打开。"
    old = pay.status
    pay.status = not old
    try:
        save()
    except Exception:
        pay.status = old
        raise
    LOGGER.info(f"【支付设置】status: {old} -> {pay.status}")
    if pay.status:
        return True, "✅ 已打开付费功能"
    return True, ("❎ 已关闭付费功能：面板不再显示购买按钮，对账与补偿暂停。\n"
                  "已付款未开通的订单请在「需人工处理订单」或 /pay_order 中跟进。")


def settings_text(pay, api) -> str:
    def mark(ok):
        return "✅" if ok else "❌"
    return ("💳 **支付设置**\n\n"
            f"付费功能：{'✅ 已开启' if pay.status else '❎ 已关闭'}\n"
            f"单价：{pay.unit_price} 元/天\n"
            f"可购买天数：{pay.min_days}–{pay.max_days} 天\n"
            f"订单有效期：{pay.order_expire_minutes} 分钟\n\n"
            f"**接入配置**（只能在 config.json 中修改）\n"
            f"{mark(bool((pay.gateway_url or '').strip()))} gateway_url\n"
            f"{mark(bool(pay.pid))} pid\n"
            f"{mark(_key_configured(pay))} key（{'已配置' if _key_configured(pay) else '未配置'}，不在此显示）\n"
            f"{mark(bool((pay.notify_domain or '').strip()))} notify_domain\n"
            f"{mark(getattr(api, 'status', False))} api.status")


# ---------- 查单 ----------

def _fmt_time(t: Optional[datetime]) -> str:
    return t.strftime("%Y-%m-%d %H:%M:%S") if t else "—"


def normalize_order_no(text: str) -> Optional[str]:
    t = (text or "").strip()
    return t if ORDER_NO_RE.match(t) else None


def can_retry_fulfill(order: Optional[PayOrder]) -> bool:
    from bot.payments.reconcile import MAX_FULFILL_ATTEMPTS
    return (order is not None and order.status == STATUS_PAID
            and (order.fulfill_attempts or 0) >= MAX_FULFILL_ATTEMPTS)


def order_detail_text(order: PayOrder) -> str:
    from bot.payments.reconcile import MAX_FULFILL_ATTEMPTS
    return (f"🧾 **订单详情**\n\n"
            f"订单号：`{order.out_trade_no}`\n"
            f"状态：{order.status}（{STATUS_NAMES.get(order.status, '未知')}）\n"
            f"TG：`{order.tg}`\n"
            f"类型：{order.kind}（{KIND_NAMES.get(order.kind, '未知')}）\n"
            f"天数：{order.days}\n"
            f"金额：{order.amount} 元（单价 {order.unit_price}）\n"
            f"支付方式：{order.pay_type or '—'}\n"
            f"网关 trade_no：`{order.trade_no or '—'}`\n"
            f"创建时间：{_fmt_time(order.created_at)}\n"
            f"支付时间：{_fmt_time(order.paid_at)}\n"
            f"开通时间：{_fmt_time(order.fulfilled_at)}\n"
            f"过期/取消时间：{_fmt_time(order.expired_at)}\n"
            f"补偿重试：{order.fulfill_attempts or 0}/{MAX_FULFILL_ATTEMPTS} 次"
            f"（最近 {_fmt_time(order.last_fulfill_at)}）")


# 向网关查单，返回给管理员看的文本。只读：不改订单（需要补单时由对账或回调处理，避免管理员误操作绕过金额/pid 校验）。
async def gateway_query_text(out_trade_no: str, gateway=None) -> str:
    pay = service.pay_config()
    order = sql_order.get_order(out_trade_no)
    try:
        gateway = gateway or EpayGateway.from_config(pay)
        q = await gateway.query_order(out_trade_no)
    except Exception as e:  # noqa: BLE001  异常文本不含 key（PaymentError 约定），仍做转义与截断
        LOGGER.warning(f"管理员查单失败 out_trade_no={log_safe(out_trade_no)}: {type(e).__name__}")
        return f"⚠️ 向网关查单失败：{type(e).__name__}: {log_safe(e, 200)}"
    returned_pid = q.raw.get("pid") if isinstance(q.raw, dict) else None
    pid_text = ("未返回（对账会视为不符，见 docs/known-issues.md）" if returned_pid is None
                else f"{returned_pid}（{'与配置一致' if str(returned_pid) == str(pay.pid) else '与配置不符'}）")
    money_text = "—" if q.money is None else str(q.money)
    if order is not None and q.money is not None:
        money_text += "（与订单一致）" if q.money == order.amount else f"（订单金额 {order.amount}，不符）"
    return (f"🔍 **网关实时状态**\n\n"
            f"订单号：`{out_trade_no}`\n"
            f"支付状态：{'已支付' if q.paid else '未支付'}（status={q.status}）\n"
            f"金额：{money_text}\n"
            f"网关 trade_no：`{q.trade_no or '—'}`\n"
            f"支付方式：{q.pay_type or '—'}\n"
            f"pid：{pid_text}\n\n"
            f"本操作只查询、不修改订单；已支付的订单由回调或定时对账自动处理。")


# ---------- 需人工处理的订单 ----------

def attention_orders(pay, now: Optional[datetime] = None) -> Tuple[List[PayOrder], List[PayOrder]]:
    """(超时仍停在 pending 的订单, 补偿重试达到上限的 paid 订单)。

    第一类的判定：创建超过「订单有效期 + 10 分钟」仍是 pending。对账在查单确认未付后会把超时 pending 置为 expired，
    所以停在 pending 的基本都是「查单已付但金额或 pid 不符」（对账有意不改它们）或「查单一直失败」的订单。
    没有新增字段记录不符原因，以免为此加迁移；具体原因请点「向网关查单」查看。
    """
    from bot.payments.reconcile import MAX_FULFILL_ATTEMPTS
    now = now or datetime.now()
    stuck_before = now - timedelta(minutes=pay.order_expire_minutes + 10)
    stuck = sql_order.get_stuck_pending_orders(stuck_before, limit=ATTENTION_LIMIT)
    gave_up = sql_order.get_gave_up_paid_orders(MAX_FULFILL_ATTEMPTS, limit=ATTENTION_LIMIT)
    return stuck, gave_up


def attention_text(stuck: List[PayOrder], gave_up: List[PayOrder]) -> str:
    lines = ["🧾 **需人工处理的订单**\n"]
    lines.append(f"**超时仍待支付（金额/pid 不符或查单失败）**：{len(stuck)} 笔")
    for o in stuck:
        lines.append(f"- `{o.out_trade_no}` tg={o.tg} {KIND_NAMES.get(o.kind, o.kind)} {o.days}天 "
                     f"{o.amount}元 创建 {_fmt_time(o.created_at)}")
    lines.append(f"\n**已付款、补偿重试已达上限**：{len(gave_up)} 笔")
    for o in gave_up:
        lines.append(f"- `{o.out_trade_no}` tg={o.tg} {KIND_NAMES.get(o.kind, o.kind)} {o.days}天 "
                     f"{o.amount}元 付款 {_fmt_time(o.paid_at)}")
    if len(stuck) >= ATTENTION_LIMIT or len(gave_up) >= ATTENTION_LIMIT:
        lines.append(f"\n（每类最多显示 {ATTENTION_LIMIT} 笔）")
    lines.append("\n发送 `/pay_order 订单号` 查看详情、向网关查单或重试开通。")
    return "\n".join(lines)


# ---------- 重试开通 ----------

RETRY_OK = "fulfilled"
RETRY_AWAITING = "awaiting_input"
RETRY_ALREADY = "already"
RETRY_NOT_ALLOWED = "not_allowed"
RETRY_NO_HOOK = "no_hook"
RETRY_FAILED = "failed"


async def retry_fulfill(out_trade_no: str) -> Tuple[str, str]:
    """管理员「重试开通」：只对补偿重试已达上限、仍是 paid 的订单生效。

    先用条件 UPDATE 把 fulfill_attempts 清零（仍是 paid 且次数已达上限才命中），再调用该类订单的开通钩子。
    钩子本身幂等（订单行锁 + 状态检查），与回调、对账并发也只开通一次。本次仍失败时订单保持 paid，
    因为次数已清零，补偿任务会按原来的退避重新自动重试最多 MAX_FULFILL_ATTEMPTS 次。返回 (RETRY_*, 给管理员的文本)。
    """
    from bot.payments.reconcile import MAX_FULFILL_ATTEMPTS
    order =await asyncio.to_thread(sql_order.get_order, out_trade_no)
    if not can_retry_fulfill(order):
        return RETRY_NOT_ALLOWED, "⚠️ 只有「已付款未开通、补偿重试已达上限」的订单可以重试开通。"
    fn = service.get_fulfiller(order.kind)
    if fn is None:
        return RETRY_NO_HOOK, f"⚠️ {order.kind} 类订单没有注册开通钩子。"
    if not await asyncio.to_thread(sql_order.reset_fulfill_attempts, out_trade_no, MAX_FULFILL_ATTEMPTS):
        return RETRY_NOT_ALLOWED, "⚠️ 订单状态已变化（可能刚被开通），请重新查看订单。"
    order = await asyncio.to_thread(sql_order.get_order, out_trade_no)
    LOGGER.info(f"【支付管理】管理员重试开通 out_trade_no={log_safe(out_trade_no)} kind={order.kind} tg={order.tg}")
    try:
        result = await fn(order)
    except Exception as e:  # noqa: BLE001
        LOGGER.error(f"【支付管理】重试开通失败，订单保持 paid out_trade_no={log_safe(out_trade_no)}: "
                     f"{type(e).__name__}: {log_safe(e, 200)}")
        return RETRY_FAILED, (f"❌ 重试开通失败：{type(e).__name__}: {log_safe(e, 200)}\n"
                              f"订单保持已付款，重试次数已清零，补偿任务会继续自动重试。")
    if result == service.FULFILL_AWAITING_INPUT:
        return RETRY_AWAITING, "📨 注册订单需要用户提交开通信息，已重新私聊提醒用户（补偿任务会继续按退避提醒）。"
    if result == "already":
        return RETRY_ALREADY, "ℹ️ 订单已开通，无需重试。"
    if result == "fulfilled":
        return RETRY_OK, "✅ 已重新开通，订单已完成。"
    return RETRY_NOT_ALLOWED, f"⚠️ 钩子未处理该订单（result={log_safe(result, 32)}），请重新查看订单状态。"
