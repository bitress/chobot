"""broadcast_notifications and notification_cursors: notices for a whole audience in the bell.

broadcast_notifications holds one row per notice sent to members, staff, admins or owners
(utils/notifications.py). notification_cursors keeps, per account, how far it has read and
cleared them. Both are new tables: nothing existing changes. Skipped when a table is already
there, so running it twice changes nothing.
"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade() -> None:
    if not _has_table("broadcast_notifications"):
        op.create_table(
            "broadcast_notifications",
            sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), autoincrement=True, nullable=False),
            sa.Column("audience", sa.String(length=16), nullable=False),
            sa.Column("kind", sa.String(length=32), server_default="info", nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("body", sa.Text(), server_default="", nullable=False),
            sa.Column("href", sa.String(length=255), nullable=True),
            sa.Column("created_by", sa.String(length=64), nullable=True),
            sa.Column("created_by_name", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("expires_at", sa.BigInteger(), nullable=True),
            sa.Column("dedupe_key", sa.String(length=128), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("dedupe_key"),
        )
        op.create_index("ix_broadcast_notifications_aud_id", "broadcast_notifications", ["audience", "id"])
    if not _has_table("notification_cursors"):
        op.create_table(
            "notification_cursors",
            sa.Column("user_id", sa.String(length=64), nullable=False),
            sa.Column("read_through", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("cleared_through", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("updated_at", sa.BigInteger(), server_default="0", nullable=False),
            sa.PrimaryKeyConstraint("user_id"),
        )


def downgrade() -> None:
    if _has_table("notification_cursors"):
        op.drop_table("notification_cursors")
    if _has_table("broadcast_notifications"):
        op.drop_table("broadcast_notifications")
