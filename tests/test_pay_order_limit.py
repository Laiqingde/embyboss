"""
P5 下单限流（service.start_order）与面板纯逻辑（bot/payments/renew_flow.py）。
"""
import asyncio
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

import bot
from bot.payments import renew_flow, service
from bot.payments.base import CreateResult, PaymentGatewayError
from bot.sql_helper import Session
from bot.sql_helper.sql_order import PayOrder
from test_pay_service import FakeGateway, make_pay


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def pay(monkeypatch):
    cfg = make_pay()
    monkeypatch.setattr(bot, "pay", cfg, raising=False)
    return cfg


def start(gw, days=30, pay_type="alipay", tg=10086):
    return run(service.start_order(tg, "renew", days, pay_type, "127.0.0.1", gateway=gw))


def all_orders():
    with Session() as s:
        return s.query(PayOrder).order_by(PayOrder.created_at).all()


def set_order(no, **values):
    with Session() as s:
        s.query(PayOrder).filter(PayOrder.out_trade_no == no).update(values)
        s.commit()


# ---------- 已有 pending：复用，不新建 ----------

def test_pending_order_reused(db, pay):
    gw = FakeGateway()
    first = start(gw, days=30)
    assert not first.reused and first.days == 30 and first.pay_type == "alipay"
    assert first.expire_at == db.get_order(first.out_trade_no).created_at + timedelta(minutes=15)
    stored = db.get_order(first.out_trade_no)
    assert (stored.pay_kind, stored.pay_value, stored.trade_no) == ("qrcode", "weixin://x", "T1")

    second = start(gw, days=60, pay_type="wxpay")
    assert second.reused and second.out_trade_no == first.out_trade_no
    assert second.days == 30 and second.amount == Decimal("30.00") and second.pay_type == "alipay"
    assert second.result == CreateResult(trade_no="T1", kind="qrcode", value="weixin://x")
    assert len(gw.created) == 1 and len(all_orders()) == 1


def test_pending_without_payment_info_rejected(db, pay):
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))  # 没有保存支付链接（如正在下单）
    gw = FakeGateway()
    with pytest.raises(service.OrderLimitError, match="待支付"):
        start(gw)
    assert gw.created == [] and len(all_orders()) == 1 and o.out_trade_no


def test_timed_out_pending_not_counted(db, pay):
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))
    set_order(o.out_trade_no, created_at=datetime.now() - timedelta(minutes=20))  # 已超时、等对账置 expired
    r = start(FakeGateway())
    assert not r.reused and r.out_trade_no != o.out_trade_no


def test_other_user_not_affected(db, pay):
    gw = FakeGateway()
    a = start(gw, tg=1)
    b = start(gw, tg=2)
    assert not b.reused and a.out_trade_no != b.out_trade_no


def test_concurrent_double_click_creates_one(db, pay):
    gw = FakeGateway()

    async def both():
        return await asyncio.gather(
            service.start_order(10086, "renew", 30, "alipay", "127.0.0.1", gateway=gw),
            service.start_order(10086, "renew", 30, "alipay", "127.0.0.1", gateway=gw))

    r1, r2 = run(both())
    assert len(gw.created) == 1 and len(all_orders()) == 1
    assert sorted([r1.reused, r2.reused]) == [False, True]


# ---------- 频率限制 ----------

def test_min_interval_after_gateway_failure(db, pay):
    with pytest.raises(PaymentGatewayError):
        start(FakeGateway(create_exc=PaymentGatewayError("down")))
    assert all_orders()[0].status == "expired"
    gw = FakeGateway()
    with pytest.raises(service.OrderLimitError, match="秒后再试"):
        start(gw)
    assert gw.created == []

    set_order(all_orders()[0].out_trade_no, created_at=datetime.now() - timedelta(seconds=61))
    assert not start(gw).reused


def test_hourly_limit(db, pay):
    now = datetime.now()
    for i in range(service.MAX_ORDERS_PER_HOUR):
        o = db.create_order(10086, "renew", 30, Decimal("1.00"))
        set_order(o.out_trade_no, status="expired", created_at=now - timedelta(minutes=50 - i * 5))
    gw = FakeGateway()
    with pytest.raises(service.OrderLimitError, match="一小时内"):
        start(gw)
    assert gw.created == []

    # 最早那单滑出 1 小时窗口后可以再下单
    first = all_orders()[0]
    set_order(first.out_trade_no, created_at=now - timedelta(minutes=61))
    assert not start(gw).reused


def test_validation_before_limit(db, pay):
    start(FakeGateway())
    with pytest.raises(ValueError):  # 参数错误优先于限流提示
        start(FakeGateway(), days=1)


# ---------- 面板纯逻辑 ----------

def test_pay_renew_visible():
    assert renew_flow.pay_renew_visible(make_pay(status=True), True)
    assert not renew_flow.pay_renew_visible(make_pay(status=False), True)
    assert not renew_flow.pay_renew_visible(make_pay(status=True), False)
    assert not renew_flow.pay_renew_visible(None, True)


def test_days_prompt_and_confirm():
    p = make_pay(unit_price=Decimal("0.50"), min_days=30, max_days=3650)
    text = renew_flow.days_prompt_text(p)
    assert "0.50 元/天" in text and "30–3650" in text
    assert renew_flow.amount_for(p, 45) == Decimal("22.50")
    assert "22.50 元" in renew_flow.confirm_text(45, Decimal("22.50"))


def test_go_callback_roundtrip():
    data = renew_flow.go_callback(90, "wxpay")
    assert data == "payrenew_go-90-wxpay" and len(data.encode()) <= 64
    assert renew_flow.parse_go_callback(data) == (90, "wxpay")
    for bad in ("payrenew_go-90-paypal", "payrenew_go-x-alipay", "payrenew_go-90", "pay_renew", None,
                "payrenew_go--1-alipay"):
        assert renew_flow.parse_go_callback(bad) is None


def _started(kind, value, reused=False):
    return service.StartedOrder(out_trade_no="20261210000000abcdef", amount=Decimal("30.00"),
                                result=CreateResult(trade_no="T1", kind=kind, value=value), days=30,
                                pay_type="wxpay", expire_at=datetime(2026, 12, 10, 12, 15), reused=reused)


def test_payment_message_kinds():
    m = renew_flow.payment_message(_started("payurl", "https://pay.example.com/x"))
    assert m.url == "https://pay.example.com/x" and m.qr_content == "https://pay.example.com/x"
    assert "扫描二维码" in m.text and "前往支付" in m.text
    assert "20261210000000abcdef" in m.text and "30.00 元" in m.text and "2026-12-10 12:15" in m.text
    assert "微信支付" in m.text and "已有一笔" not in m.text

    m = renew_flow.payment_message(_started("qrcode", "weixin://wxpay/x"))
    assert m.url is None and m.qr_content == "weixin://wxpay/x"

    m = renew_flow.payment_message(_started("urlscheme", "alipays://x", reused=True))
    assert m.url is None and m.qr_content == "alipays://x" and "alipays://x" in m.text
    assert "已有一笔待支付" in m.text


def test_qr_renders_for_payment_content():
    from bot.payments.qr import render_qrcode_png
    assert render_qrcode_png(renew_flow.payment_message(_started("qrcode", "weixin://x")).qr_content) \
        .startswith(b"\x89PNG")
