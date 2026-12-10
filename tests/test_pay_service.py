"""
P3 订单服务：start_order、handle_paid（幂等、金额、expired -> paid、钩子）、confirm_by_query、notify_raw 脱敏。
"""
import asyncio
import json
import logging
from decimal import Decimal

import pytest
from pydantic import SecretStr

import bot
from bot.payments import service
from bot.payments.base import CreateResult, PaymentConfigError, PaymentGatewayError, QueryResult
from bot.schemas.schemas import Pay

KEY = "TESTKEY0123456789"


def run(coro):
    return asyncio.run(coro)


def make_pay(**over):
    data = dict(status=True, gateway_url="https://pay.example.com/", pid="1001", key=SecretStr(KEY),
                notify_domain="bot.example.com", unit_price=Decimal("1.00"), min_days=30, max_days=365,
                order_expire_minutes=15)
    data.update(over)
    return Pay(**data)


@pytest.fixture
def pay(monkeypatch):
    cfg = make_pay()
    monkeypatch.setattr(bot, "pay", cfg, raising=False)
    return cfg


@pytest.fixture
def hooks():
    """注册 register/renew 两个记录调用的钩子，用例结束后注销。"""
    calls = []

    async def fulfill(order):
        calls.append((order.out_trade_no, order.kind, order.status))

    for kind in ("register", "renew"):
        service.register_fulfiller(kind, fulfill)
    yield calls
    for kind in ("register", "renew"):
        service.unregister_fulfiller(kind)


class FakeGateway:
    def __init__(self, create_exc=None, query=None):
        self.create_exc = create_exc
        self.query = query
        self.created = []

    async def create_order(self, **kw):
        self.created.append(kw)
        if self.create_exc:
            raise self.create_exc
        return CreateResult(trade_no="T1", kind="qrcode", value="weixin://x")

    async def query_order(self, out_trade_no):
        return self.query


def new_order(db, days=30, kind="renew"):
    return db.create_order(10086, kind, days, Decimal("1.00"))


def paid(no, money="30.00", trade_no="T1", raw=None, source=service.SOURCE_NOTIFY):
    return run(service.handle_paid(no, trade_no, money, "alipay", raw or {"out_trade_no": no}, source))


# ---------- start_order ----------

def test_start_order_ok(db, pay):
    gw = FakeGateway()
    started = run(service.start_order(10086, "renew", "30", "alipay", "1.2.3.4", gateway=gw))
    assert started.amount == Decimal("30.00") and started.result.trade_no == "T1"
    sent = gw.created[0]
    assert sent["notify_url"] == "https://bot.example.com/pay/notify"
    assert sent["amount"] == Decimal("30.00") and sent["out_trade_no"] == started.out_trade_no
    assert db.get_order(started.out_trade_no).status == "pending"


@pytest.mark.parametrize("days", [29, 366, "abc", "30.5"])
def test_start_order_days_out_of_range(db, pay, days):
    gw = FakeGateway()
    with pytest.raises(ValueError):
        run(service.start_order(10086, "renew", days, "alipay", "1.2.3.4", gateway=gw))
    assert gw.created == []
    assert db.get_unfinished_orders(10086) == []


def test_start_order_disabled(db, monkeypatch):
    monkeypatch.setattr(bot, "pay", make_pay(status=False), raising=False)
    with pytest.raises(PaymentConfigError):
        run(service.start_order(10086, "renew", 30, "alipay", "1.2.3.4", gateway=FakeGateway()))
    assert db.get_unfinished_orders(10086) == []


def test_start_order_invalid_pay_type(db, pay):
    with pytest.raises(ValueError):
        run(service.start_order(10086, "renew", 30, "qqpay", "1.2.3.4", gateway=FakeGateway()))


def test_start_order_gateway_failure_leaves_no_pending(db, pay):
    gw = FakeGateway(create_exc=PaymentGatewayError("boom"))
    with pytest.raises(PaymentGatewayError):
        run(service.start_order(10086, "register", 30, "wxpay", "1.2.3.4", gateway=gw))
    assert db.get_unfinished_orders(10086) == []
    no = gw.created[0]["out_trade_no"]
    assert db.get_order(no).status == "expired"


@pytest.mark.parametrize("domain", ["bot.example.com", "https://bot.example.com/", "http://bot.example.com"])
def test_build_notify_url(domain):
    assert service.build_notify_url(domain) == "https://bot.example.com/pay/notify"


def test_build_notify_url_missing():
    with pytest.raises(PaymentConfigError):
        service.build_notify_url("")


# ---------- handle_paid ----------

def test_handle_paid_once_then_duplicate(db, pay, hooks):
    o = new_order(db)
    assert paid(o.out_trade_no) == service.RESULT_PAID
    assert paid(o.out_trade_no) == service.RESULT_DUPLICATE
    assert hooks == [(o.out_trade_no, "renew", "paid")]
    got = db.get_order(o.out_trade_no)
    assert got.status == "paid" and got.trade_no == "T1" and got.pay_type == "alipay" and got.paid_at


def test_handle_paid_fulfilled_is_duplicate(db, pay, hooks):
    o = new_order(db)
    paid(o.out_trade_no)
    assert db.mark_order_fulfilled(o.out_trade_no)
    assert paid(o.out_trade_no) == service.RESULT_DUPLICATE
    assert len(hooks) == 1


