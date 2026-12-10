"""
P5 MySQL 验证（手动脚本，不属于 pytest）：
1. 迁移：空库 upgrade head → 20261210_04 新列存在；downgrade 到 20261209_03 → 新列删除、已有订单保留；再 upgrade。
2. 开通钩子并发：同一 paid 订单由多个线程同时 fulfill_renew（真实 MySQL 行锁），只有一个执行者续期、天数只加一次、
   结果通知只发一次；补偿重试（reconcile_once）与直接开通并发时同样只加一次。
3. Emby 失败：订单保持 paid、emby 表不变；恢复后补偿重试变为 fulfilled。

用法（一次性容器内）：
    DATABASE_URL=mysql+pymysql://user:pwd@host:3306/db?charset=utf8mb4 python scripts/pay_mysql_renew_check.py
不需要 Pyrogram / config.json；Emby 和网关都用假实现。
"""
import asyncio
import logging
import os
import sys
import threading
import types
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import create_engine, inspect, text, update
from sqlalchemy.orm import declarative_base, sessionmaker

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
URL = os.environ["DATABASE_URL"]
ROUNDS = 20
THREADS = 4
P5_COLUMNS = {"pay_kind", "pay_value", "last_query_at", "fulfill_attempts", "last_fulfill_at"}

logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(threadName)s %(levelname)s %(message)s")

bot = types.ModuleType("bot")
bot.__path__ = [str(ROOT / "bot")]
bot.LOGGER = logging.getLogger("renewcheck")
sys.modules["bot"] = bot
sql_helper = types.ModuleType("bot.sql_helper")
sql_helper.__path__ = [str(ROOT / "bot" / "sql_helper")]
sql_helper.engine = create_engine(URL, pool_size=10, connect_args={"init_command": "SET NAMES utf8mb4"})
sql_helper.Base = declarative_base()
sql_helper.Session = sessionmaker(bind=sql_helper.engine, autoflush=False, expire_on_commit=False)
sys.modules["bot.sql_helper"] = sql_helper
bot.sql_helper = sql_helper

_lock = threading.Lock()
emby_calls = Counter()
emby_state = {"fail": False}


class FakeEmby:
    async def emby_change_policy(self, emby_id, admin=False, disable=False):
        with _lock:
            emby_calls[emby_id] += 1
        return not emby_state["fail"]


emby_mod = types.ModuleType("bot.func_helper.emby")
emby_mod.emby = FakeEmby()
sys.modules["bot.func_helper.emby"] = emby_mod

from alembic import command  # noqa: E402
from alembic.config import Config as AlembicConfig  # noqa: E402

from bot.payments import entitlements, reconcile, service  # noqa: E402
from bot.payments.base import QueryResult  # noqa: E402
from bot.schemas.schemas import Pay  # noqa: E402
from bot.sql_helper import sql_order  # noqa: E402
from bot.sql_helper.sql_emby import Emby  # noqa: E402
from bot.sql_helper.sql_order import PayOrder  # noqa: E402

bot.pay = Pay(status=True, pid="1001", key="RENEWCHECKKEY", notify_domain="example.com", order_expire_minutes=15)

messages = Counter()


async def fake_message(tg, text_):
    with _lock:
        messages[tg] += 1


async def fake_notice(order):
    return None


service.set_user_messenger(fake_message)
service.set_paid_notifier(fake_notice)
entitlements.install_fulfillers()


class Gateway:
    async def query_order(self, no):
        return QueryResult(out_trade_no=no, trade_no="T", pay_type="alipay", money=Decimal("0"), status=0,
                           paid=False, raw={"pid": "1001", "out_trade_no": no, "status": 0})


def alembic_cfg():
    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "bot" / "sql_helper" / "alembic"))
    cfg.set_main_option("sqlalchemy.url", URL.replace("%", "%%"))
    return cfg


def version():
    with sql_helper.engine.connect() as conn:
        return conn.execute(text("select version_num from alembic_version")).scalar()


def columns():
    return {c["name"] for c in inspect(create_engine(URL)).get_columns("pay_order")}


def migrate():
    cfg = alembic_cfg()
    command.upgrade(cfg, "head")
    logging.getLogger("renewcheck").disabled = False
    assert version() == "20261210_04" and P5_COLUMNS <= columns()
    with sql_helper.engine.connect() as conn:
        mysql = conn.execute(text("select version()")).scalar()
        ddl = conn.execute(text("show create table pay_order")).one()[1]
    print(f"[migrate] empty -> head ok, alembic_version={version()} mysql={mysql}")
    print("[migrate] " + " | ".join(l.strip() for l in ddl.splitlines() if any(c in l for c in P5_COLUMNS)))

    no = sql_order.create_order(1, "renew", 30, Decimal("1.00")).out_trade_no
    command.downgrade(cfg, "20261209_03")
    assert version() == "20261209_03" and not (P5_COLUMNS & columns())
    with sql_helper.engine.connect() as conn:
        assert conn.execute(text("select count(*) from pay_order where out_trade_no=:n"), {"n": no}).scalar() == 1
    print("[migrate] downgrade -> 20261209_03 ok: P5 columns dropped, existing order kept")
    command.upgrade(cfg, "head")
    assert version() == "20261210_04" and P5_COLUMNS <= columns()
    with sql_helper.engine.connect() as conn:
        assert conn.execute(text("select fulfill_attempts from pay_order where out_trade_no=:n"),
                            {"n": no}).scalar() == 0
    print("[migrate] upgrade again -> 20261210_04 ok, old order fulfill_attempts=0")


