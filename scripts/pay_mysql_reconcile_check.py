"""
P4 MySQL 对账并发验证（手动脚本，不属于 pytest）：对账任务与支付回调同时处理同一订单，确认在真实 MySQL 行锁下
每个订单只迁移一次 paid、到账通知和开通钩子各只调用一次；对账想过期的订单若被回调抢先付款，最终为 paid。

用法（一次性容器内）：
    DATABASE_URL=mysql+pymysql://user:pwd@host:3306/db?charset=utf8mb4 python scripts/pay_mysql_reconcile_check.py
依赖与桩同 scripts/pay_mysql_lock_check.py（不需要 Pyrogram / config.json）。网关用假实现，不连真实易支付。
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

from sqlalchemy import create_engine, text, update
from sqlalchemy.orm import declarative_base, sessionmaker

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
URL = os.environ["DATABASE_URL"]
ROUNDS = 20

logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(threadName)s %(levelname)s %(message)s")

bot = types.ModuleType("bot")
bot.__path__ = [str(ROOT / "bot")]
bot.LOGGER = logging.getLogger("reconcilecheck")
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

from bot.payments import reconcile, service  # noqa: E402
from bot.payments.base import QueryResult  # noqa: E402
from bot.schemas.schemas import Pay  # noqa: E402
from bot.sql_helper import sql_order  # noqa: E402
from bot.sql_helper.sql_order import PayOrder  # noqa: E402

bot.pay = Pay(status=True, pid="1001", key="RECONCILECHECKKEY", notify_domain="example.com", order_expire_minutes=15)

notices, hooks = Counter(), Counter()
_lock = threading.Lock()


async def fake_notify(order):
    with _lock:
        notices[order.out_trade_no] += 1


async def fake_hook(order):
    with _lock:
        hooks[order.out_trade_no] += 1


service.set_paid_notifier(fake_notify)
service.register_fulfiller("renew", fake_hook)


class Gateway:
    def __init__(self, paid=True, before=None, barrier=None):
        self.paid, self.before, self.barrier = paid, before, barrier

    async def query_order(self, no):
        if self.before:
            self.before.wait(5)  # 等回调线程先付款，模拟「查单拿到旧状态」
        if self.barrier:
            self.barrier.wait(5)  # 与回调线程同时进入 handle_paid，制造行锁竞争
        return QueryResult(out_trade_no=no, trade_no="T-reconcile", pay_type="alipay", money=Decimal("30.00"),
                           status=1 if self.paid else 0, paid=self.paid,
                           raw={"pid": "1001", "out_trade_no": no, "status": 1 if self.paid else 0})


def migrate():
    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "bot" / "sql_helper" / "alembic"))
    cfg.set_main_option("sqlalchemy.url", URL.replace("%", "%%"))
    command.upgrade(cfg, "head")
    logging.getLogger("reconcilecheck").disabled = False
    with sql_helper.engine.connect() as conn:
        print(f"[migrate] alembic_version={conn.execute(text('select version_num from alembic_version')).scalar()} "
              f"mysql={conn.execute(text('select version()')).scalar()}")


def new_order(age_minutes=0):
    no = sql_order.create_order(10086, "renew", 30, Decimal("1.00")).out_trade_no
    if age_minutes:
        with sql_helper.Session() as s:
            s.execute(update(PayOrder).where(PayOrder.out_trade_no == no)
                      .values(created_at=datetime.now() - timedelta(minutes=age_minutes)))
            s.commit()
    return no


def run_pair(no, gateway, notify_first_event=None, barrier=None):
    out = {}

    def do_reconcile():
        out["reconcile"] = asyncio.run(reconcile.reconcile_once(gateway=gateway))

    async def notify():
        if barrier:
            barrier.wait(5)  # 在事件循环内等待，避免 asyncio.run 的启动开销让回调总是后到
        return await service.handle_paid(no, "T-notify", "30.00", "alipay", {"out_trade_no": no},
                                         service.SOURCE_NOTIFY)

    def do_notify():
        out["notify"] = asyncio.run(notify())
        if notify_first_event:
            notify_first_event.set()

    threads = [threading.Thread(target=do_reconcile, name="reconcile"),
               threading.Thread(target=do_notify, name="notify")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def race_paid():
    for i in range(ROUNDS):
        no = new_order()
        barrier = threading.Barrier(2)
        out = run_pair(no, Gateway(paid=True, barrier=barrier), barrier=barrier)
        st = out["reconcile"]
        final = sql_order.get_order(no)
        assert final.status == "paid", final
        assert notices[no] == 1 and hooks[no] == 1, (notices[no], hooks[no])
        assert (st.paid, out["notify"]) in ((1, "duplicate"), (0, "paid")), (st, out["notify"])
    winners = Counter("reconcile" if sql_order.get_order(n).trade_no == "T-reconcile" else "notify" for n in notices)
    print(f"[race paid] {ROUNDS} rounds reconcile+notify concurrently: each order paid once, "
          f"notice once, hook once; winners={dict(winners)}")


def race_expire():
    for i in range(ROUNDS):
        no = new_order(age_minutes=30)
        ev = threading.Event()
        # 查单返回未付（旧状态），且等回调先付款后才返回 → 对账随后尝试过期，条件 UPDATE 不应命中
        out = run_pair(no, Gateway(paid=False, before=ev), notify_first_event=ev)
        final = sql_order.get_order(no)
        assert out["notify"] == "paid" and final.status == "paid", (out, final)
        assert out["reconcile"].expired == 0 and notices[no] == 1 and hooks[no] == 1
    print(f"[race expire] {ROUNDS} rounds: timed-out pending paid by callback during query stays paid, not expired")


def expire_window():
    old = new_order(age_minutes=30)
    out = asyncio.run(reconcile.reconcile_once(gateway=Gateway(paid=False)))
    assert sql_order.get_order(old).status == "expired" and out.expired == 1, out
    out = asyncio.run(reconcile.reconcile_once(gateway=Gateway(paid=True)))
    assert sql_order.get_order(old).status == "paid" and out.paid == 1 and notices[old] == 1, out
    print("[expire window] pending timed out -> expired; expired within window, later paid -> paid, notice once")


if __name__ == "__main__":
    migrate()
    race_paid()
    race_expire()
    expire_window()
    print("ALL CHECKS PASSED")
