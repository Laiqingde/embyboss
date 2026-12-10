"""
用户面板「💳 购买注册」的纯逻辑（P6）：按钮是否显示、付款前检查、提示文案、回调数据解析、开通信息解析、待输入状态。
不依赖 Pyrogram，便于单测；Telegram 交互在 bot/modules/panel/member_panel.py，建号在 bot/func_helper/register_queue.py。

规则：
- 注册名额只在付款前检查（进入购买和点支付方式时各查一次）；已付款的订单不再受名额限制，直接放行开号，避免「钱付了开不了号」。
- 付款成功后用户发送「用户名 密码 安全码」（空格分隔，恰好三段；与现有注册「用户名 安全码」按空白拆分的规则一致，不额外限制字符）。
  这条消息收到后立即删除；密码不写日志、不写订单表，只写 emby 表 pwd（与现有注册一致，明文，见 docs/known-issues.md）。
- 待输入状态（pending_inputs）只在内存里，用于「用户直接发文本」时知道对应哪笔订单。真正的状态在订单表：status=paid 且
  kind=register 就表示「已付款待开通」。进程重启丢失内存状态时，用户点「💳 购买注册」/「📝 继续开通」或收到补偿提醒都会重新设置。
"""
import secrets
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, Optional, Tuple

from bot.payments import renew_flow
from bot.payments.pricing import calc_amount

CB_START = "pay_register"          # 面板按钮
CB_GO_PREFIX = "payreg_go-"        # 选择支付方式：payreg_go-{days}-{pay_type}
CB_INPUT = "payreg_input"          # 「📝 继续开通」：重新进入开通信息输入
CB_CONFIRM_PREFIX = "payreg_ok-"   # P7「✅ 确认开通」：payreg_ok-{token}
CB_REDO = "payreg_redo"            # P7「✏️ 重新输入」
# 注意：项目里不少回调用不带锚点的 filters.regex（如 'create'、'reset'、'members'），新回调数据不能包含这些子串。

INPUT_TTL_SECONDS = 24 * 3600      # 待输入状态的有效期；过期后用户发的文本不再被当作开通信息拦截
MAX_PENDING_INPUTS = 10000
CONFIRM_TTL_SECONDS = 300          # P7：解析出的开通信息（含密码）在内存里等待确认的最长时间，超时丢弃


# 用户面板/开始面板是否显示「购买注册」：付费开关打开且用户还没有 Emby 账户。
def pay_register_visible(pay, has_account: bool) -> bool:
    return bool(not has_account and pay is not None and getattr(pay, "status", False))


def slots_full(open_cfg) -> bool:
    return int(getattr(open_cfg, "tem", 0) or 0) >= int(getattr(open_cfg, "all_user", 0) or 0)


# 付款前检查，返回拒绝原因（None 表示可以购买）。只在下单前调用；已付款订单的开通不走这里。
def buy_block_reason(pay, user, open_cfg) -> Optional[str]:
    if pay is None or not getattr(pay, "status", False):
        return "💳 付费注册暂未开放"
    if user is None:
        return "⚠️ 数据库没有你，请重新 /start录入"
    if getattr(user, "embyid", None):
        return "💦 你已经有账户啦，如需延长请使用「💳 购买续期」"
    if slots_full(open_cfg):
        return f"🚫 很抱歉，注册名额已满（{open_cfg.tem}/{open_cfg.all_user}），暂不能购买注册"
    return None


def days_prompt_text(pay) -> str:
    return (f"💳 **【购买注册】**\n\n"
            f"- 单价：{pay.unit_price} 元/天\n"
            f"- 可购买 {pay.min_days}–{pay.max_days} 天（整数）\n\n"
            f"请在 120 秒内发送要购买的天数，例如 `{pay.min_days}`；退出请发送 /cancel")


def confirm_text(days: int, amount: Decimal) -> str:
    return (f"💳 **确认注册订单**\n\n- 账户有效期：{days} 天\n- 应付金额：**{amount} 元**\n\n"
            f"付款后按提示发送「用户名 密码 安全码」即可开通。请选择支付方式：")


