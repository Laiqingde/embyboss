import re
from datetime import datetime, timedelta
from decimal import Decimal

import pytest


def test_gen_out_trade_no_unique_and_opaque(db):
    nos = {db.gen_out_trade_no() for _ in range(2000)}
    assert len(nos) == 2000
    for no in list(nos)[:20]:
        assert re.fullmatch(r"\d{14}[0-9a-f]{16}", no)
        assert len(no) <= 64


def test_create_and_get(db):
    order = db.create_order(123456789, db.KIND_REGISTER, 31, Decimal("0.33"))
    assert order is not None
    assert order.status == db.STATUS_PENDING
    assert order.amount == Decimal("10.23")
    assert "123456789" not in order.out_trade_no

    got = db.get_order(order.out_trade_no)
    assert got.tg == 123456789 and got.kind == "register" and got.days == 31
    assert got.amount == Decimal("10.23") and got.unit_price == Decimal("0.33")
    assert got.created_at is not None and got.paid_at is None
    assert db.get_order("nope") is None


@pytest.mark.parametrize("kind,days,price", [
    ("gift", 30, Decimal("1")), ("renew", 0, Decimal("1")), ("renew", 30, Decimal("0")),
    ("renew", 30, 1.0), ("renew", 3650, Decimal("99999.99")),
])
def test_create_order_rejects_bad_args(db, kind, days, price):
    with pytest.raises((ValueError, TypeError)):
        db.create_order(1, kind, days, price)


def test_state_machine_happy_path(db):
    o = db.create_order(1, db.KIND_RENEW, 30, Decimal("1.00"))
    assert db.mark_order_paid(o.out_trade_no, trade_no="T1", pay_type="alipay", notify_raw="{}")
    got = db.get_order(o.out_trade_no)
    assert (got.status, got.trade_no, got.pay_type) == ("paid", "T1", "alipay")
    assert got.paid_at is not None

    assert db.mark_order_fulfilled(o.out_trade_no)
    got = db.get_order(o.out_trade_no)
    assert got.status == "fulfilled" and got.fulfilled_at is not None


def test_illegal_transitions_rejected(db):
    o = db.create_order(1, db.KIND_RENEW, 30, Decimal("1.00"))
    no = o.out_trade_no
    assert db.mark_order_fulfilled(no) is False          # pending -> fulfilled
    assert db.get_order(no).status == "pending"

    assert db.mark_order_paid(no, trade_no="T1")
    assert db.mark_order_paid(no, trade_no="T2") is False  # 重复回调 paid -> paid
    assert db.mark_order_expired(no) is False            # paid -> expired
    got = db.get_order(no)
    assert got.status == "paid" and got.trade_no == "T1" and got.expired_at is None

    assert db.mark_order_fulfilled(no)
    assert db.mark_order_fulfilled(no) is False          # fulfilled -> fulfilled
    assert db.mark_order_paid(no) is False               # fulfilled -> paid

    o2 = db.create_order(1, db.KIND_RENEW, 30, Decimal("1.00"))
    assert db.mark_order_expired(o2.out_trade_no)
    assert db.mark_order_paid(o2.out_trade_no, trade_no="T3") is False  # expired -> paid（迟到支付在 P3 处理）
    assert db.mark_order_fulfilled(o2.out_trade_no) is False
    got = db.get_order(o2.out_trade_no)
    assert got.status == "expired" and got.trade_no is None and got.expired_at is not None

    assert db.mark_order_paid("not-exist") is False


def test_unfinished_and_timeout_queries(db):
    from bot.sql_helper import Session

    now = datetime.now()
    a = db.create_order(7, db.KIND_REGISTER, 30, Decimal("1"))
    b = db.create_order(7, db.KIND_RENEW, 30, Decimal("1"))
    c = db.create_order(7, db.KIND_RENEW, 30, Decimal("1"))
    d = db.create_order(8, db.KIND_RENEW, 30, Decimal("1"))
    db.mark_order_paid(b.out_trade_no)
    db.mark_order_expired(c.out_trade_no)

    # 把 a、d 的创建时间改到 20 分钟前
    with Session() as s:
        for no in (a.out_trade_no, d.out_trade_no):
            s.get(db.PayOrder, no).created_at = now - timedelta(minutes=20)
        s.commit()

    unfinished = {o.out_trade_no for o in db.get_unfinished_orders(7)}
    assert unfinished == {a.out_trade_no, b.out_trade_no}
    assert db.get_unfinished_orders(999) == []

    timeout = [o.out_trade_no for o in db.get_timeout_pending_orders(15, now=now)]
    assert sorted(timeout) == sorted([a.out_trade_no, d.out_trade_no])  # b 已 paid、c 已 expired 不在内
    assert db.get_timeout_pending_orders(30, now=now) == []


def test_session_variants_do_not_commit(db):
    from bot.sql_helper import Session

    with Session() as s:
        o = db.create_order_in_session(s, 5, db.KIND_RENEW, 30, Decimal("1"))
        no = o.out_trade_no
        locked = db.get_order_for_update(s, no)  # SQLite 忽略 FOR UPDATE，这里只验证查询可用
        assert locked is o
        assert db.mark_order_paid(no, trade_no="X", session=s)
        assert o.status == "paid"  # 同一 session 内的对象被同步
        s.rollback()
    assert db.get_order(no) is None  # 调用方回滚后不落库

    with Session() as s:
        o = db.create_order_in_session(s, 5, db.KIND_RENEW, 30, Decimal("1"))
        assert db.mark_order_paid(o.out_trade_no, session=s)
        assert db.mark_order_paid(o.out_trade_no, session=s) is False
        s.commit()
    assert db.get_order(o.out_trade_no).status == "paid"
