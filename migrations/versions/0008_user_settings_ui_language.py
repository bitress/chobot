"""Store the member's website interface language in user_settings."""
import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return insp.has_table(table) and column in {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    if not _has_column("user_settings", "ui_language"):
        op.add_column("user_settings", sa.Column("ui_language", sa.String(length=16), nullable=True))


def downgrade() -> None:
    if _has_column("user_settings", "ui_language"):
        op.drop_column("user_settings", "ui_language")
