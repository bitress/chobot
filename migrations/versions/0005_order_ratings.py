"""order_ratings: the thumbs up / down members give an order from the website's "How was your order?" chip.

One row per order (rating 1 or -1), changed in place if they tap the other thumb. A new table:
nothing existing changes. Skipped when the table is already there, so running it twice changes nothing.
"""
import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade() -> None:
    if not _has_table("order_ratings"):
        op.create_table(
            "order_ratings",
            sa.Column("order_id", sa.String(length=255), nullable=False),
            sa.Column("user_id", sa.String(length=64), nullable=True),
            sa.Column("island_name", sa.String(length=255), nullable=True),
            sa.Column("rating", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("updated_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("order_id"),
        )
        op.create_index("ix_order_ratings_user_id", "order_ratings", ["user_id"])
        op.create_index("ix_order_ratings_created_at", "order_ratings", ["created_at"])


def downgrade() -> None:
    if _has_table("order_ratings"):
        op.drop_table("order_ratings")
