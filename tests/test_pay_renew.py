"""
P5 付费续期：公共续期函数、kind=renew 开通钩子（幂等、Emby 先行、失败保持 paid）、补偿重试、查单退避。
SQLite + 假 Emby（sys.modules 桩）+ 假网关 + conftest 的假通知。
"""
import asyncio
import logging
import sys
import types
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

import bot
from bot.payments import entitlements, reconcile, service
from bot.sql_helper import Session
from bot.sql_helper import sql_code, sql_emby  # noqa: F401  注册 emby / Rcode 表模型
from bot.sql_helper.sql_order import PayOrder
from renew_helpers import FakeEmby, add_user, get_user
from test_pay_reconcile import FakeGateway, query_paid
from test_pay_service import make_pay

TOL = timedelta(seconds=30)


def run(coro):
    return asyncio.run(coro)


def near(a, b):
    return abs(a - b) < TOL


@pytest.fixture
def pay(monkeypatch):
    cfg = make_pay()
    monkeypatch.setattr(bot, "pay", cfg, raising=False)
    return cfg


@pytest.fixture
def emby(monkeypatch):
    fake = FakeEmby()
    mod = types.ModuleType("bot.func_helper.emby")
    mod.emby = fake
    monkeypatch.setitem(sys.modules, "bot.func_helper.emby", mod)
    return fake


@pytest.fixture
def renew_hook():
    entitlements.install_fulfillers()
    yield
    service.unregister_fulfiller("renew")
    service.unregister_fulfiller("register")  # P6 起 install_fulfillers 也注册 register


def set_order(no, **values):
    with Session() as s:
        s.query(PayOrder).filter(PayOrder.out_trade_no == no).update(values)
        s.commit()


def paid_order(db, days=30, paid_minutes_ago=0, tg=10086):
    o = db.create_order(tg, "renew", days, Decimal("1.00"))
    set_order(o.out_trade_no, status="paid", paid_at=datetime.now() - timedelta(minutes=paid_minutes_ago))
    return db.get_order(o.out_trade_no)


def notify_paid(no, money="30.00"):
    return run(service.handle_paid(no, "T1", money, "alipay", {"out_trade_no": no}, service.SOURCE_NOTIFY))


# ---------- 公共续期函数 ----------

def test_apply_renew_rules():
    now = datetime(2026, 12, 10, 12, 0, 0)
    u = sql_emby.Emby(tg=1, embyid="E", lv="b", ex=now + timedelta(days=3))
    out = entitlements.apply_renew(u, 30, now)
    assert u.ex == now + timedelta(days=33) and not out.expired and u.lv == "b"

    u = sql_emby.Emby(tg=1, embyid="E", lv="c", ex=now - timedelta(days=3))
    out = entitlements.apply_renew(u, 30, now)
    assert u.ex == now + timedelta(days=30) and out.expired and u.lv == "b"
    assert (out.lv_before, out.lv_after, out.ex_old) == ("c", "b", now - timedelta(days=3))

    u = sql_emby.Emby(tg=1, embyid="E", lv="c", ex=now + timedelta(days=1))  # 未到期的封禁不解
    out = entitlements.apply_renew(u, 30, now)
    assert u.lv == "c" and not out.expired

    u = sql_emby.Emby(tg=1, embyid="E", lv="b", ex=None)
    out = entitlements.apply_renew(u, 30, now)
    assert u.ex == now + timedelta(days=30) and not out.expired


def test_renew_requires_account(db):
    add_user(embyid=None, lv="d")
    with Session() as s:
        with pytest.raises(entitlements.NoEmbyAccount):
            entitlements.renew(10086, 30, session=s)
        with pytest.raises(entitlements.NoEmbyAccount):
            entitlements.renew(99999, 30, session=s)


# ---------- 开通钩子：经回调路径 ----------

