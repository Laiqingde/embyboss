"""
易支付 V1 协议网关客户端（大力支付）：MD5 签名/验签、API 下单（mapi.php）、查单（api.php?act=order）。

两套「已支付」判定刻意分开：
- 查单接口：status == 1 表示已支付 → is_query_paid
- 异步回调：trade_status == "TRADE_SUCCESS" 表示成功 → is_notify_success
两个接口的成功字段不同，混用会把「字段不存在」误判成功或失败。

密钥保护：查单请求的 key 在 GET 参数里，aiohttp 的异常文本会带上完整 URL。因此网络异常只记录异常类型和脱敏后的文本，
日志里的 URL 只写路径（/mapi.php、/api.php?act=order），抛出的异常不链接原始异常（from None）。
请求一律 allow_redirects=False，3xx 按 HTTP 非 200 处理，避免 key 随重定向发往其他主机。
"""
import hashlib
import hmac
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Mapping, Optional

import aiohttp

from bot import LOGGER
from bot.payments.base import (CREATE_KINDS, CreateResult, PaymentConfigError, PaymentGatewayError,
                               QueryResult, log_safe)

SIGN_EXCLUDED = ("sign", "sign_type")
PAY_TYPES = ("alipay", "wxpay")
CREATE_PATH = "/mapi.php"
QUERY_PATH = "/api.php"
QUERY_LOG_PATH = "/api.php?act=order"
CENT = Decimal("0.01")
DEFAULT_TIMEOUT = 10.0
_REDACTED = "***"


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value == "")


# 生成签名原文：去掉 sign、sign_type 和空值，按参数名 ASCII 升序拼成 a=b&c=d（不做 URL 编码）。
def build_sign_string(params: Mapping[str, Any]) -> str:
    items = sorted((str(k), str(v)) for k, v in params.items() if k not in SIGN_EXCLUDED and not _is_empty(v))
    return "&".join(f"{k}={v}" for k, v in items)


# 易支付 MD5 签名：md5(签名原文 + key)，小写十六进制。
def sign(params: Mapping[str, Any], key: str) -> str:
    if not key:
        raise PaymentConfigError("商户密钥为空")
    return hashlib.md5((build_sign_string(params) + key).encode("utf-8")).hexdigest()


# 验签：用 hmac.compare_digest 比较，sign 缺失或格式不对返回 False。
def verify(params: Mapping[str, Any], key: str) -> bool:
    given = params.get("sign")
    if not isinstance(given, str) or not given or not key:
        return False
    expected = sign(params, key)
    return hmac.compare_digest(expected.encode("ascii"), given.strip().lower().encode("utf-8"))


# 金额统一格式化为 2 位小数字符串（ROUND_HALF_UP），拒绝 float、非正数和非有限值。
def format_money(amount: Any) -> str:
    if isinstance(amount, (float, bool)):
        raise ValueError("金额不接受 float/bool，请传 Decimal 或字符串")
    try:
        value = Decimal(amount)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"金额不合法: {amount!r}") from None
    if not value.is_finite() or value <= 0:
        raise ValueError("金额必须大于 0")
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


# 回调成功判定：只认 trade_status == "TRADE_SUCCESS"。不能用于查单结果。
def is_notify_success(params: Mapping[str, Any]) -> bool:
    return params.get("trade_status") == "TRADE_SUCCESS"


# 查单已支付判定：只认 status == 1（兼容网关返回整数 1 或字符串 "1"）。不能用于回调参数。
def is_query_paid(data: Mapping[str, Any]) -> bool:
    status = data.get("status")
    if isinstance(status, bool):
        return False
    return status == 1 or status == "1"


def _code_ok(code: Any) -> bool:
    return not isinstance(code, bool) and (code == 1 or code == "1")


