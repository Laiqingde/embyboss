import asyncio
import logging
import re
from decimal import Decimal

import aiohttp
import pytest
from aioresponses import aioresponses
from pydantic import SecretStr

from bot.payments import epay_gateway as eg
from bot.payments.base import (CreateResult, PaymentConfigError, PaymentGateway, PaymentGatewayError,
                               QueryResult)
from bot.payments.qr import render_qrcode_png
from bot.schemas.schemas import Pay

KEY = "TESTKEY0123456789"
BASE = "https://pay.example.com"
CREATE_URL = BASE + "/mapi.php"
QUERY_RE = re.compile(r"^https://pay\.example\.com/api\.php\?.*$")
OTN = "20261209120000ab12cd34ef56ab78cd"

# 手算样例：去掉空值和 sign/sign_type 后按参数名 ASCII 升序拼接，末尾直接拼 KEY 再 MD5。
# 期望值由 `printf '%s' '<拼接串>' 'TESTKEY0123456789' | md5sum` 独立计算得到。
CREATE_PARAMS = {
    "pid": "1001",
    "type": "alipay",
    "out_trade_no": OTN,
    "notify_url": "https://pay.example.com/notify",
    "return_url": "",
    "name": "Emby VIP",
    "money": "30.00",
    "clientip": "1.2.3.4",
    "sign_type": "MD5",
}
CREATE_SIGN_STRING = ("clientip=1.2.3.4&money=30.00&name=Emby VIP&notify_url=https://pay.example.com/notify"
                      f"&out_trade_no={OTN}&pid=1001&type=alipay")
CREATE_SIGN = "0ae3f3a233d6fa5b918bc3e9fbc5673c"

NOTIFY_PARAMS = {
    "pid": "1001",
    "trade_no": "2026120912000012345",
    "out_trade_no": OTN,
    "type": "alipay",
    "name": "Emby VIP",
    "money": "30.00",
    "trade_status": "TRADE_SUCCESS",
    "sign": "54510112ebefa482cd840af53ba91bdd",
    "sign_type": "MD5",
}


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def gw():
    return eg.EpayGateway(BASE + "/", "1001", KEY, timeout=3)


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


def assert_no_key(caplog, *texts):
    for rec in caplog.records:
        assert KEY not in rec.getMessage()
    for t in texts:
        assert KEY not in str(t)
        assert KEY not in repr(t)


# ---------- 签名 / 验签 ----------

def test_sign_string_matches_hand_calculation():
    assert eg.build_sign_string(CREATE_PARAMS) == CREATE_SIGN_STRING


def test_sign_fixed_sample():
    assert eg.sign(CREATE_PARAMS, KEY) == CREATE_SIGN


def test_sign_simple_sample():
    # printf '%s' 'a=1&b=2&c=3' 'abc' | md5sum
    assert eg.sign({"c": "3", "a": "1", "b": 2}, "abc") == "781dc5c978527c835e66899e8002341e"


def test_sign_excludes_empty_and_sign_fields():
    base = {"a": "1", "b": "2", "c": "3"}
    noisy = dict(base, d="", e=None, sign="whatever", sign_type="MD5")
    assert eg.build_sign_string(noisy) == "a=1&b=2&c=3"
    assert eg.sign(noisy, "abc") == eg.sign(base, "abc")


def test_sign_keeps_zero_value():
    # "0" 不是空值，必须参与签名
    assert eg.build_sign_string({"a": "0", "b": 0}) == "a=0&b=0"


def test_sign_order_independent():
    reordered = dict(reversed(list(CREATE_PARAMS.items())))
    assert eg.sign(reordered, KEY) == CREATE_SIGN


def test_sign_is_lowercase_hex():
    s = eg.sign(CREATE_PARAMS, KEY)
    assert re.fullmatch(r"[0-9a-f]{32}", s)


def test_sign_rejects_empty_key():
    with pytest.raises(PaymentConfigError):
        eg.sign({"a": "1"}, "")


def test_verify_notify_sample():
    assert eg.verify(NOTIFY_PARAMS, KEY) is True


def test_verify_accepts_uppercase_sign():
    assert eg.verify(dict(NOTIFY_PARAMS, sign=NOTIFY_PARAMS["sign"].upper()), KEY) is True