def test_paid_renew_not_expired_extends(db, pay, emby, renew_hook, notices, messages):
    old_ex = datetime.now() + timedelta(days=10)
    add_user(lv="b", ex=old_ex)
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))
    assert notify_paid(o.out_trade_no) == service.RESULT_PAID
    got = db.get_order(o.out_trade_no)
    assert got.status == "fulfilled" and got.fulfilled_at is not None
    assert get_user().ex == old_ex + timedelta(days=30) and get_user().lv == "b"
    assert emby.calls == []
    # 先「已收到付款」，再「续期成功 + 新到期时间」，两条不重复
    assert notices == [o.out_trade_no]
    assert len(messages) == 1 and messages[0][0] == 10086
    text = messages[0][1]
    assert "续期成功" in text and (old_ex + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S") in text
    assert "已收到付款" not in text and "恢复正常" not in text


def test_paid_renew_expired_counts_from_now(db, pay, emby, renew_hook, messages):
    add_user(lv="b", ex=datetime.now() - timedelta(days=5))
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))
    notify_paid(o.out_trade_no)
    u = get_user()
    assert near(u.ex, datetime.now() + timedelta(days=30)) and u.lv == "b"
    assert emby.calls == [("E1", False)]
    assert db.get_order(o.out_trade_no).status == "fulfilled"
    assert "恢复正常" in messages[0][1]


def test_paid_renew_banned_user_unbanned(db, pay, emby, renew_hook):
    add_user(lv="c", ex=datetime.now() - timedelta(days=2))
    o = db.create_order(10086, "renew", 90, Decimal("1.00"))
    notify_paid(o.out_trade_no, money="90.00")
    u = get_user()
    assert u.lv == "b" and near(u.ex, datetime.now() + timedelta(days=90))
    assert emby.calls == [("E1", False)]


def test_paid_renew_whitelist_kept(db, pay, emby, renew_hook):
    add_user(lv="a", ex=datetime.now() - timedelta(days=2))
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))
    notify_paid(o.out_trade_no)
    assert get_user().lv == "a" and emby.calls == [("E1", False)]


# ---------- 幂等 ----------

def test_fulfill_twice_adds_days_once(db, pay, emby, messages):
    old_ex = datetime.now() + timedelta(days=10)
    add_user(lv="b", ex=old_ex)
    o = paid_order(db)
    assert run(entitlements.fulfill_renew(o)) == entitlements.FULFILLED
    assert run(entitlements.fulfill_renew(o)) == entitlements.ALREADY
    assert get_user().ex == old_ex + timedelta(days=30)
    assert len(messages) == 1  # 结果通知只发一次


def test_duplicate_callback_does_not_refulfill(db, pay, emby, renew_hook):
    old_ex = datetime.now() + timedelta(days=10)
    add_user(lv="b", ex=old_ex)
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))
    assert notify_paid(o.out_trade_no) == service.RESULT_PAID
    assert notify_paid(o.out_trade_no) == service.RESULT_DUPLICATE
    assert get_user().ex == old_ex + timedelta(days=30)


def test_fulfill_skips_non_paid(db, pay, emby):
    add_user(lv="b", ex=datetime.now() + timedelta(days=10))
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))  # pending
    assert run(entitlements.fulfill_renew(o)) == entitlements.SKIPPED
    assert db.get_order(o.out_trade_no).status == "pending"


def test_tx_rechecks_status_under_lock(db, pay, emby, monkeypatch):
    """预读时是 paid，但拿到行锁时别的执行者已改为 fulfilled：不再加天数。"""
    old_ex = datetime.now() + timedelta(days=10)
    add_user(lv="b", ex=old_ex)
    o = paid_order(db)
    real_preview = entitlements._preview

    def preview_then_other_finishes(no):
        result = real_preview(no)
        set_order(no, status="fulfilled")  # 模拟另一执行者在预读之后、加锁之前完成开通
        return result

    monkeypatch.setattr(entitlements, "_preview", preview_then_other_finishes)
    assert run(entitlements.fulfill_renew(o)) == entitlements.ALREADY
    assert get_user().ex == old_ex


# ---------- Emby 失败保持 paid，补偿后成功 ----------

