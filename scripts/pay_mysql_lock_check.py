"""
P3 MySQL 行锁验证（手动脚本，不属于 pytest）：对同一订单并发调用 handle_paid，确认只有一方触发 pending -> paid 和开通钩子，
另一方等锁（SELECT ... FOR UPDATE）后幂等返回 duplicate。

用法（一次性容器内）：
    DATABASE_URL=mysql+pymysql://user:pwd@host:3306/db?charset=utf8mb4 python scripts/pay_mysql_lock_check.py
依赖：sqlalchemy pymysql alembic pydantic aiohttp qrcode cacheout（不需要 Pyrogram / config.json）。
像 tests/conftest.py 一样用桩替换 bot 和 bot.sql_helper，避免读取 config.json、创建 Telegram 客户端。
"""
import asyncio
import logging
import os
import sys
import threading
import time
import types
from decimal import Decimal
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import declarative_base, sessionmaker

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
URL = os.environ["DATABASE_URL"]
HOLD_SECONDS = 2.0

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(threadName)s %(levelname)s %(message)s")

bot = types.ModuleType("bot")
bot.__path__ = [str(ROOT / "bot")]
bot.LOGGER = logging.getLogger("lockcheck")
sys.modules["bot"] = bot
sql_helper = types.ModuleType("bot.sql_helper")
sql_helper.__path__ = [str(ROOT / "bot" / "sql_helper")]
sql_helper.engine = create_engine(URL, pool_size=8, connect_args={"init_command": "SET NAMES utf8mb4"})
sql_helper.Base = declarative_base()
sql_helper.Session = sessionmaker(bind=sql_helper.engine, autoflush=False, expire_on_commit=False)
sys.modules["bot.sql_helper"] = sql_helper
bot.sql_helper = sql_helper

from alembic import command  # noqa: E402
from alembic.config import Config as AlembicConfig  # noqa: E402

from bot.payments import service  # noqa: E402
from bot.schemas.schemas import Pay  # noqa: E402
from bot.sql_helper import sql_order  # noqa: E402

bot.pay = Pay(status=True, pid="1001", key="LOCKCHECKKEY", notify_domain="example.com")


def migrate():
    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "bot" / "sql_helper" / "alembic"))
    cfg.set_main_option("sqlalchemy.url", URL.replace("%", "%%"))
    command.upgrade(cfg, "head")
    logging.getLogger("lockcheck").disabled = False  # fileConfig 会禁用已有日志器
    with sql_helper.engine.connect() as conn:
        rev = conn.execute(text("select version_num from alembic_version")).scalar()
        iso = conn.execute(text("select @@transaction_isolation")).scalar()
        ver = conn.execute(text("select version()")).scalar()
    print(f"[migrate] alembic_version={rev} mysql={ver} isolation={iso}")


# 让第一个拿到锁的事务在迁移状态后、提交前多持锁 HOLD_SECONDS 秒，放大并发窗口。
acquired = []
_orig_get = sql_order.get_order_for_update
_orig_paid = sql_order.mark_order_paid
_orig_expired_paid = sql_order.mark_expired_order_paid


def traced_get(session, no):
    t0 = time.monotonic()
    order = _orig_get(session, no)
    acquired.append((threading.current_thread().name, round(time.monotonic() - t0, 2), order.status))
    return order


def slow(fn):
    def wrapper(*a, **k):
        ok = fn(*a, **k)
        time.sleep(HOLD_SECONDS)
        return ok
    return wrapper


sql_order.get_order_for_update = traced_get
sql_order.mark_order_paid = slow(_orig_paid)
sql_order.mark_expired_order_paid = slow(_orig_expired_paid)

hook_calls = []


async def hook(order):
    hook_calls.append(order.out_trade_no)


service.register_fulfiller("renew", hook)


def call(no, source, out, idx):
    out[idx] = asyncio.run(service.handle_paid(no, f"T-{source}", "30.00", "alipay",
                                               {"out_trade_no": no, "sign": "x", "key": "y"}, source))


def scenario(name, expire_first, sources):
    acquired.clear()
    hook_calls.clear()
    order = sql_order.create_order(10086, "renew", 30, Decimal("1.00"))
    no = order.out_trade_no
    if expire_first:
        assert sql_order.mark_order_expired(no)
    out = [None, None]
    threads = [threading.Thread(target=call, args=(no, s, out, i), name=f"conn{i + 1}-{s}")
               for i, s in enumerate(sources)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = round(time.monotonic() - t0, 2)
    final = sql_order.get_order(no)
    print(f"[{name}] out_trade_no={no} results={out} hook_calls={len(hook_calls)} "
          f"final_status={final.status} trade_no={final.trade_no} elapsed={elapsed}s")
    for name_, wait, status in acquired:
        print(f"    lock acquired by {name_}: waited {wait}s, saw status={status}")
    assert sorted(out) == ["duplicate", "paid"], out
    assert len(hook_calls) == 1
    assert final.status == "paid"
    waits = sorted(w for _, w, _ in acquired)
    assert waits[1] >= HOLD_SECONDS * 0.9, f"第二个连接没有等锁: {acquired}"
    assert "sign" not in final.notify_raw and '"key"' not in final.notify_raw


def stress(rounds=20):
    sql_order.mark_order_paid = _orig_paid
    ok = 0
    for _ in range(rounds):
        hook_calls.clear()
        no = sql_order.create_order(10086, "renew", 30, Decimal("1.00")).out_trade_no
        out = [None] * 4
        threads = [threading.Thread(target=call, args=(no, "notify" if i % 2 else "reconcile", out, i))
                   for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(out) == ["duplicate"] * 3 + ["paid"], out
        assert len(hook_calls) == 1
        ok += 1
    print(f"[stress] {ok}/{rounds} rounds of 4 concurrent handle_paid: exactly one paid + one hook each")


if __name__ == "__main__":
    migrate()
    scenario("pending notify+notify", False, ["notify", "notify"])
    scenario("expired notify+reconcile", True, ["notify", "reconcile"])
    stress()
    with sql_helper.engine.connect() as conn:
        print(f"[clock] mysql NOW()={conn.execute(text('select now()')).scalar()} "
              f"python datetime.now()={__import__('datetime').datetime.now():%Y-%m-%d %H:%M:%S} "
              f"TZ={os.environ.get('TZ')!r}")
    print("ALL CHECKS PASSED")
