"""add pay_order table

Revision ID: 20261209_03
Revises: 20260315_02
Create Date: 2026-12-09 12:00:00
"""

from alembic import context, op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "20261209_03"
down_revision = "20260315_02"
branch_labels = None
depends_on = None

TABLE = "pay_order"


def _table_exists() -> bool:
    # offline（--sql）模式没有连接，无法探测，按不存在处理
    if context.is_offline_mode():
        return False
    return sa.inspect(op.get_bind()).has_table(TABLE)


def upgrade() -> None:
    # 未装 alembic 时 _legacy_create_all_tables 可能已用 create_all 建过表
    if _table_exists():
        return
    op.create_table(
        TABLE,
        sa.Column("out_trade_no", sa.String(length=64), nullable=False),
        sa.Column("tg", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("days", sa.Integer(), nullable=False),
        sa.Column("unit_price", sa.Numeric(10, 2), nullable=False),
        sa.Column("amount", sa.Numeric(10, 2), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("trade_no", sa.String(length=64), nullable=True),
        sa.Column("pay_type", sa.String(length=16), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("paid_at", sa.DateTime(), nullable=True),
        sa.Column("fulfilled_at", sa.DateTime(), nullable=True),
        sa.Column("expired_at", sa.DateTime(), nullable=True),
        sa.Column("notify_raw", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("out_trade_no"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_pay_order_tg", TABLE, ["tg"])
    op.create_index("ix_pay_order_status", TABLE, ["status"])


def downgrade() -> None:
    if not context.is_offline_mode() and not sa.inspect(op.get_bind()).has_table(TABLE):
        return
    op.drop_index("ix_pay_order_status", table_name=TABLE)
    op.drop_index("ix_pay_order_tg", table_name=TABLE)
    op.drop_table(TABLE)
