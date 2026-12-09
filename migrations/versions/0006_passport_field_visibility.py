"""Persist per-field visibility settings for public passports."""
import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return insp.has_table(table) and column in {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    if not _has_column("user_public_passports", "profile_visibility"):
        op.add_column("user_public_passports", sa.Column("profile_visibility", sa.Text(), nullable=True))


def downgrade() -> None:
    if _has_column("user_public_passports", "profile_visibility"):
        op.drop_column("user_public_passports", "profile_visibility")
