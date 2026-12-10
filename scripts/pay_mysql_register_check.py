"""
P6 MySQL 验证（手动脚本，不属于 pytest）：付费注册落库 complete_paid_register 在真实 MySQL 行锁下的并发正确性。
1. 同一订单：多个线程同时用不同的 embyid 落库（模拟多个执行者都已在 Emby 建了号），只有一个成功（registered），
   其余返回 already，emby 行只写入成功者的 embyid，订单 fulfilled。
2. 同一 tg 的两笔已付款注册订单同时落库：只有一笔成功，另一笔返回 has_account 并保持 paid（一个 tg 只有一个账户）。
3. 补偿提醒与用户提交并发：reconcile_once（register 订单只发提醒、不建号）与 complete_paid_register 同时执行，
   订单最终 fulfilled，补偿不会改动 emby 行。
落库事务里人为在 UPDATE 订单前 sleep，拉长持锁时间，让其他线程确实在 FOR UPDATE 上等待。

用法（一次性容器内）：
    DATABASE_URL=mysql+pymysql://user:pwd@host:3306/db?charset=utf8mb4 python scripts/pay_mysql_register_check.py
不需要 Pyrogram / config.json；Emby 和网关都用假实现。
"""
import asyncio
import logging
import os
import sys
import threading
import time
import types
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import create_engine, text, update
from sqlalchemy.orm import declarative_base, sessionmaker

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
URL = os.environ["DATABASE_URL"]
ROUNDS = 20
THREADS = 4
HOLD_SECONDS = 0.3

logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(threadName)s %(levelname)s %(message)s")

bot = types.ModuleType("bot")
bot.__path__ = [str(ROOT / "bot")]
bot.LOGGER = logging.getLogger("registercheck")
sys.modules["bot"] = bot
sql_helper = types.ModuleType("bot.sql_helper")
sql_helper.__path__ = [str(ROOT / "bot" / "sql_helper")]
sql_helper.engine = create_engine(URL, pool_size=10, connect_args={"init_command": "SET NAMES utf8mb4"})
sql_helper.Base = declarative_base()
sql_helper.Session = sessionmaker(bind=sql_helper.engine, autoflush=False, expire_on_commit=False)
sys.modules["bot.sql_helper"] = sql_helper
bot.sql_helper = sql_helper

from alembic import command  # noqa: E402
from alembic.config import Config as AlembicConfig  # noqa: E402

from bot.payments import entitlements, reconcile, service  # noqa: E402
from bot.payments.base import QueryResult  # noqa: E402
from bot.schemas.schemas import Pay  # noqa: E402
from bot.sql_helper import sql_order  # noqa: E402
from bot.sql_helper.sql_emby import Emby  # noqa: E402
from bot.sql_helper.sql_order import PayOrder  # noqa: E402

bot.pay = Pay(status=True, pid="1001", key="REGISTERCHECKKEY", notify_domain="example.com", order_expire_minutes=15)

_lock = threading.Lock()
messages = Counter()


async def fake_message(tg, text_):
    with _lock:
        messages[tg] += 1


async def fake_notice(order):
    return None


service.set_user_messenger(fake_message)
service.set_paid_notifier(fake_notice)
entitlements.install_fulfillers()

_real_mark = sql_order.mark_order_fulfilled


def slow_mark(out_trade_no, fulfilled_at=None, session=None):
    time.sleep(HOLD_SECONDS)  # 持有订单行锁和 emby 行锁时多停一会
    return _real_mark(out_trade_no, fulfilled_at=fulfilled_at, session=session)


sql_order.mark_order_fulfilled = slow_mark


class Gateway:
    async def query_order(self, no):
        return QueryResult(out_trade_no=no, trade_no="T", pay_type="alipay", money=Decimal("0"), status=0,
                           paid=False, raw={"pid": "1001", "out_trade_no": no, "status": 0})


def migrate():
    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "bot" / "sql_helper" / "alembic"))
    cfg.set_main_option("sqlalchemy.url", URL.replace("%", "%%"))
    command.upgrade(cfg, "head")
    logging.getLogger("registercheck").disabled = False
    with sql_helper.engine.connect() as conn:
        ver = conn.execute(text("select version_num from alembic_version")).scalar()
        mysql = conn.execute(text("select version()")).scalar()
        iso = conn.execute(text("select @@transaction_isolation")).scalar()
    print(f"[migrate] empty -> head ok, alembic_version={ver} mysql={mysql} isolation={iso}")


