"""Add dynamic (filter-defined, auto-refreshing) lists.

Revision ID: dynlist1
Revises: listautowatch
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "dynlist1"
down_revision = "listautowatch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dynamic_list_configs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("list_id", sa.Integer(), sa.ForeignKey("lists.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("filters", postgresql.JSONB(), nullable=False),
        sa.Column("refresh_interval_hours", sa.Integer(), nullable=False, server_default="24"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("last_refreshed_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_dynamic_list_configs_list_id", "dynamic_list_configs", ["list_id"])


def downgrade() -> None:
    op.drop_index("ix_dynamic_list_configs_list_id", table_name="dynamic_list_configs")
    op.drop_table("dynamic_list_configs")