def make_user(tg, ex, lv="b"):
    with sql_helper.Session() as s:
        s.merge(Emby(tg=tg, embyid=f"E{tg}", name=f"u{tg}", lv=lv, ex=ex, us=0, iv=0, cr=datetime.now()))
        s.commit()
    with sql_helper.Session() as s:
        return s.get(Emby, tg).ex  # MySQL DATETIME 截到秒，以库里的值为准


def get_user(tg):
    with sql_helper.Session() as s:
        return s.get(Emby, tg)


def paid_order(tg, paid_minutes_ago=0):
    no = sql_order.create_order(tg, "renew", 30, Decimal("1.00")).out_trade_no
    with sql_helper.Session() as s:
        s.execute(update(PayOrder).where(PayOrder.out_trade_no == no)
                  .values(status="paid", paid_at=datetime.now() - timedelta(minutes=paid_minutes_ago)))
        s.commit()
    return sql_order.get_order(no)


def run_threads(targets):
    out = [None] * len(targets)

    def wrap(i, fn):
        out[i] = fn()

    threads = [threading.Thread(target=wrap, args=(i, fn), name=f"t{i}") for i, fn in enumerate(targets)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def race_fulfill():
    for i in range(ROUNDS):
        tg = 20000 + i
        expired = i % 2 == 1  # 一半用户已过期（需解封），一半未过期（精确核对顺延）
        ex_old = make_user(tg, datetime.now() - timedelta(days=3) if expired else datetime.now() + timedelta(days=10),
                           lv="c" if expired else "b")
        order = paid_order(tg)
        barrier = threading.Barrier(THREADS)

        def worker():
            async def go():
                barrier.wait(5)
                return await entitlements.fulfill_renew(order)
            return asyncio.run(go())

        results = run_threads([worker] * THREADS)
        assert Counter(results) == Counter({entitlements.FULFILLED: 1, entitlements.ALREADY: THREADS - 1}), results
        u = get_user(tg)
        assert sql_order.get_order(order.out_trade_no).status == "fulfilled"
        if expired:
            assert u.lv == "b" and abs(u.ex - (datetime.now() + timedelta(days=30))) < timedelta(minutes=1), u.ex
            assert emby_calls[f"E{tg}"] >= 1
        else:
            assert u.ex == ex_old + timedelta(days=30), (u.ex, ex_old)
        assert messages[tg] == 1, messages[tg]
    print(f"[race fulfill] {ROUNDS} rounds x {THREADS} threads fulfill_renew on same paid order: "
          f"1 fulfilled + {THREADS - 1} already each, days added once, result message once")


def race_compensation():
    for i in range(ROUNDS):
        tg = 30000 + i
        ex_old = make_user(tg, datetime.now() + timedelta(days=10))
        order = paid_order(tg, paid_minutes_ago=5)  # 首次开通失败、等补偿的订单
        barrier = threading.Barrier(2)

        def comp():
            async def go():
                barrier.wait(5)
                return await reconcile.reconcile_once(gateway=Gateway())
            return asyncio.run(go())

        def direct():
            async def go():
                barrier.wait(5)
                return await entitlements.fulfill_renew(order)
            return asyncio.run(go())

        stats, direct_result = run_threads([comp, direct])
        assert sql_order.get_order(order.out_trade_no).status == "fulfilled"
        assert get_user(tg).ex == ex_old + timedelta(days=30)
        assert messages[tg] == 1
        assert direct_result in (entitlements.FULFILLED, entitlements.ALREADY), direct_result
    print(f"[race compensation] {ROUNDS} rounds reconcile compensation + direct fulfill concurrently: days added once")


def emby_failure_then_retry():
    tg = 40000
    ex_old = make_user(tg, datetime.now() - timedelta(days=2), lv="c")
    order = paid_order(tg, paid_minutes_ago=5)
    emby_state["fail"] = True
    try:
        asyncio.run(entitlements.fulfill_renew(order))
        raise AssertionError("应当抛出 FulfillError")
    except entitlements.FulfillError:
        pass
    u = get_user(tg)
    assert sql_order.get_order(order.out_trade_no).status == "paid" and u.lv == "c" and u.ex == ex_old
    emby_state["fail"] = False
    stats = asyncio.run(reconcile.reconcile_once(gateway=Gateway()))
    got = sql_order.get_order(order.out_trade_no)
    assert got.status == "fulfilled" and got.fulfill_attempts == 1 and stats.fulfill_ok >= 1, (got, stats)
    assert get_user(tg).lv == "b"
    print("[emby failure] Emby fails -> order stays paid, emby row unchanged; compensation retry -> fulfilled")


if __name__ == "__main__":
    migrate()
    race_fulfill()
    race_compensation()
    emby_failure_then_retry()
    print("ALL CHECKS PASSED")
