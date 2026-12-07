"""user_settings.festive_effects: the member's "Festive effects" switch, saved to their account.

1 = on, 0 = off, NULL = never chosen (the website falls back to the device's own switch).
Adding a nullable column touches no existing row. Skipped when the column is already there,
so running it twice changes nothing.
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return insp.has_table(table) and column in {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    if not _has_column("user_settings", "festive_effects"):
        op.add_column("user_settings", sa.Column("festive_effects", sa.Integer(), nullable=True))


def downgrade() -> None:
    if _has_column("user_settings", "festive_effects"):
        op.drop_column("user_settings", "festive_effects")
