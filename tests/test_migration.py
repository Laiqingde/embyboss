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
HEAD = "20261209_03"


def make_cfg(url, buf=None):
    cfg = AlembicConfig(str(ROOT / "alembic.ini"), output_buffer=buf)
    cfg.set_main_option("script_location", str(ROOT / "bot" / "sql_helper" / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def current_rev(engine):
    with engine.connect() as conn:
        return conn.execute(sa.text("select version_num from alembic_version")).scalar()


def test_head_is_pay_order():
    from alembic.script import ScriptDirectory
    script = ScriptDirectory.from_config(make_cfg("sqlite://"))
    assert script.get_heads() == [HEAD]
    assert script.get_revision(HEAD).down_revision == PREV


def test_upgrade_downgrade_sqlite(tmp_path):
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    cfg = make_cfg(url)
    engine = sa.create_engine(url)

    command.stamp(cfg, PREV)
    command.upgrade(cfg, "head")
    insp = sa.inspect(engine)
    assert insp.has_table("pay_order")
    cols = {c["name"] for c in insp.get_columns("pay_order")}
    assert cols == {"out_trade_no", "tg", "kind", "days", "unit_price", "amount", "status", "trade_no",
                    "pay_type", "created_at", "paid_at", "fulfilled_at", "expired_at", "notify_raw"}
    assert insp.get_pk_constraint("pay_order")["constrained_columns"] == ["out_trade_no"]
    assert {i["name"] for i in insp.get_indexes("pay_order")} == {"ix_pay_order_tg", "ix_pay_order_status"}
    assert current_rev(engine) == HEAD

    command.downgrade(cfg, "-1")
    assert not sa.inspect(engine).has_table("pay_order")
    assert current_rev(engine) == PREV

    command.upgrade(cfg, "head")  # 再升一次，确认 downgrade 清理干净
    assert sa.inspect(engine).has_table("pay_order")
    engine.dispose()


def test_upgrade_skips_existing_table(tmp_path):
    """未装 alembic 时 create_all 兜底建过表，之后再跑迁移不能报错。"""
    from bot.sql_helper import Base
    from bot.sql_helper.sql_order import PayOrder

    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    engine = sa.create_engine(url)
    PayOrder.__table__.create(engine)
    cfg = make_cfg(url)
    command.stamp(cfg, PREV)
    command.upgrade(cfg, "head")
    assert current_rev(engine) == HEAD
    engine.dispose()


def test_offline_mysql_sql():
    buf = io.StringIO()
    cfg = make_cfg("mysql+pymysql://u:p@localhost/db", buf)
    command.upgrade(cfg, f"{PREV}:{HEAD}", sql=True)
    up = buf.getvalue()
    assert "CREATE TABLE pay_order" in up
    assert "unit_price NUMERIC(10, 2) NOT NULL" in up
    assert "ENGINE=InnoDB" in up and "utf8mb4" in up
    assert "CREATE INDEX ix_pay_order_tg ON pay_order (tg)" in up
    assert "CREATE INDEX ix_pay_order_status ON pay_order (status)" in up
    assert f"UPDATE alembic_version SET version_num='{HEAD}'" in up

    buf2 = io.StringIO()
    command.downgrade(make_cfg("mysql+pymysql://u:p@localhost/db", buf2), f"{HEAD}:{PREV}", sql=True)
    down = buf2.getvalue()
    assert "DROP TABLE pay_order" in down
    assert f"UPDATE alembic_version SET version_num='{PREV}'" in down