class EpayGateway:
    """易支付 V1 网关，实现 bot.payments.base.PaymentGateway。"""

    def __init__(self, gateway_url: str, pid: str, key: str, timeout: float = DEFAULT_TIMEOUT):
        if not gateway_url or not pid or not key:
            raise PaymentConfigError("易支付配置不完整：gateway_url、pid、key 均不能为空")
        self.base_url = gateway_url.rstrip("/")
        if not self.base_url.lower().startswith("https://"):
            # 查单时 key 在 GET 查询串里，非 HTTPS 会明文传输
            LOGGER.warning("易支付 gateway_url 不是 HTTPS，查单请求中的商户密钥将明文传输")
        self.pid = str(pid)
        self._key = key
        self.timeout = aiohttp.ClientTimeout(total=timeout)

    @classmethod
    def from_config(cls, pay, timeout: float = DEFAULT_TIMEOUT) -> "EpayGateway":
        key = pay.key.get_secret_value() if pay.key is not None else None
        return cls(pay.gateway_url, pay.pid, key, timeout=timeout)

    def __repr__(self) -> str:
        return f"EpayGateway(base_url={self.base_url!r}, pid={self.pid!r}, key='**********')"

    def _redact(self, text: Any) -> str:
        return str(text).replace(self._key, _REDACTED)

    async def _request_json(self, method: str, path: str, log_path: str, **kwargs) -> dict:
        url = self.base_url + path
        try:
            async with aiohttp.ClientSession(timeout=self.timeout) as session:
                # 禁止跟随重定向：查单的 key 在查询串里，若网关（或被劫持的域名）返回 3xx，跟随会把 key 带到别的主机
                async with session.request(method, url, allow_redirects=False, **kwargs) as resp:
                    status = resp.status
                    body = await resp.text()
        except Exception as e:  # noqa: BLE001
            # aiohttp 异常文本常含完整 URL（查单时带 key），只记录异常类型名，并用 from None 切断异常链
            LOGGER.warning(f"易支付请求失败 {method} {log_path}: {type(e).__name__}")
            raise PaymentGatewayError(f"易支付请求失败 {log_path}: {type(e).__name__}") from None
        if status != 200:
            LOGGER.warning(f"易支付 HTTP {status} {method} {log_path}")
            raise PaymentGatewayError(f"易支付 HTTP {status} {log_path}")
        try:
            data = json.loads(body)
        except ValueError:
            snippet = self._redact(body[:200])
            LOGGER.warning(f"易支付返回非 JSON {method} {log_path}: {snippet!r}")
            raise PaymentGatewayError(f"易支付返回非 JSON {log_path}") from None
        if not isinstance(data, dict):
            raise PaymentGatewayError(f"易支付返回格式不对 {log_path}")
        return data

    async def create_order(self, out_trade_no: str, pay_type: str, name: str, amount: Decimal,
                           notify_url: str, clientip: str, return_url: Optional[str] = None,
                           device: Optional[str] = None) -> CreateResult:
        if pay_type not in PAY_TYPES:
            raise ValueError(f"不支持的支付方式: {pay_type!r}")
        if not out_trade_no or not name or not notify_url or not clientip:
            raise ValueError("out_trade_no、name、notify_url、clientip 不能为空")
        money = format_money(amount)
        params = {
            "pid": self.pid,
            "type": pay_type,
            "out_trade_no": out_trade_no,
            "notify_url": notify_url,
            "return_url": return_url,
            "name": name,
            "money": money,
            "clientip": clientip,
            "device": device,
        }
        params = {k: v for k, v in params.items() if not _is_empty(v)}
        params["sign"] = sign(params, self._key)
        params["sign_type"] = "MD5"

        LOGGER.info(f"易支付下单 POST {CREATE_PATH} out_trade_no={log_safe(out_trade_no)} type={pay_type} money={money}")
        data = await self._request_json("POST", CREATE_PATH, CREATE_PATH, data=params)
        if not _code_ok(data.get("code")):
            msg = self._redact(data.get("msg", ""))
            LOGGER.warning(f"易支付下单失败 out_trade_no={log_safe(out_trade_no)} code={log_safe(data.get('code'), 16)} "
                           f"msg={log_safe(msg, 200)}")
            raise PaymentGatewayError(f"易支付下单失败: code={log_safe(data.get('code'), 16)} msg={log_safe(msg, 200)}")
        trade_no = data.get("trade_no")
        if _is_empty(trade_no):
            raise PaymentGatewayError("易支付下单返回缺少 trade_no")
        for kind in CREATE_KINDS:
            value = data.get(kind)
            if isinstance(value, str) and value:
                LOGGER.info(f"易支付下单成功 out_trade_no={log_safe(out_trade_no)} trade_no={log_safe(trade_no)} kind={kind}")
                return CreateResult(trade_no=str(trade_no), kind=kind, value=value, raw=data)
        raise PaymentGatewayError("易支付下单返回缺少 payurl/qrcode/urlscheme")

    async def query_order(self, out_trade_no: str) -> QueryResult:
        if not out_trade_no:
            raise ValueError("out_trade_no 不能为空")
        params = {"act": "order", "pid": self.pid, "key": self._key, "out_trade_no": out_trade_no}
        LOGGER.info(f"易支付查单 GET {QUERY_LOG_PATH} out_trade_no={log_safe(out_trade_no)}")
        data = await self._request_json("GET", QUERY_PATH, QUERY_LOG_PATH, params=params)
        if not _code_ok(data.get("code")):
            msg = self._redact(data.get("msg", ""))
            LOGGER.warning(f"易支付查单失败 out_trade_no={log_safe(out_trade_no)} code={log_safe(data.get('code'), 16)} "
                           f"msg={log_safe(msg, 200)}")
            raise PaymentGatewayError(f"易支付查单失败: code={log_safe(data.get('code'), 16)} msg={log_safe(msg, 200)}")
        returned = data.get("out_trade_no")
        if not _is_empty(returned) and str(returned) != out_trade_no:
            raise PaymentGatewayError(f"易支付查单返回的订单号不一致: {log_safe(returned)} != {log_safe(out_trade_no)}")

        money = None
        if not _is_empty(data.get("money")):
            try:
                money = Decimal(str(data["money"])).quantize(CENT, rounding=ROUND_HALF_UP)
            except InvalidOperation:
                raise PaymentGatewayError(f"易支付查单返回金额不合法: {log_safe(data['money'], 32)}") from None
        status = data.get("status")
        try:
            status = None if _is_empty(status) or isinstance(status, bool) else int(status)
        except (TypeError, ValueError):
            status = None
        trade_no = data.get("trade_no")
        return QueryResult(
            out_trade_no=out_trade_no,
            trade_no=None if _is_empty(trade_no) else str(trade_no),
            pay_type=data.get("type"),
            money=money,
            status=status,
            paid=is_query_paid(data),
            raw=data,
        )
