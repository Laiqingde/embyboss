"""
支付层的最小抽象：网关接口、结构化结果和异常。具体平台（易支付等）实现 PaymentGateway，换平台时上层代码不变。
"""
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional, Protocol, runtime_checkable

PAY_URL = "payurl"
QRCODE = "qrcode"
URL_SCHEME = "urlscheme"
CREATE_KINDS = (PAY_URL, QRCODE, URL_SCHEME)


class PaymentError(Exception):
    """支付层异常基类。异常信息只能包含可以写进日志的内容（不得含商户密钥、带密钥的完整 URL）。"""


class PaymentConfigError(PaymentError):
    """支付配置缺失或不合法。"""


class PaymentGatewayError(PaymentError):
    """网关返回失败（code != 1、响应不是 JSON、字段缺失）或网络错误/超时。"""


@dataclass(frozen=True)
class CreateResult:
    """下单结果。kind 为 payurl / qrcode / urlscheme 之一，value 是对应的字符串（qrcode 是待编码的文本，不是图片）。"""
    trade_no: str
    kind: str
    value: str
    raw: dict = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class QueryResult:
    """查单结果。paid 只由查单接口的 status 字段决定（见 epay_gateway.is_query_paid），与回调的 trade_status 无关。"""
    out_trade_no: str
    trade_no: Optional[str]
    pay_type: Optional[str]
    money: Optional[Decimal]
    status: Optional[int]
    paid: bool
    raw: dict = field(default_factory=dict, repr=False, compare=False)


@runtime_checkable
class PaymentGateway(Protocol):
    async def create_order(self, out_trade_no: str, pay_type: str, name: str, amount: Decimal,
                           notify_url: str, clientip: str, return_url: Optional[str] = None) -> CreateResult:
        ...

    async def query_order(self, out_trade_no: str) -> QueryResult:
        ...


# 外部输入（订单号、trade_no、网关 msg、异常文本）写日志前转义：控制字符（含 \r \n）转成 \xNN 形式并截断，
# 防止伪造日志行。返回带引号的 repr，便于看出原值是否含空白。
def log_safe(value: Any, limit: int = 128) -> str:
    text = str(value)
    if len(text) > limit:
        text = text[:limit] + "…"
    return repr(text)
