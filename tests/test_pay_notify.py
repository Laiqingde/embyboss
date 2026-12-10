"""
P3 回调路由 /pay/notify 端到端：FastAPI TestClient + SQLite，回调参数用 epay_gateway.sign 现算签名。
"""
import json
import logging
import sys
import types
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import bot
from bot.payments import epay_gateway as eg
from bot.payments import service
from conftest import ROOT
from test_pay_service import KEY, make_pay

# bot/web/__init__.py 导入期会创建启动任务、bot/web/api/__init__.py 会导入整套 webhook 路由（依赖 Pyrogram 等），
# 这里像 conftest 一样用只带 __path__ 的桩包，只加载 pay.py 本身。
for _name, _path in (("bot.web", ROOT / "bot" / "web"), ("bot.web.api", ROOT / "bot" / "web" / "api")):
    if _name not in sys.modules:
        _mod = types.ModuleType(_name)
        _mod.__path__ = [str(_path)]
        sys.modules[_name] = _mod

from bot.web.api import pay as pay_api  # noqa: E402


@pytest.fixture
def pay(monkeypatch):
    cfg = make_pay()
    monkeypatch.setattr(bot, "pay", cfg, raising=False)
    return cfg


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(pay_api.route, prefix="/pay")
    return TestClient(app)


@pytest.fixture
def hooks():
    calls = []

    async def fulfill(order):
        calls.append(order.out_trade_no)

    service.register_fulfiller("renew", fulfill)
    yield calls
    service.unregister_fulfiller("renew")


def notify_params(no, money="30.00", key=KEY, **over):
    params = {"pid": "1001", "trade_no": "2026120912000012345", "out_trade_no": no, "type": "alipay",
              "name": "Emby 续期 30 天", "money": money, "trade_status": "TRADE_SUCCESS"}
    params.update(over)
    params = {k: v for k, v in params.items() if v is not None}
    params["sign"] = eg.sign(params, key)
    params["sign_type"] = "MD5"
    return params


def new_order(db):
    return db.create_order(10086, "renew", 30, Decimal("1.00"))


def test_notify_success_and_duplicate(db, pay, client, hooks):
    o = new_order(db)
    params = notify_params(o.out_trade_no)
    r1 = client.get("/pay/notify", params=params)
    r2 = client.get("/pay/notify", params=params)
    assert (r1.status_code, r1.text) == (200, "success")
    assert (r2.status_code, r2.text) == (200, "success")
    assert hooks == [o.out_trade_no]
    got = db.get_order(o.out_trade_no)
    assert got.status == "paid" and got.trade_no == "2026120912000012345"
    raw = json.loads(got.notify_raw)
    assert "sign" not in raw and "sign_type" not in raw and "key" not in raw
    assert raw["trade_status"] == "TRADE_SUCCESS"


def test_notify_post_form(db, pay, client, hooks):
    o = new_order(db)
    r = client.post("/pay/notify", data=notify_params(o.out_trade_no))
    assert (r.status_code, r.text) == (200, "success")
    assert hooks == [o.out_trade_no]


def test_notify_bad_sign(db, pay, client, hooks):
    o = new_order(db)
    params = notify_params(o.out_trade_no, key="WRONGKEY")
    r = client.get("/pay/notify", params=params)
    assert (r.status_code, r.text) == (400, "fail")
    assert db.get_order(o.out_trade_no).status == "pending" and hooks == []


def test_notify_tampered_money(db, pay, client, hooks):
    o = new_order(db)
    params = notify_params(o.out_trade_no)
    params["money"] = "0.01"  # 改金额不重签 → 验签失败
    assert client.get("/pay/notify", params=params).text == "fail"
    assert db.get_order(o.out_trade_no).status == "pending"


def test_notify_amount_mismatch(db, pay, client, hooks):
    o = new_order(db)
    r = client.get("/pay/notify", params=notify_params(o.out_trade_no, money="0.01"))  # 签名有效但金额不符
    assert (r.status_code, r.text) == (400, "fail")
    assert db.get_order(o.out_trade_no).status == "pending" and hooks == []


def test_notify_wrong_pid(db, pay, client, hooks):
    o = new_order(db)
    r = client.get("/pay/notify", params=notify_params(o.out_trade_no, pid="9999"))
    assert (r.status_code, r.text) == (400, "fail")
    assert db.get_order(o.out_trade_no).status == "pending"


def test_notify_unknown_order(db, pay, client, hooks):
    r = client.get("/pay/notify", params=notify_params("20990101000000ffffffffffffffffff"))
    assert (r.status_code, r.text) == (400, "fail")
    assert hooks == []


def test_notify_missing_out_trade_no(db, pay, client):
    r = client.get("/pay/notify", params=notify_params(None))
    assert r.text == "fail"


@pytest.mark.parametrize("status", ["WAIT_BUYER_PAY", "TRADE_CLOSED", None])
def test_notify_non_success_status_ignored(db, pay, client, hooks, status):
    o = new_order(db)
    r = client.get("/pay/notify", params=notify_params(o.out_trade_no, trade_status=status))
    assert (r.status_code, r.text) == (200, "success")
    assert db.get_order(o.out_trade_no).status == "pending" and hooks == []


def test_notify_disabled(db, client, hooks, monkeypatch):
    monkeypatch.setattr(bot, "pay", make_pay(status=False), raising=False)
    o = new_order(db)
    r = client.get("/pay/notify", params=notify_params(o.out_trade_no))
    assert (r.status_code, r.text) == (403, "fail")
    assert db.get_order(o.out_trade_no).status == "pending"


def test_notify_expired_order_becomes_paid(db, pay, client, hooks):
    o = new_order(db)
    db.mark_order_expired(o.out_trade_no)
    r = client.get("/pay/notify", params=notify_params(o.out_trade_no))
    assert r.text == "success"
    assert db.get_order(o.out_trade_no).status == "paid" and hooks == [o.out_trade_no]


def test_notify_internal_error_returns_500(db, pay, client, monkeypatch):
    o = new_order(db)

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(service.sql_order, "get_order_for_update", boom)
    r = client.get("/pay/notify", params=notify_params(o.out_trade_no))
    assert (r.status_code, r.text) == (500, "fail")


def test_notify_logs_no_sign_or_query(db, pay, client, caplog):
    o = new_order(db)
    params = notify_params(o.out_trade_no)
    with caplog.at_level(logging.DEBUG):
        client.get("/pay/notify", params=params)
        client.get("/pay/notify", params=notify_params(o.out_trade_no, key="WRONGKEY"))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert o.out_trade_no in text
    assert params["sign"] not in text and KEY not in text and "sign=" not in text


def test_notify_log_escapes_newline_in_out_trade_no(db, pay, client, caplog):
    forged = "X\nINFO 伪造日志行\r\nY"
    with caplog.at_level(logging.DEBUG):
        r = client.get("/pay/notify", params=notify_params(forged, key="WRONGKEY"))
        client.get("/pay/notify", params=notify_params(forged))  # 验签通过、订单不存在，走到 handle_paid 的日志
    assert r.text == "fail"
    msgs = [rec.getMessage() for rec in caplog.records]
    assert msgs and all("\n" not in m and "\r" not in m for m in msgs)
    assert any("X\\nINFO" in m for m in msgs)


def test_notify_paid_sends_notice_once(db, pay, client, hooks, notices):
    o = new_order(db)
    params = notify_params(o.out_trade_no)
    client.get("/pay/notify", params=params)
    client.get("/pay/notify", params=params)
    assert notices == [o.out_trade_no] and hooks == [o.out_trade_no]
