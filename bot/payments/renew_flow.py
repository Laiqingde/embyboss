"""
用户面板「💳 购买续期」的纯逻辑（P5）：按钮是否显示、提示文案、回调数据解析、支付消息内容。
不依赖 Pyrogram，便于单测；Telegram 交互在 bot/modules/panel/member_panel.py。
"""
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional, Tuple

from bot.payments.epay_gateway import PAY_TYPES
from bot.payments.pricing import calc_amount

# Telegram 拿不到用户 IP，下单的 clientip 统一传占位值；网关是否接受需与真实网关联调确认（见 docs/known-issues.md）
PAY_CLIENT_IP = "127.0.0.1"

CB_START = "pay_renew"            # 面板按钮
CB_GO_PREFIX = "payrenew_go-"     # 选择支付方式：payrenew_go-{days}-{pay_type}
PAY_TYPE_NAMES = {"alipay": "支付宝", "wxpay": "微信支付"}


# 用户面板是否显示「购买续期」：付费开关打开且用户已有 Emby 账户。
def pay_renew_visible(pay, has_account: bool) -> bool:
    return bool(has_account and pay is not None and getattr(pay, "status", False))


def days_prompt_text(pay) -> str:
    return (f"💳 **【购买续期】**\n\n"
            f"- 单价：{pay.unit_price} 元/天\n"
            f"- 可购买 {pay.min_days}–{pay.max_days} 天（整数）\n\n"
            f"请在 120 秒内发送要续期的天数，例如 `{pay.min_days}`；退出请发送 /cancel")


def confirm_text(days: int, amount: Decimal) -> str:
    return (f"💳 **确认续期订单**\n\n- 续期天数：{days} 天\n- 应付金额：**{amount} 元**\n\n"
            f"请选择支付方式：")


def amount_for(pay, days: int) -> Decimal:
    return calc_amount(days, pay.unit_price)


def go_callback(days: int, pay_type: str) -> str:
    return f"{CB_GO_PREFIX}{days}-{pay_type}"


# 解析 {prefix}{days}-{pay_type}（默认续期前缀，P6 购买注册传自己的前缀）；格式不对返回 None（天数范围由 start_order 再校验）。
def parse_go_callback(data: str, prefix: str = CB_GO_PREFIX) -> Optional[Tuple[int, str]]:
    if not isinstance(data, str) or not data.startswith(prefix):
        return None
    parts = data[len(prefix):].split("-")
    if len(parts) != 2 or not parts[0].isdigit() or parts[1] not in PAY_TYPES:
        return None
    return int(parts[0]), parts[1]


@dataclass(frozen=True)
class PaymentMessage:
    text: str
    url: Optional[str]          # 非空：发「前往支付」链接按钮
    qr_content: Optional[str]   # 非空：渲染成二维码图片发送


# 根据 start_order 的结果组织给用户的支付消息。三种 kind 都渲染二维码（payurl 也要：电脑端用户只能用手机扫码）；
# payurl 另发「前往支付」链接按钮；urlscheme 同时附上原文，因为 Telegram 链接按钮只接受 http(s)/tg 链接。
# kind 为 register 时（P6）换成购买注册的文案。
def payment_message(started, kind: str = "renew") -> PaymentMessage:
    register = kind == "register"
    result = started.result
    pay_name = PAY_TYPE_NAMES.get(started.pay_type or "", started.pay_type or "—")
    lines = []
    if started.reused:
        lines.append("⚠️ 你已有一笔待支付的订单，请先完成这一笔（如需更改天数，请等它过期后重新下单）。\n")
    lines += [f"🧾 订单号：`{started.out_trade_no}`",
              f"📅 {'购买' if register else '续期'}天数：{started.days} 天",
              f"💰 应付金额：**{started.amount} 元**（{pay_name}）"]
    if started.expire_at is not None:
        lines.append(f"⏳ 请在 {started.expire_at.strftime('%Y-%m-%d %H:%M')} 前完成支付，逾期订单自动关闭")
    url = qr = None
    if result.kind == "payurl":
        url = qr = result.value
        lines.append(f"\n请用{pay_name}扫描二维码支付，或点击下方「🔗 前往支付」按钮打开支付页面"
                     f"（电脑上请用手机扫码）。")
    elif result.kind == "urlscheme":
        qr = result.value
        lines.append(f"\n请用{pay_name}扫描二维码支付，或在手机上打开：\n`{result.value}`")
    else:
        qr = result.value
        lines.append(f"\n请用{pay_name}扫描二维码支付。")
    if register:
        lines.append("付款成功后我会私聊提示你发送「用户名 密码 安全码」完成开通。")
    else:
        lines.append("付款成功后会自动续期并私聊通知你，无需其他操作。")
    return PaymentMessage(text="\n".join(lines), url=url, qr_content=qr)


# 待支付提示里的「❌ 取消订单」（P7，续期与注册共用）：paycancel-{out_trade_no}
CB_CANCEL_PREFIX = "paycancel-"


def cancel_callback(out_trade_no: str) -> str:
    return f"{CB_CANCEL_PREFIX}{out_trade_no}"


def parse_cancel_callback(data: str) -> Optional[str]:
    if not isinstance(data, str) or not data.startswith(CB_CANCEL_PREFIX):
        return None
    no = data[len(CB_CANCEL_PREFIX):]
    return no if no.isalnum() and len(no) <= 64 else None