def test_verify_fails_on_tampered_money():
    assert eg.verify(dict(NOTIFY_PARAMS, money="0.01"), KEY) is False


def test_verify_fails_on_wrong_key_or_missing_sign():
    assert eg.verify(NOTIFY_PARAMS, KEY + "x") is False
    no_sign = {k: v for k, v in NOTIFY_PARAMS.items() if k != "sign"}
    assert eg.verify(no_sign, KEY) is False
    assert eg.verify(dict(NOTIFY_PARAMS, sign=""), KEY) is False
    assert eg.verify(dict(NOTIFY_PARAMS, sign="签名"), KEY) is False
    assert eg.verify(NOTIFY_PARAMS, "") is False


def test_verify_uses_compare_digest(monkeypatch):
    calls = []
    real = eg.hmac.compare_digest
    monkeypatch.setattr(eg.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    eg.verify(NOTIFY_PARAMS, KEY)
    assert calls


# ---------- 金额 ----------

@pytest.mark.parametrize("amount,expected", [
    (Decimal("30"), "30.00"),
    (Decimal("30.1"), "30.10"),
    (Decimal("10.235"), "10.24"),
    ("0.01", "0.01"),
])
def test_format_money(amount, expected):
    assert eg.format_money(amount) == expected


@pytest.mark.parametrize("bad", [30.0, True, Decimal("0"), Decimal("-1"), Decimal("NaN"), "abc", None])
def test_format_money_rejects(bad):
    with pytest.raises(ValueError):
        eg.format_money(bad)


# ---------- 构造 ----------

def test_gateway_implements_protocol(gw):
    assert isinstance(gw, PaymentGateway)


def test_from_config_and_repr_hide_key():
    pay = Pay(gateway_url=BASE, pid="1001", key=SecretStr(KEY))
    gw = eg.EpayGateway.from_config(pay)
    assert gw.base_url == BASE
    assert KEY not in repr(gw)


def test_non_https_gateway_warns(logs):
    eg.EpayGateway("http://pay.example.com", "1001", KEY)
    assert any("不是 HTTPS" in r.getMessage() for r in logs.records)
    assert_no_key(logs)


@pytest.mark.parametrize("kwargs", [
    dict(gateway_url=None, pid="1", key=KEY),
    dict(gateway_url=BASE, pid=None, key=KEY),
    dict(gateway_url=BASE, pid="1", key=None),
])
def test_from_config_incomplete(kwargs):
    with pytest.raises(PaymentConfigError):
        eg.EpayGateway.from_config(Pay(**kwargs))


# ---------- 下单 ----------

def _create(gw, **over):
    kw = dict(out_trade_no=OTN, pay_type="alipay", name="Emby VIP", amount=Decimal("30"),
              notify_url="https://pay.example.com/notify", clientip="1.2.3.4")
    kw.update(over)
    return run(gw.create_order(**kw))


@pytest.mark.parametrize("kind,value", [
    ("payurl", "https://pay.example.com/submit/abc"),
    ("qrcode", "weixin://wxpay/bizpayurl?pr=abc"),
    ("urlscheme", "alipays://platformapi/startapp?x=1"),
])
def test_create_order_kinds(gw, logs, kind, value):
    with aioresponses() as m:
        m.post(CREATE_URL, payload={"code": 1, "msg": "ok", "trade_no": "T123", kind: value})
        res = _create(gw)
        call = next(iter(m.requests.values()))[0]
    assert isinstance(res, CreateResult)
    assert (res.trade_no, res.kind, res.value) == ("T123", kind, value)
    sent = call.kwargs["data"]
    assert sent["money"] == "30.00"
    assert sent["sign_type"] == "MD5"
    assert "return_url" not in sent  # 未传的可选参数不发送
    assert sent["sign"] == eg.sign(sent, KEY)
    assert sent["sign"] == CREATE_SIGN  # 与手算样例一致
    assert_no_key(logs, res)


def test_create_order_sends_return_url_and_signs_it(gw):
    with aioresponses() as m:
        m.post(CREATE_URL, payload={"code": "1", "trade_no": "T1", "payurl": "https://x"})
        _create(gw, return_url="https://t.me/bot", device="mobile")
        sent = next(iter(m.requests.values()))[0].kwargs["data"]
    assert sent["return_url"] == "https://t.me/bot"
    assert sent["device"] == "mobile"
    assert sent["sign"] == eg.sign(sent, KEY)


def test_create_order_gateway_error(gw, logs):
    with aioresponses() as m:
        m.post(CREATE_URL, payload={"code": -1, "msg": "签名错误"})
        with pytest.raises(PaymentGatewayError) as ei:
            _create(gw)
    assert "签名错误" in str(ei.value)
    assert_no_key(logs, ei.value)


def test_create_order_error_msg_echoing_key_is_redacted(gw, logs):
    with aioresponses() as m:
        m.post(CREATE_URL, payload={"code": 0, "msg": f"bad key {KEY}"})
        with pytest.raises(PaymentGatewayError) as ei:
            _create(gw)
    assert_no_key(logs, ei.value)


def test_create_order_missing_link(gw):
    with aioresponses() as m:
        m.post(CREATE_URL, payload={"code": 1, "trade_no": "T1"})
        with pytest.raises(PaymentGatewayError):
            _create(gw)


def test_create_order_timeout(gw, logs):
    with aioresponses() as m:
        m.post(CREATE_URL, exception=asyncio.TimeoutError())
        with pytest.raises(PaymentGatewayError) as ei:
            _create(gw)
    assert "TimeoutError" in str(ei.value)
    assert_no_key(logs, ei.value)


def test_create_order_non_json(gw, logs):
    with aioresponses() as m:
        m.post(CREATE_URL, body="<html>502 Bad Gateway</html>", content_type="text/html")
        with pytest.raises(PaymentGatewayError) as ei:
            _create(gw)
    assert "非 JSON" in str(ei.value)


def test_create_order_http_error(gw):
    with aioresponses() as m:
        m.post(CREATE_URL, status=500, body="err")
        with pytest.raises(PaymentGatewayError):
            _create(gw)


def test_create_order_json_with_text_content_type(gw):
    # 部分易支付站点返回 text/html 头的 JSON，按文本解析
    with aioresponses() as m:
        m.post(CREATE_URL, body='{"code":1,"trade_no":"T1","qrcode":"weixin://x"}', content_type="text/html")
        assert _create(gw).kind == "qrcode"


@pytest.mark.parametrize("over", [dict(pay_type="qqpay"), dict(amount=30.0), dict(amount=Decimal("0")),
                                  dict(out_trade_no="")])
def test_create_order_invalid_args(gw, over):
    with pytest.raises(ValueError):
        _create(gw, **over)


# ---------- 查单 ----------

def _query_payload(**over):
    data = {"code": 1, "msg": "succ", "trade_no": "T123", "out_trade_no": OTN, "type": "alipay",
            "pid": "1001", "name": "Emby VIP", "money": "30.00", "status": 1}
    data.update(over)
    return data


def test_query_paid(gw, logs):
    with aioresponses() as m:
        m.get(QUERY_RE, payload=_query_payload(status=1))
        res = run(gw.query_order(OTN))
        url = next(iter(m.requests.keys()))[1]
    assert isinstance(res, QueryResult)
    assert res.paid is True and res.status == 1
    assert res.money == Decimal("30.00") and res.trade_no == "T123" and res.pay_type == "alipay"
    # key 按协议放在查询串里发出去，但不能出现在日志里
    assert url.query["key"] == KEY and url.query["act"] == "order"
    assert_no_key(logs, res)


@pytest.mark.parametrize("status", [0, "0", None])
def test_query_unpaid(gw, status):
    with aioresponses() as m:
        m.get(QUERY_RE, payload=_query_payload(status=status))
        res = run(gw.query_order(OTN))
    assert res.paid is False


def test_query_status_string_one_is_paid(gw):
    with aioresponses() as m:
        m.get(QUERY_RE, payload=_query_payload(status="1"))
        assert run(gw.query_order(OTN)).paid is True


def test_query_trade_status_field_does_not_count(gw):
    # 查单结果里即便出现 trade_status=TRADE_SUCCESS，也只看 status
    with aioresponses() as m:
        m.get(QUERY_RE, payload=_query_payload(status=0, trade_status="TRADE_SUCCESS"))
        assert run(gw.query_order(OTN)).paid is False


def test_query_gateway_error(gw, logs):
    with aioresponses() as m:
        m.get(QUERY_RE, payload={"code": -1, "msg": "订单编号不存在"})
        with pytest.raises(PaymentGatewayError) as ei:
            run(gw.query_order(OTN))
    assert_no_key(logs, ei.value)


def test_query_mismatched_out_trade_no(gw):
    with aioresponses() as m:
        m.get(QUERY_RE, payload=_query_payload(out_trade_no="other"))
        with pytest.raises(PaymentGatewayError):
            run(gw.query_order(OTN))


def test_query_timeout_does_not_leak_key(gw, logs):
    with aioresponses() as m:
        m.get(QUERY_RE, exception=asyncio.TimeoutError())
        with pytest.raises(PaymentGatewayError) as ei:
            run(gw.query_order(OTN))
    assert_no_key(logs, ei.value)


def test_query_network_error_with_url_in_message_does_not_leak_key(gw, logs):
    # 模拟 aiohttp 把带 key 的完整 URL 写进异常文本
    leaked = f"Cannot connect to {BASE}/api.php?act=order&pid=1001&key={KEY}&out_trade_no={OTN}"
    with aioresponses() as m:
        m.get(QUERY_RE, exception=aiohttp.ClientConnectionError(leaked))
        with pytest.raises(PaymentGatewayError) as ei:
            run(gw.query_order(OTN))
    assert_no_key(logs, ei.value)
    assert ei.value.__cause__ is None and ei.value.__suppress_context__ is True


def test_query_non_json(gw, logs):
    with aioresponses() as m:
        m.get(QUERY_RE, body=f"error key={KEY}", content_type="text/plain")
        with pytest.raises(PaymentGatewayError) as ei:
            run(gw.query_order(OTN))
    assert_no_key(logs, ei.value)


# ---------- 回调 / 查单判定互不通用 ----------

def test_is_notify_success():
    assert eg.is_notify_success(NOTIFY_PARAMS) is True
    assert eg.is_notify_success(dict(NOTIFY_PARAMS, trade_status="TRADE_CLOSED")) is False
    assert eg.is_notify_success({}) is False


def test_is_query_paid():
    assert eg.is_query_paid({"status": 1}) is True
    assert eg.is_query_paid({"status": "1"}) is True
    assert eg.is_query_paid({"status": 0}) is False
    assert eg.is_query_paid({"status": True}) is False
    assert eg.is_query_paid({}) is False


def test_notify_and_query_checks_not_interchangeable():
    # 成功的回调参数没有 status 字段 → 查单判定为未付
    assert eg.is_query_paid(NOTIFY_PARAMS) is False
    # 已付的查单结果没有 trade_status 字段 → 回调判定为失败
    assert eg.is_notify_success(_query_payload(status=1)) is False


# ---------- 二维码 ----------

def test_render_qrcode_png():
    png = render_qrcode_png("weixin://wxpay/bizpayurl?pr=abc")
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png) > 100


def test_render_qrcode_png_rejects_empty():
    with pytest.raises(ValueError):
        render_qrcode_png("")


# ---------- 重定向（P3 安全追加）----------

@pytest.mark.parametrize("status", [301, 302, 307])
def test_redirect_not_followed(gw, logs, status):
    # 不跟随重定向：3xx 直接按失败处理，带 key 的查单请求不会被转发到其他主机
    with aioresponses() as m:
        m.get(QUERY_RE, status=status, headers={"Location": "https://evil.example.com/steal"})
        m.get("https://evil.example.com/steal", payload=_query_payload())
        with pytest.raises(PaymentGatewayError):
            run(gw.query_order(OTN))
        calls = [(k, v) for k, v in m.requests.items()]
    assert all("evil.example.com" not in str(url) for (_, url), _ in calls)
    assert all(c.kwargs.get("allow_redirects") is False for _, reqs in calls for c in reqs)
    with aioresponses() as m:
        m.post(CREATE_URL, status=status, headers={"Location": "https://evil.example.com/steal"})
        with pytest.raises(PaymentGatewayError):
            _create(gw)
        assert next(iter(m.requests.values()))[0].kwargs.get("allow_redirects") is False
    assert_no_key(logs)