@pytest.mark.parametrize("failure", ["false", "exception"])
def test_emby_failure_keeps_paid_then_retry_succeeds(db, pay, emby, renew_hook, messages, caplog, failure):
    add_user(lv="c", ex=datetime.now() - timedelta(days=3))
    if failure == "false":
        emby.fail = True
    else:
        emby.exc = ConnectionError("emby down")
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))
    with caplog.at_level(logging.ERROR):
        assert notify_paid(o.out_trade_no) == service.RESULT_PAID
    got = db.get_order(o.out_trade_no)
    assert got.status == "paid"
    u = get_user()
    assert u.lv == "c" and u.ex < datetime.now()  # 数据库未改
    assert any("开通钩子失败" in r.getMessage() for r in caplog.records)
    assert messages == []

    # 不到 1 分钟不补偿
    stats = run(reconcile.reconcile_once(gateway=FakeGateway()))
    assert stats.fulfill_retried == 0

    emby.fail, emby.exc = False, None
    set_order(o.out_trade_no, paid_at=datetime.now() - timedelta(minutes=2))
    stats = run(reconcile.reconcile_once(gateway=FakeGateway()))
    assert stats.fulfill_retried == 1 and stats.fulfill_ok == 1
    got = db.get_order(o.out_trade_no)
    assert got.status == "fulfilled" and got.fulfill_attempts == 1
    u = get_user()
    assert u.lv == "b" and near(u.ex, datetime.now() + timedelta(days=30))
    assert len(messages) == 1 and "续期成功" in messages[0][1]

    stats = run(reconcile.reconcile_once(gateway=FakeGateway()))  # 已 fulfilled，不再补偿
    assert stats.fulfill_retried == 0
    assert near(get_user().ex, datetime.now() + timedelta(days=30))


def test_no_account_keeps_paid(db, pay, emby, renew_hook):
    add_user(embyid=None, lv="d", ex=None)
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))
    notify_paid(o.out_trade_no)
    assert db.get_order(o.out_trade_no).status == "paid"


def test_just_expired_after_preview_still_unbans(db, pay, emby, monkeypatch):
    """预读时未过期（不解封），事务里发现已过期：数据库按过期处理，提交后补做解封。"""
    add_user(lv="c", ex=datetime.now() - timedelta(seconds=1))
    monkeypatch.setattr(entitlements, "_is_expired", lambda ex, now: False)
    o = paid_order(db)
    assert run(entitlements.fulfill_renew(o)) == entitlements.FULFILLED
    assert get_user().lv == "b" and emby.calls == [("E1", False)]


# ---------- 补偿重试：退避与上限 ----------

def test_retry_backoff_and_give_up(db, pay, emby, renew_hook, messages, caplog, monkeypatch):
    monkeypatch.setattr(reconcile, "MAX_FULFILL_ATTEMPTS", 3)
    add_user(lv="c", ex=datetime.now() - timedelta(days=1))
    emby.fail = True
    o = paid_order(db, paid_minutes_ago=5)
    no = o.out_trade_no
    t0 = datetime.now()

    s1 = run(reconcile.reconcile_once(gateway=FakeGateway(), now=t0))
    assert s1.fulfill_retried == 1 and s1.fulfill_failed == 1
    assert db.get_order(no).fulfill_attempts == 1

    # 第 1 次后至少等 2 分钟（含 30 秒容差）：1 分钟后不重试，2 分钟后重试
    assert run(reconcile.reconcile_once(gateway=FakeGateway(), now=t0 + timedelta(minutes=1))).fulfill_retried == 0
    assert run(reconcile.reconcile_once(gateway=FakeGateway(), now=t0 + timedelta(minutes=2))).fulfill_retried == 1
    assert db.get_order(no).fulfill_attempts == 2

    # 第 2 次后等 4 分钟
    t2 = t0 + timedelta(minutes=2)
    assert run(reconcile.reconcile_once(gateway=FakeGateway(), now=t2 + timedelta(minutes=2))).fulfill_retried == 0
    with caplog.at_level(logging.ERROR):
        s3 = run(reconcile.reconcile_once(gateway=FakeGateway(), now=t2 + timedelta(minutes=4)))
    assert s3.fulfill_gave_up == 1 and db.get_order(no).fulfill_attempts == 3
    assert any("需人工处理" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)
    assert messages and "人工处理" in messages[-1][1] and no in messages[-1][1]

    # 达到上限后不再自动重试
    later = run(reconcile.reconcile_once(gateway=FakeGateway(), now=t2 + timedelta(hours=5)))
    assert later.fulfill_retried == 0 and db.get_order(no).status == "paid"
    assert emby.calls == [("E1", False)] * 3


def test_backoff_schedule():
    assert [reconcile.fulfill_backoff(n).total_seconds() / 60 for n in range(1, 9)] == [2, 4, 8, 16, 32, 60, 60, 60]