def make_user(tg):
    with sql_helper.Session() as s:
        s.merge(Emby(tg=tg, embyid=None, name=None, lv="d", ex=None, us=0, iv=0, cr=None))
        s.commit()


def get_user(tg):
    with sql_helper.Session() as s:
        return s.get(Emby, tg)


def paid_register_order(tg, days=60, paid_minutes_ago=0):
    no = sql_order.create_order(tg, "register", days, Decimal("1.00")).out_trade_no
    with sql_helper.Session() as s:
        s.execute(update(PayOrder).where(PayOrder.out_trade_no == no)
                  .values(status="paid", paid_at=datetime.now() - timedelta(minutes=paid_minutes_ago)))
        s.commit()
    return sql_order.get_order(no)


def run_threads(targets):
    out = [None] * len(targets)

    def wrap(i, fn):
        try:
            out[i] = fn()
        except Exception as e:  # noqa: BLE001
            out[i] = f"EXC {type(e).__name__}: {e}"

    threads = [threading.Thread(target=wrap, args=(i, fn), name=f"t{i}") for i, fn in enumerate(targets)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def complete(no, tg, eid, barrier):
    def fn():
        barrier.wait(5)
        return entitlements.complete_paid_register(no, tg, eid, f"name-{eid}", "pw", "1234",
                                                   datetime.now() + timedelta(days=60))
    return fn


def race_same_order():
    for i in range(ROUNDS):
        tg = 50000 + i
        make_user(tg)
        order = paid_register_order(tg)
        barrier = threading.Barrier(THREADS)
        eids = [f"R{i}-{k}" for k in range(THREADS)]
        started = time.monotonic()
        results = run_threads([complete(order.out_trade_no, tg, eid, barrier) for eid in eids])
        elapsed = time.monotonic() - started
        assert Counter(results) == Counter({entitlements.REG_DONE: 1, entitlements.REG_ALREADY: THREADS - 1}), results
        winner = eids[results.index(entitlements.REG_DONE)]
        u = get_user(tg)
        assert u.embyid == winner and u.name == f"name-{winner}" and u.lv == "b", (u.embyid, winner)
        assert sql_order.get_order(order.out_trade_no).status == "fulfilled"
        assert elapsed >= HOLD_SECONDS, elapsed
    print(f"[race same order] {ROUNDS} rounds x {THREADS} threads complete_paid_register on same paid order: "
          f"1 registered + {THREADS - 1} already each, emby row = winner's embyid")


def race_two_orders_same_tg():
    for i in range(ROUNDS):
        tg = 60000 + i
        make_user(tg)
        a = paid_register_order(tg)
        b = paid_register_order(tg)
        barrier = threading.Barrier(2)
        results = run_threads([complete(a.out_trade_no, tg, f"A{i}", barrier),
                               complete(b.out_trade_no, tg, f"B{i}", barrier)])
        assert Counter(results) == Counter({entitlements.REG_DONE: 1, entitlements.REG_HAS_ACCOUNT: 1}), results
        statuses = sorted([sql_order.get_order(a.out_trade_no).status, sql_order.get_order(b.out_trade_no).status])
        assert statuses == ["fulfilled", "paid"], statuses
        assert get_user(tg).embyid in (f"A{i}", f"B{i}")
    print(f"[race two orders] {ROUNDS} rounds, two paid register orders of one tg completed concurrently: "
          f"1 registered + 1 has_account, the other order stays paid")


def race_reminder_and_submit():
    for i in range(ROUNDS):
        tg = 70000 + i
        make_user(tg)
        order = paid_register_order(tg, paid_minutes_ago=5)
        barrier = threading.Barrier(2)

        def comp():
            barrier.wait(5)
            return asyncio.run(reconcile.reconcile_once(gateway=Gateway()))

        results = run_threads([comp, complete(order.out_trade_no, tg, f"C{i}", barrier)])
        assert results[1] == entitlements.REG_DONE, results
        got = sql_order.get_order(order.out_trade_no)
        assert got.status == "fulfilled" and get_user(tg).embyid == f"C{i}", got.status
        assert messages[tg] <= 1  # 至多一次提醒，不会建号
    print(f"[race reminder] {ROUNDS} rounds compensation reminder + user submit concurrently: fulfilled, no auto-create")


if __name__ == "__main__":
    migrate()
    race_same_order()
    race_two_orders_same_tg()
    race_reminder_and_submit()
    print("ALL CHECKS PASSED")