@pytest.mark.parametrize("money", ["29.99", "30.01", "abc", "", None, "NaN"])
def test_handle_paid_amount_mismatch(db, pay, hooks, money):
    o = new_order(db)
    assert paid(o.out_trade_no, money=money) == service.RESULT_AMOUNT_MISMATCH
    assert db.get_order(o.out_trade_no).status == "pending" and hooks == []


@pytest.mark.parametrize("money", ["30", "30.0", "30.00"])
def test_handle_paid_amount_decimal_equal(db, pay, money):
    o = new_order(db)
    assert paid(o.out_trade_no, money=money) == service.RESULT_PAID


def test_handle_paid_unknown_order(db, pay, hooks):
    assert paid("nope") == service.RESULT_NOT_FOUND
    assert hooks == []


def test_handle_paid_expired_becomes_paid(db, pay, hooks, caplog):
    o = new_order(db)
    assert db.mark_order_expired(o.out_trade_no)
    with caplog.at_level(logging.WARNING):
        assert paid(o.out_trade_no) == service.RESULT_PAID
    assert db.get_order(o.out_trade_no).status == "paid"
    assert len(hooks) == 1
    assert any("已过期订单" in r.getMessage() for r in caplog.records)


def test_handle_paid_without_fulfiller_only_logs(db, pay, caplog):
    o = new_order(db)
    with caplog.at_level(logging.INFO):
        assert paid(o.out_trade_no) == service.RESULT_PAID
    assert db.get_order(o.out_trade_no).status == "paid"
    assert any("尚未注册开通钩子" in r.getMessage() for r in caplog.records)


def test_hook_failure_keeps_paid(db, pay):
    async def broken(order):
        raise RuntimeError("emby down")

    service.register_fulfiller("renew", broken)
    try:
        o = new_order(db)
        assert paid(o.out_trade_no) == service.RESULT_PAID
        assert db.get_order(o.out_trade_no).status == "paid"
    finally:
        service.unregister_fulfiller("renew")


def test_hook_runs_after_commit(db, pay):
    seen = []

    async def check(order):
        seen.append(db.get_order(order.out_trade_no).status)  # 另一个 Session 能读到 paid 说明已提交

    service.register_fulfiller("renew", check)
    try:
        o = new_order(db)
        paid(o.out_trade_no)
    finally:
        service.unregister_fulfiller("renew")
    assert seen == ["paid"]


def test_notify_raw_sanitized(db, pay):
    o = new_order(db)
    raw = {"out_trade_no": o.out_trade_no, "money": "30.00", "sign": "abc", "sign_type": "MD5",
           "key": KEY, "KEY": KEY, "trade_status": "TRADE_SUCCESS"}
    paid(o.out_trade_no, raw=raw)
    stored = db.get_order(o.out_trade_no).notify_raw
    data = json.loads(stored)
    assert set(data) == {"out_trade_no", "money", "trade_status"}
    assert KEY not in stored and "abc" not in stored


def test_handle_paid_rejects_unknown_source(db, pay):
    with pytest.raises(ValueError):
        paid("x", source="other")


def test_register_fulfiller_unknown_kind():
    async def f(order):
        pass

    with pytest.raises(ValueError):
        service.register_fulfiller("vip", f)


# ---------- confirm_by_query（P4 对账路径）----------

def query_result(no, money="30.00", pid="1001", status=1):
    raw = {"code": 1, "out_trade_no": no, "trade_no": "T9", "type": "wxpay", "pid": pid, "money": money,
           "status": status}
    if pid is None:
        raw.pop("pid")
    return QueryResult(out_trade_no=no, trade_no="T9", pay_type="wxpay",
                       money=Decimal(money) if money else None, status=status, paid=status == 1, raw=raw)


def test_confirm_by_query_paid(db, pay, hooks):
    o = new_order(db)
    gw = FakeGateway(query=query_result(o.out_trade_no))
    assert run(service.confirm_by_query(o.out_trade_no, gateway=gw)) == service.RESULT_PAID
    got = db.get_order(o.out_trade_no)
    assert got.status == "paid" and got.trade_no == "T9"
    assert "key" not in json.loads(got.notify_raw)
    assert len(hooks) == 1
    # 回调随后到达：幂等
    assert paid(o.out_trade_no) == service.RESULT_DUPLICATE and len(hooks) == 1


@pytest.mark.parametrize("over,expected", [
    (dict(money="29.00"), service.RESULT_AMOUNT_MISMATCH),
    (dict(money=None), service.RESULT_AMOUNT_MISMATCH),
    (dict(pid="9999"), service.RESULT_PID_MISMATCH),
    (dict(pid=None), service.RESULT_PID_MISMATCH),
    (dict(status=0), service.RESULT_NOT_PAID),
])
def test_confirm_by_query_rejects(db, pay, hooks, caplog, over, expected):
    o = new_order(db)
    gw = FakeGateway(query=query_result(o.out_trade_no, **over))
    with caplog.at_level(logging.WARNING):
        assert run(service.confirm_by_query(o.out_trade_no, gateway=gw)) == expected
    assert db.get_order(o.out_trade_no).status == "pending" and hooks == []
    if expected != service.RESULT_NOT_PAID:
        assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_confirm_by_query_unknown_order(db, pay):
    assert run(service.confirm_by_query("nope", gateway=FakeGateway())) == service.RESULT_NOT_FOUND