def test_retry_skips_kind_without_hook(db, pay, caplog):
    o = db.create_order(10086, "register", 30, Decimal("1.00"))
    set_order(o.out_trade_no, status="paid", paid_at=datetime.now() - timedelta(minutes=5))
    with caplog.at_level(logging.INFO):
        stats = run(reconcile.reconcile_once(gateway=FakeGateway()))
    assert stats.fulfill_retried == 0
    got = db.get_order(o.out_trade_no)
    assert got.status == "paid" and got.fulfill_attempts == 0
    assert any("尚未注册开通钩子" in r.getMessage() for r in caplog.records)


def test_retry_limit_per_run(db, pay, monkeypatch):
    monkeypatch.setattr(reconcile, "MAX_FULFILL_PER_RUN", 2)
    calls = []

    async def hook(order):
        calls.append(order.out_trade_no)

    service.register_fulfiller("renew", hook)
    try:
        for i in range(3):
            paid_order(db, paid_minutes_ago=10 - i)
        stats = run(reconcile.reconcile_once(gateway=FakeGateway()))
    finally:
        service.unregister_fulfiller("renew")
    assert stats.fulfill_retried == 2 and len(calls) == 2


# ---------- 查单退避 ----------

def _expired(db, expired_ago, last_query_ago=None):
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))
    now = datetime.now()
    set_order(o.out_trade_no, status="expired", created_at=now - expired_ago - timedelta(minutes=15),
              expired_at=now - expired_ago,
              last_query_at=None if last_query_ago is None else now - last_query_ago)
    return o.out_trade_no


@pytest.mark.parametrize("expired_ago,last_ago,queried", [
    (timedelta(minutes=30), None, True),
    (timedelta(minutes=30), timedelta(seconds=100), True),     # 1 小时内：每轮（2 分钟）
    (timedelta(minutes=30), timedelta(seconds=60), False),
    (timedelta(hours=2), timedelta(minutes=5), False),         # 1–6 小时：每 10 分钟
    (timedelta(hours=2), timedelta(minutes=10), True),
    (timedelta(hours=10), timedelta(minutes=20), False),       # 6–24 小时：每 30 分钟
    (timedelta(hours=10), timedelta(minutes=30), True),
    (timedelta(hours=25), None, False),                        # 窗口外
])
def test_expired_query_backoff(db, pay, expired_ago, last_ago, queried):
    no = _expired(db, expired_ago, last_ago)
    gw = FakeGateway()
    run(reconcile.reconcile_once(gateway=gw))
    assert (gw.queried == [no]) is queried


def test_pending_always_queried_and_last_query_recorded(db, pay):
    o = db.create_order(10086, "renew", 30, Decimal("1.00"))
    set_order(o.out_trade_no, last_query_at=datetime.now() - timedelta(seconds=10))
    gw = FakeGateway({o.out_trade_no: RuntimeError("boom")})
    now = datetime.now()
    run(reconcile.reconcile_once(gateway=gw, now=now))
    assert gw.queried == [o.out_trade_no]
    assert db.get_order(o.out_trade_no).last_query_at == now  # 查单失败也记录


def test_expired_unpaid_order_queries_per_day(db, pay):
    """一笔一直未付的过期订单，按 2 分钟一轮跑满 24 小时窗口：查单次数从约 720 降到约 96。"""
    no = _expired(db, timedelta(0))
    t0 = db.get_order(no).expired_at
    gw = FakeGateway()
    for i in range(1, 24 * 30 + 1):
        run(reconcile.reconcile_once(gateway=gw, now=t0 + timedelta(seconds=120 * i)))
    n = len(gw.queried)
    assert 90 <= n <= 100, n
    assert gw.queried.count(no) == n


def test_backoff_skipped_orders_do_not_take_slots(db, pay, monkeypatch):
    monkeypatch.setattr(reconcile, "MAX_ORDERS_PER_RUN", 1)
    _expired(db, timedelta(minutes=5), timedelta(seconds=30))   # 较新但未到查单时间
    due = _expired(db, timedelta(minutes=50), None)
    gw = FakeGateway()
    run(reconcile.reconcile_once(gateway=gw))
    assert gw.queried == [due]


def test_expired_backoff_paid_still_caught(db, pay, notices):
    no = _expired(db, timedelta(hours=3), timedelta(minutes=11))
    stats = run(reconcile.reconcile_once(gateway=FakeGateway({no: query_paid(no)})))
    assert stats.paid == 1 and db.get_order(no).status == "paid" and notices == [no]
