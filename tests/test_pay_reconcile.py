"""
P4 定时对账与订单过期：SQLite + 假网关 + 假到账通知（conftest 的 notices）。
"""
import asyncio
import logging
import sys
import types
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

import bot
from bot.payments import reconcile, service
from bot.payments.base import PaymentGatewayError, QueryResult
from bot.sql_helper import Session
from bot.sql_helper.sql_order import PayOrder
from conftest import ROOT
from test_pay_service import make_pay


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def pay(monkeypatch):
    cfg = make_pay()
    monkeypatch.setattr(bot, "pay", cfg, raising=False)
    return cfg


@pytest.fixture
def hooks():
    calls = []

    async def fulfill(order):
        calls.append(order.out_trade_no)

    service.register_fulfiller("renew", fulfill)
    yield calls
    service.unregister_fulfiller("renew")


def query_paid(no, money="30.00", pid="1001", status=1):
    return QueryResult(out_trade_no=no, trade_no="T" + no[-6:], pay_type="alipay",
                       money=Decimal(money), status=status, paid=status == 1,
                       raw={"pid": pid, "out_trade_no": no, "money": money, "status": status})


def query_unpaid(no):
    return query_paid(no, status=0)


class FakeGateway:
    """按订单号返回预设结果：QueryResult、异常实例，或 callable(no) -> QueryResult（可在查单时插入回调）。"""

    def __init__(self, answers=None, default=None):
        self.answers = answers or {}
        self.default = default
        self.queried = []

    async def query_order(self, out_trade_no):
        self.queried.append(out_trade_no)
        ans = self.answers.get(out_trade_no, self.default)
        if isinstance(ans, Exception):
            raise ans
        if callable(ans):
            ans = ans(out_trade_no)
            if asyncio.iscoroutine(ans):
                ans = await ans
        if ans is None:
            return query_unpaid(out_trade_no)
        return ans


def new_order(db, age_minutes=0):
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))
    if age_minutes:
        _set(o.out_trade_no, created_at=datetime.now() - timedelta(minutes=age_minutes))
    return o


def _set(no, **values):
    with Session() as s:
        s.query(PayOrder).filter(PayOrder.out_trade_no == no).update(values)
        s.commit()


def expired_order(db, hours_ago):
    o = new_order(db, age_minutes=hours_ago * 60 + 30)
    _set(o.out_trade_no, status="expired", expired_at=datetime.now() - timedelta(hours=hours_ago))
    return o


def status(db, o):
    return db.get_order(o.out_trade_no).status


# ---------- 回调丢失 ----------

def test_lost_callback_becomes_paid_once(db, pay, hooks, notices):
    o = new_order(db)
    gw = FakeGateway({o.out_trade_no: query_paid(o.out_trade_no)})
    stats = run(reconcile.reconcile_once(gateway=gw))
    assert stats.paid == 1 and status(db, o) == "paid"
    assert hooks == [o.out_trade_no] and notices == [o.out_trade_no]
    got = db.get_order(o.out_trade_no)
    assert got.trade_no == "T" + o.out_trade_no[-6:] and got.paid_at is not None

    stats2 = run(reconcile.reconcile_once(gateway=gw))
    assert stats2.checked == 0 and gw.queried == [o.out_trade_no]  # paid 不再是候选
    assert hooks == [o.out_trade_no] and notices == [o.out_trade_no]


# ---------- 未付：未超时保持 pending，超时置 expired ----------

def test_unpaid_not_timed_out_stays_pending(db, pay, notices):
    o = new_order(db, age_minutes=5)
    stats = run(reconcile.reconcile_once(gateway=FakeGateway()))
    assert stats.not_paid == 1 and stats.expired == 0 and status(db, o) == "pending"
    assert notices == []


def test_unpaid_timed_out_becomes_expired_after_query(db, pay, notices):
    o = new_order(db, age_minutes=16)
    gw = FakeGateway()
    stats = run(reconcile.reconcile_once(gateway=gw))
    assert gw.queried == [o.out_trade_no]  # 先查单再过期
    assert stats.expired == 1 and status(db, o) == "expired"
    assert db.get_order(o.out_trade_no).expired_at is not None and notices == []


