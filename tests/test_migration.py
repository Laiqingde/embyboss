"""
Alembic 迁移测试。
20260315_01 是手写的 MySQL 专用 SQL（ENGINE=InnoDB、ALTER TABLE ... CONVERT TO CHARACTER SET），在 SQLite 上无法执行，
因此不能从空库 `upgrade head`。这里改为：SQLite 上先 stamp 到 20260315_02，再对本次迁移做真实 upgrade/downgrade；
另外用 MySQL 方言做 offline SQL 生成检查。
"""
import io

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from conftest import ROOT

PREV = "20260315_02"
PAY_ORDER = "20261209_03"
HEAD = "20261210_04"
P5_COLUMNS = {"pay_kind", "pay_value", "last_query_at", "fulfill_attempts", "last_fulfill_at"}


def make_cfg(url, buf=None):
    cfg = AlembicConfig(str(ROOT / "alembic.ini"), output_buffer=buf)
    cfg.set_main_option("script_location", str(ROOT / "bot" / "sql_helper" / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def current_rev(engine):
    with engine.connect() as conn:
        return conn.execute(sa.text("select version_num from alembic_version")).scalar()


def test_head_is_p5():
    from alembic.script import ScriptDirectory
    script = ScriptDirectory.from_config(make_cfg("sqlite://"))
    assert script.get_heads() == [HEAD]
    assert script.get_revision(HEAD).down_revision == PAY_ORDER
    assert script.get_revision(PAY_ORDER).down_revision == PREV


def test_upgrade_downgrade_sqlite(tmp_path):
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    cfg = make_cfg(url)
    engine = sa.create_engine(url)

    command.stamp(cfg, PREV)
    command.upgrade(cfg, PAY_ORDER)
    insp = sa.inspect(engine)
    assert insp.has_table("pay_order")
    cols = {c["name"] for c in insp.get_columns("pay_order")}
    assert cols == {"out_trade_no", "tg", "kind", "days", "unit_price", "amount", "status", "trade_no",
                    "pay_type", "created_at", "paid_at", "fulfilled_at", "expired_at", "notify_raw"}
    assert insp.get_pk_constraint("pay_order")["constrained_columns"] == ["out_trade_no"]
    assert {i["name"] for i in insp.get_indexes("pay_order")} == {"ix_pay_order_tg", "ix_pay_order_status"}
    assert current_rev(engine) == PAY_ORDER

    command.downgrade(cfg, "-1")
    assert not sa.inspect(engine).has_table("pay_order")
    assert current_rev(engine) == PREV

    command.upgrade(cfg, PAY_ORDER)  # 再升一次，确认 downgrade 清理干净
    assert sa.inspect(engine).has_table("pay_order")
    engine.dispose()


def test_upgrade_skips_existing_table(tmp_path):
    """未装 alembic 时 create_all 兜底建过表，之后再跑迁移不能报错。"""
    from bot.sql_helper import Base
    from bot.sql_helper.sql_order import PayOrder

    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    engine = sa.create_engine(url)
    PayOrder.__table__.create(engine)  # 按当前模型建表，已含 P5 新列
    cfg = make_cfg(url)
    command.stamp(cfg, PREV)
    command.upgrade(cfg, "head")
    assert current_rev(engine) == HEAD
    engine.dispose()


def test_offline_mysql_sql():
    buf = io.StringIO()
    cfg = make_cfg("mysql+pymysql://u:p@localhost/db", buf)
    command.upgrade(cfg, f"{PREV}:{PAY_ORDER}", sql=True)
    up = buf.getvalue()
    assert "CREATE TABLE pay_order" in up
    assert "unit_price NUMERIC(10, 2) NOT NULL" in up
    assert "ENGINE=InnoDB" in up and "utf8mb4" in up
    assert "CREATE INDEX ix_pay_order_tg ON pay_order (tg)" in up
    assert "CREATE INDEX ix_pay_order_status ON pay_order (status)" in up
    assert f"UPDATE alembic_version SET version_num='{PAY_ORDER}'" in up

    buf2 = io.StringIO()
    command.downgrade(make_cfg("mysql+pymysql://u:p@localhost/db", buf2), f"{PAY_ORDER}:{PREV}", sql=True)
    down = buf2.getvalue()
    assert "DROP TABLE pay_order" in down
    assert f"UPDATE alembic_version SET version_num='{PREV}'" in down


# ---------- 20261210_04（P5）----------

def test_p5_upgrade_downgrade_sqlite(tmp_path):
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    cfg = make_cfg(url)
    engine = sa.create_engine(url)
    command.stamp(cfg, PREV)
    command.upgrade(cfg, PAY_ORDER)
    with engine.begin() as conn:  # 升级前已有的订单要保留，fulfill_attempts 取默认 0
        conn.execute(sa.text("insert into pay_order (out_trade_no, tg, kind, days, unit_price, amount, status, "
                             "created_at) values ('A1', 1, 'renew', 30, 1, 30, 'paid', '2026-12-10 00:00:00')"))

    command.upgrade(cfg, "head")
    cols = {c["name"] for c in sa.inspect(engine).get_columns("pay_order")}
    assert P5_COLUMNS <= cols
    assert current_rev(engine) == HEAD
    with engine.connect() as conn:
        row = conn.execute(sa.text("select status, fulfill_attempts, last_query_at from pay_order")).one()
    assert tuple(row) == ("paid", 0, None)

    command.downgrade(cfg, "-1")
    cols = {c["name"] for c in sa.inspect(engine).get_columns("pay_order")}
    assert not (P5_COLUMNS & cols)
    assert current_rev(engine) == PAY_ORDER
    with engine.connect() as conn:  # 降级不丢订单
        assert conn.execute(sa.text("select count(*) from pay_order")).scalar() == 1

    command.upgrade(cfg, "head")  # 再升一次，确认降级清理干净
    assert P5_COLUMNS <= {c["name"] for c in sa.inspect(engine).get_columns("pay_order")}
    engine.dispose()


def test_p5_offline_mysql_sql():
    buf = io.StringIO()
    command.upgrade(make_cfg("mysql+pymysql://u:p@localhost/db", buf), f"{PAY_ORDER}:{HEAD}", sql=True)
    up = buf.getvalue()
    assert "ALTER TABLE pay_order ADD COLUMN pay_kind VARCHAR(16)" in up
    assert "ALTER TABLE pay_order ADD COLUMN fulfill_attempts INTEGER NOT NULL DEFAULT '0'" in up
    assert "ALTER TABLE pay_order ADD COLUMN last_query_at DATETIME" in up
    assert f"UPDATE alembic_version SET version_num='{HEAD}'" in up

    buf2 = io.StringIO()
    command.downgrade(make_cfg("mysql+pymysql://u:p@localhost/db", buf2), f"{HEAD}:{PAY_ORDER}", sql=True)
    down = buf2.getvalue()
    for col in P5_COLUMNS:
        assert f"ALTER TABLE pay_order DROP COLUMN {col}" in down
    assert f"UPDATE alembic_version SET version_num='{PAY_ORDER}'" in down