def amount_for(pay, days: int) -> Decimal:
    return calc_amount(days, pay.unit_price)


def go_callback(days: int, pay_type: str) -> str:
    return f"{CB_GO_PREFIX}{days}-{pay_type}"


def parse_go_callback(data: str) -> Optional[Tuple[int, str]]:
    return renew_flow.parse_go_callback(data, CB_GO_PREFIX)


@dataclass(frozen=True)
class RegisterInput:
    username: str
    password: str = field(repr=False)   # 不进 repr：异常信息、日志里打印对象时不泄露密码
    pwd2: str


# 解析「用户名 密码 安全码」：按空白拆分恰好三段，否则返回 None。规则沿用现有 create_user（它按空白拆成两段）。
def parse_register_input(text: Optional[str]) -> Optional[RegisterInput]:
    parts = (text or "").split()
    if len(parts) != 3:
        return None
    return RegisterInput(username=parts[0], password=parts[1], pwd2=parts[2])


def input_prompt_text(order, reminder: bool = False) -> str:
    head = "⏰ **提醒：你的注册订单已付款，还没有开通账户**" if reminder else "✅ **付款成功，请设置你的 Emby 账户**"
    return (f"{head}\n\n"
            f"🧾 订单号：`{order.out_trade_no}`\n"
            f"📅 账户有效期：{order.days} 天\n\n"
            f"请直接发送：`用户名 密码 安全码`（空格分隔）\n"
            f"举个例子🌰：`苏苏 mypass123 1234`\n\n"
            f"• 用户名不限制中/英文/emoji，🚫**特殊字符**\n"
            f"• 密码是登录 Emby 用的，不能包含空格\n"
            f"• 安全码为敏感操作时附加验证，请填入最熟悉的数字4~6位\n"
            f"• 为保护密码，我收到后会立即删除你发的这条消息\n"
            f"• 我会回显用户名请你确认，点「✅ 确认开通」后才会创建账户\n\n"
            f"暂不开通请发送 /cancel（订单保留，之后可在面板点「💳 购买注册」继续）")


def format_error_text() -> str:
    # 不回显用户原文：里面有密码
    return ("⚠️ 输入格式错误：需要「用户名 密码 安全码」三项，用空格分隔，例如 `苏苏 mypass123 1234`。\n"
            "请直接重新发送；暂不开通请发送 /cancel。")


def delete_failed_text() -> str:
    return "⚠️ 我没能删除你刚才发的消息（里面有密码），请手动删除它。"


def gave_up_text(order) -> str:
    return (f"⚠️ 你的注册订单已付款，但多次提醒后仍未开通账户\n订单号：{order.out_trade_no}\n"
            f"已转人工处理。你仍可以在用户面板点「💳 购买注册」继续开通，或联系管理员并提供订单号。")


def has_account_text(order) -> str:
    return (f"⚠️ 你的注册订单已付款，但你已经有 Emby 账户，无法再开通新账户\n订单号：{order.out_trade_no}\n"
            f"已转人工处理，请联系管理员并提供订单号（可改为续期或退款）。")


class PendingInputs:
    """待输入状态：tg -> (订单号, 设置时间)。只在进程内，带有效期和容量上限。"""

    def __init__(self, ttl: float = INPUT_TTL_SECONDS, max_size: int = MAX_PENDING_INPUTS, clock=time.monotonic):
        self._ttl = ttl
        self._max = max_size
        self._clock = clock
        self._data: Dict[int, Tuple[str, float]] = {}

    def set(self, tg: int, out_trade_no: str) -> None:
        self._data.pop(tg, None)
        self._data[tg] = (out_trade_no, self._clock())
        while len(self._data) > self._max:  # dict 按插入顺序，最早设置的先淘汰
            self._data.pop(next(iter(self._data)))

    def get(self, tg: int) -> Optional[str]:
        item = self._data.get(tg)
        if item is None:
            return None
        if self._clock() - item[1] > self._ttl:
            self._data.pop(tg, None)
            return None
        return item[0]

    def pop(self, tg: int) -> Optional[str]:
        value = self.get(tg)
        self._data.pop(tg, None)
        return value

    def clear(self) -> None:
        self._data.clear()