def test_timeout_uses_order_expire_minutes(db, pay, monkeypatch):
    monkeypatch.setattr(bot, "pay", make_pay(order_expire_minutes=60), raising=False)
    o = new_order(db, age_minutes=30)
    run(reconcile.reconcile_once(gateway=FakeGateway()))
    assert status(db, o) == "pending"
    run(reconcile.reconcile_once(gateway=FakeGateway(), now=datetime.now() + timedelta(minutes=31)))
    assert status(db, o) == "expired"


# ---------- 查单报错 ----------

def test_query_error_does_not_expire_and_continues(db, pay, hooks, notices, caplog):
    bad = new_order(db, age_minutes=30)
    good = new_order(db, age_minutes=20)
    gw = FakeGateway({bad.out_trade_no: PaymentGatewayError("易支付请求失败 /api.php?act=order: TimeoutError"),
                      good.out_trade_no: query_paid(good.out_trade_no)})
    with caplog.at_level(logging.WARNING):
        stats = run(reconcile.reconcile_once(gateway=gw))
    assert gw.queried == [bad.out_trade_no, good.out_trade_no]
    assert status(db, bad) == "pending" and status(db, good) == "paid"
    assert stats.errors == 1 and stats.paid == 1 and stats.expired == 0
    assert notices == [good.out_trade_no]
    assert any("对账查单失败" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


def test_unexpected_exception_also_isolated(db, pay):
    bad = new_order(db, age_minutes=30)
    good = new_order(db, age_minutes=20)
    gw = FakeGateway({bad.out_trade_no: RuntimeError("boom")})
    stats = run(reconcile.reconcile_once(gateway=gw))
    assert status(db, bad) == "pending" and status(db, good) == "expired" and stats.errors == 1


# ---------- 过期后才付款 ----------

def test_expired_in_window_paid(db, pay, hooks, notices):
    o = expired_order(db, hours_ago=2)
    stats = run(reconcile.reconcile_once(gateway=FakeGateway({o.out_trade_no: query_paid(o.out_trade_no)})))
    assert stats.paid == 1 and status(db, o) == "paid"
    assert hooks == [o.out_trade_no] and notices == [o.out_trade_no]


def test_expired_outside_window_not_queried(db, pay):
    o = expired_order(db, hours_ago=reconcile.EXPIRED_LOOKBACK_HOURS + 1)
    gw = FakeGateway({o.out_trade_no: query_paid(o.out_trade_no)})
    run(reconcile.reconcile_once(gateway=gw))
    assert gw.queried == [] and status(db, o) == "expired"


def test_expired_in_window_unpaid_stays_expired(db, pay, caplog):
    o = expired_order(db, hours_ago=1)
    gw = FakeGateway({o.out_trade_no: PaymentGatewayError("易支付查单失败: code='-1' msg='订单不存在'")})
    with caplog.at_level(logging.INFO):
        stats = run(reconcile.reconcile_once(gateway=gw))
    assert status(db, o) == "expired" and stats.errors == 1
    # 过期窗口里的查单失败只记 info，不刷 warning
    assert not any(r.levelno >= logging.WARNING and "对账查单失败" in r.getMessage() for r in caplog.records)
    run(reconcile.reconcile_once(gateway=FakeGateway()))
    assert status(db, o) == "expired"


# ---------- 金额 / pid 不符 ----------

@pytest.mark.parametrize("over", [dict(money="0.01"), dict(pid="9999")])
def test_mismatch_does_not_change_order(db, pay, hooks, notices, over):
    o = new_order(db, age_minutes=30)  # 已超时也不过期
    gw = FakeGateway({o.out_trade_no: query_paid(o.out_trade_no, **over)})
    stats = run(reconcile.reconcile_once(gateway=gw))
    got = db.get_order(o.out_trade_no)
    assert stats.mismatch == 1 and got.status == "pending" and got.trade_no is None
    assert hooks == [] and notices == []


# ---------- 开关 / 配置 ----------

def test_disabled_returns_immediately(db, monkeypatch):
    monkeypatch.setattr(bot, "pay", make_pay(status=False), raising=False)
    o = new_order(db, age_minutes=30)
    gw = FakeGateway({o.out_trade_no: query_paid(o.out_trade_no)})
    stats = run(reconcile.reconcile_once(gateway=gw))
    assert stats.skipped == "disabled" and gw.queried == [] and status(db, o) == "pending"


def test_incomplete_config_skips(db, monkeypatch):
    monkeypatch.setattr(bot, "pay", make_pay(key=None), raising=False)
    o = new_order(db, age_minutes=30)
    stats = run(reconcile.reconcile_once())
    assert stats.skipped == "config" and status(db, o) == "pending"


# ---------- 回调与对账先后到达 ----------

def test_notify_then_reconcile_notifies_once(db, pay, hooks, notices):
    o = new_order(db)

    async def callback_first(no):
        # 对账已取出候选（pending），查单途中回调先到并把订单改为 paid
        r = await service.handle_paid(no, "T1", "30.00", "alipay", {"out_trade_no": no}, service.SOURCE_NOTIFY)
        assert r == service.RESULT_PAID
        return query_paid(no)

    stats = run(reconcile.reconcile_once(gateway=FakeGateway({o.out_trade_no: callback_first})))
    assert stats.duplicate == 1 and stats.paid == 0
    assert status(db, o) == "paid" and hooks == [o.out_trade_no] and notices == [o.out_trade_no]


def test_reconcile_then_notify_notifies_once(db, pay, hooks, notices):
    o = new_order(db)
    run(reconcile.reconcile_once(gateway=FakeGateway({o.out_trade_no: query_paid(o.out_trade_no)})))
    r = run(service.handle_paid(o.out_trade_no, "T1", "30.00", "alipay", {}, service.SOURCE_NOTIFY))
    assert r == service.RESULT_DUPLICATE
    assert hooks == [o.out_trade_no] and notices == [o.out_trade_no]


def test_timed_out_order_paid_by_callback_during_query_not_expired(db, pay, notices):
    o = new_order(db, age_minutes=30)

    async def paid_meanwhile(no):
        await service.handle_paid(no, "T1", "30.00", "alipay", {}, service.SOURCE_NOTIFY)
        return query_unpaid(no)  # 查单结果是付款前的旧状态

    run(reconcile.reconcile_once(gateway=FakeGateway({o.out_trade_no: paid_meanwhile})))
    assert status(db, o) == "paid" and notices == [o.out_trade_no]


# ---------- 通知失败不影响订单 ----------

def test_notify_failure_keeps_paid(db, pay, hooks, caplog):
    async def broken(order):
        raise ConnectionError("telegram down\nFAKE LINE")

    old = service.set_paid_notifier(broken)
    try:
        o = new_order(db)
        with caplog.at_level(logging.WARNING):
            run(reconcile.reconcile_once(gateway=FakeGateway({o.out_trade_no: query_paid(o.out_trade_no)})))
    finally:
        service.set_paid_notifier(old)
    assert status(db, o) == "paid" and hooks == [o.out_trade_no]  # 通知失败仍调用开通钩子
    msgs = [r.getMessage() for r in caplog.records if "到账通知发送失败" in r.getMessage()]
    assert msgs and "\n" not in msgs[0]


def test_paid_notice_text_neutral(db):
    o = db.create_order(10086, "register", 30, Decimal("1.00"))
    text = service.paid_notice_text(o)
    assert "已收到付款" in text and o.out_trade_no in text and "30.00" in text
    assert "开通成功" not in text and "已开通" not in text


def test_default_notifier_sends_private_message(db, monkeypatch):
    sent = []

    class FakeClient:
        async def send_message(self, chat_id, text):
            sent.append((chat_id, text))

    monkeypatch.setattr(bot, "bot", FakeClient(), raising=False)
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))
    run(service._default_paid_notifier(o))
    assert sent == [(10086, service.paid_notice_text(o))]


