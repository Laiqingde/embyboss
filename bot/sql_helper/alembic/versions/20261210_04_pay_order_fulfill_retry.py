"""pay_order: payment link reuse, query backoff, fulfill retry columns

Revision ID: 20261210_04
Revises: 20261209_03
Create Date: 2026-12-10 12:00:00

P5 新增列：
- pay_kind / pay_value：下单返回的支付方式与内容，限流时把同一支付链接复用给用户
- last_query_at：最近一次对账查单时间，expired 订单按过期时长退避查单
- fulfill_attempts / last_fulfill_at：paid 未 fulfilled 订单的补偿重试次数与时间
"""

from alembic import context, op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "20261210_04"
down_revision = "20261209_03"
branch_labels = None
depends_on = None

TABLE = "pay_order"


def _columns():
    return [
        sa.Column("pay_kind", sa.String(length=16), nullable=True),
        sa.Column("pay_value", sa.Text(), nullable=True),
        sa.Column("last_query_at", sa.DateTime(), nullable=True),
        sa.Column("fulfill_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_fulfill_at", sa.DateTime(), nullable=True),
    ]


def _existing_columns():
    # offline（--sql）模式没有连接，无法探测，按都不存在处理
    if context.is_offline_mode():
        return set()
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(TABLE):
        return set()
    return {c["name"] for c in insp.get_columns(TABLE)}


def upgrade() -> None:
    # 未装 alembic 时 _legacy_create_all_tables 可能已按新模型 create_all 建过这些列，只补缺的
    existing = _existing_columns()
    for col in _columns():
        if col.name not in existing:
            op.add_column(TABLE, col)


def downgrade() -> None:
    existing = None if context.is_offline_mode() else _existing_columns()
    # batch 模式：SQLite 不支持 DROP COLUMN 时自动重建表；MySQL 上就是普通 ALTER TABLE
    with op.batch_alter_table(TABLE) as batch:
        for col in reversed(_columns()):
            if existing is None or col.name in existing:
                batch.drop_column(col.name)