pending_inputs = PendingInputs()


# ---------- 开通信息确认（P7） ----------
# 为什么要确认：待输入状态最长 24 小时，用户随手发的三段文字（比如聊天内容）会被直接当成「用户名 密码 安全码」建号。
# 现在解析成功后只回显用户名（不回显密码和安全码），等用户点「✅ 确认开通」才进注册队列。
# 解析结果（含密码）只放在下面的 pending_confirms 内存里，CONFIRM_TTL_SECONDS 后丢弃；不写库、不写日志。

def confirm_input_text(order, parsed: RegisterInput, ttl_seconds: int = CONFIRM_TTL_SECONDS) -> str:
    return (f"📝 **请确认开通信息**\n\n"
            f"🧾 订单号：`{order.out_trade_no}`\n"
            f"📅 账户有效期：{order.days} 天\n"
            f"👤 用户名：**{parsed.username}**\n"
            f"🔑 密码、安全码：已收到（为保护隐私不在这里显示）\n\n"
            f"确认无误请点「✅ 确认开通」；有误请点「✏️ 重新输入」或直接重新发送。\n"
            f"{ttl_seconds // 60} 分钟内未确认，本次输入作废，需要重新发送。")


def confirm_expired_text() -> str:
    return "⌛ 这次输入已超时或已失效，请直接重新发送「用户名 密码 安全码」。"


def redo_text() -> str:
    return "✏️ 已作废刚才的输入，请直接重新发送「用户名 密码 安全码」（空格分隔）。暂不开通请发送 /cancel。"


def confirm_callback(token: str) -> str:
    return f"{CB_CONFIRM_PREFIX}{token}"


def parse_confirm_callback(data: str) -> Optional[str]:
    if not isinstance(data, str) or not data.startswith(CB_CONFIRM_PREFIX):
        return None
    token = data[len(CB_CONFIRM_PREFIX):]
    return token if token.isalnum() and len(token) <= 32 else None


@dataclass(frozen=True)
class PendingConfirm:
    token: str
    out_trade_no: str
    parsed: RegisterInput = field(repr=False)
    created: float


class PendingConfirms:
    """待确认的开通信息：tg -> PendingConfirm。只在进程内；每次读写都先清掉超时的条目，超时后密码不再留在内存里。

    token 防止旧消息上的「确认」按钮确认了之后重新发送的另一份输入。
    """

    def __init__(self, ttl: float = CONFIRM_TTL_SECONDS, max_size: int = MAX_PENDING_INPUTS, clock=time.monotonic):
        self._ttl = ttl
        self._max = max_size
        self._clock = clock
        self._data: Dict[int, PendingConfirm] = {}

    @property
    def ttl(self) -> float:
        return self._ttl

    def purge(self) -> None:
        now = self._clock()
        for tg in [k for k, v in self._data.items() if now - v.created > self._ttl]:
            self._data.pop(tg, None)

    def put(self, tg: int, out_trade_no: str, parsed: RegisterInput) -> str:
        self.purge()
        token = secrets.token_hex(4)
        self._data.pop(tg, None)
        self._data[tg] = PendingConfirm(token=token, out_trade_no=out_trade_no, parsed=parsed, created=self._clock())
        while len(self._data) > self._max:
            self._data.pop(next(iter(self._data)))
        return token

    def has(self, tg: int) -> bool:
        self.purge()
        return tg in self._data

    # 取出并删除；token 不符（旧按钮）或已超时返回 None（token 不符时不删除当前条目）。
    def take(self, tg: int, token: str) -> Optional[PendingConfirm]:
        self.purge()
        item = self._data.get(tg)
        if item is None or item.token != token:
            return None
        return self._data.pop(tg)

    def discard(self, tg: int) -> None:
        self._data.pop(tg, None)
        self.purge()

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


pending_confirms = PendingConfirms()