# ---------- 单实例、数量和时长上限 ----------

def test_single_instance(db, pay):
    o = new_order(db)
    gate = asyncio.Event

    async def main():
        started, release = gate(), gate()

        async def slow(no):
            started.set()
            await release.wait()
            return query_unpaid(no)

        gw = FakeGateway({o.out_trade_no: slow})
        first = asyncio.create_task(reconcile.reconcile_once(gateway=gw))
        await started.wait()
        second = await reconcile.reconcile_once(gateway=gw)
        release.set()
        return await first, second

    first, second = run(main())
    assert second.skipped == "running" and first.checked == 1
    assert run(reconcile.reconcile_once(gateway=FakeGateway())).skipped == ""  # 标志已复位


def test_max_orders_per_run(db, pay, monkeypatch):
    monkeypatch.setattr(reconcile, "MAX_ORDERS_PER_RUN", 2)
    for _ in range(3):
        new_order(db)
    gw = FakeGateway()
    stats = run(reconcile.reconcile_once(gateway=gw))
    assert stats.checked == 2 and len(gw.queried) == 2


def test_pending_first_then_expired_in_window(db, pay, monkeypatch):
    monkeypatch.setattr(reconcile, "MAX_ORDERS_PER_RUN", 2)
    e = expired_order(db, hours_ago=1)
    p = new_order(db)
    gw = FakeGateway()
    run(reconcile.reconcile_once(gateway=gw))
    assert gw.queried == [p.out_trade_no, e.out_trade_no]


