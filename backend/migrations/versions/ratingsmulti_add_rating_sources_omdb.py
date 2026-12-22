"""multi-select rating sources + per-user OMDb key

Revision ID: ratingsmulti
Revises: dynlist1

user_settings.rating_sources is the ordered multi-select successor of
rating_source/rating_show_tmdb (NULL = derive from the legacy pair).
user_settings.omdb_api_key is the user's OMDb key from Settings, used as
an alternative to MDBList for IMDb / Rotten Tomatoes / Metacritic ratings.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "ratingsmulti"
down_revision = "dynlist1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_settings", sa.Column("rating_sources", JSONB(), nullable=True))
    op.add_column("user_settings", sa.Column("omdb_api_key", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("user_settings", "omdb_api_key")
    op.drop_column("user_settings", "rating_sources")
