"""Store selected island highlights on public passports."""
import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return insp.has_table(table) and column in {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    if not _has_column("user_public_passports", "featured_islands"):
        op.add_column("user_public_passports", sa.Column("featured_islands", sa.Text(), nullable=True))


def downgrade() -> None:
    if _has_column("user_public_passports", "featured_islands"):
        op.drop_column("user_public_passports", "featured_islands")