def test_max_run_seconds(db, pay):
    orders = [new_order(db) for _ in range(3)]
    ticks = iter([0, 0, reconcile.MAX_RUN_SECONDS + 1, reconcile.MAX_RUN_SECONDS + 1])
    gw = FakeGateway()
    stats = run(reconcile.reconcile_once(gateway=gw, clock=lambda: next(ticks)))
    assert stats.truncated and stats.checked == 1 and gw.queried == [orders[0].out_trade_no]


# ---------- 日志转义 ----------

def test_reconcile_logs_escape_gateway_msg(db, pay, caplog):
    o = new_order(db, age_minutes=30)
    gw = FakeGateway({o.out_trade_no: PaymentGatewayError("易支付查单失败: msg=bad\nERROR forged line")})
    with caplog.at_level(logging.DEBUG):
        run(reconcile.reconcile_once(gateway=gw))
    msgs = [r.getMessage() for r in caplog.records]
    assert any("forged line" in m for m in msgs)
    assert all("\n" not in m for m in msgs)


# ---------- 调度注册 ----------

def test_scheduler_registration(monkeypatch):
    jobs = []

    class FakeScheduler:
        def add_job(self, func, trigger, **kwargs):
            jobs.append((func, trigger, kwargs))

    fake_sched_mod = types.ModuleType("bot.func_helper.scheduler")
    fake_sched_mod.scheduler = FakeScheduler()
    fake_func_helper = types.ModuleType("bot.func_helper")
    fake_func_helper.__path__ = [str(ROOT / "bot" / "func_helper")]
    fake_pkg = types.ModuleType("bot.scheduler")  # 跳过 bot/scheduler/__init__.py（会导入整套 Pyrogram 任务）
    fake_pkg.__path__ = [str(ROOT / "bot" / "scheduler")]
    for name, mod in (("bot.func_helper", fake_func_helper), ("bot.func_helper.scheduler", fake_sched_mod),
                      ("bot.scheduler", fake_pkg)):
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "bot.scheduler.pay_reconcile", raising=False)

    import importlib
    mod = importlib.import_module("bot.scheduler.pay_reconcile")
    assert len(jobs) == 1
    func, trigger, kwargs = jobs[0]
    assert func is mod.pay_reconcile and trigger == "interval"
    assert kwargs["seconds"] == reconcile.RECONCILE_INTERVAL_SECONDS == 120
    assert kwargs["max_instances"] == 1 and kwargs["coalesce"] is True and kwargs["id"] == "pay_reconcile"
    # P5：导入时注册 renew 开通钩子
    from bot.payments import entitlements
    assert service.get_fulfiller("renew") is entitlements.fulfill_renew
    service.unregister_fulfiller("renew")
    monkeypatch.delitem(sys.modules, "bot.scheduler.pay_reconcile", raising=False)
