"""SQLAlchemy models for ChoBot's application database.

Every table the app uses is declared here. Changing one needs a migration as well: edit the model,
then run `alembic revision --autogenerate -m "..."` and check the file it writes (migrations/README.md).
utils/database.py ensure_schema() applies pending migrations at startup. Code must not create or
alter tables on its own (tests/test_schema_single_source.py).
"""

from __future__ import annotations

from sqlalchemy import BigInteger, DateTime, Float, Integer, String, Text, Index, UniqueConstraint, text
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.schema import DefaultClause
from sqlalchemy.sql.schema import ScalarElementColumnDefault

LongText = Text().with_variant(LONGTEXT, "mysql", "mariadb")
# BIGINT AUTO_INCREMENT on MySQL; on SQLite only INTEGER PRIMARY KEY auto-increments
AutoId = BigInteger().with_variant(Integer, "sqlite")
NOW = text("CURRENT_TIMESTAMP")


class Base(DeclarativeBase):
    pass


class CommandClaim(Base):
    __tablename__ = "command_claims"

    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    claimed_at: Mapped[float] = mapped_column(Float, nullable=False)


class IslandSubscription(Base):
    __tablename__ = "island_subscriptions"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    island_clean: Mapped[str] = mapped_column(String(255), primary_key=True)
    kind: Mapped[str] = mapped_column(String(64), primary_key=True, default="sub")
    has_island_access: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column("key", String(255), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class Island(Base):
    __tablename__ = "islands"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    type: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    items: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    theme: Mapped[str] = mapped_column(String(64), nullable=False, default="teal")
    cat: Mapped[str] = mapped_column(String(64), nullable=False, default="public")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    seasonal: Mapped[str] = mapped_column(Text, nullable=False, default="")
    map_url: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[str | None] = mapped_column(String(64))
    required_roles: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    channel_id: Mapped[str | None] = mapped_column(String(64))
    display_name: Mapped[str | None] = mapped_column(String(255))
    is_visible: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")


class IslandVisit(Base):
    __tablename__ = "island_visits"

    id: Mapped[int] = mapped_column(AutoId, primary_key=True, autoincrement=True)
    # No single-column indexes on ign/destination/user_id/guild_id: the composite indexes
    # below (and ix_island_visits_dest_ts from sysbot_telemetry) lead with these columns.
    ign: Mapped[str] = mapped_column(String(255), nullable=False)
    origin_island: Mapped[str] = mapped_column(String(255), nullable=False)
    destination: Mapped[str] = mapped_column(String(255), nullable=False)
    user_id: Mapped[int | None] = mapped_column(BigInteger)
    guild_id: Mapped[int | None] = mapped_column(BigInteger)
    authorized: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    timestamp: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    island_type: Mapped[str] = mapped_column(String(64), nullable=False, default="sub", index=True)
    has_island_access: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    review_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="pending",
        server_default="pending",
        # Indexed by ix_island_visits_review_status below. index=True here would generate the same
        # name again, and a fresh database fails with "index already exists".
    )
    handled_by: Mapped[str | None] = mapped_column(String(255))
    handled_at: Mapped[int | None] = mapped_column(BigInteger)
    match_score: Mapped[int | None] = mapped_column(Integer)
    correlated_reveal_id: Mapped[int | None] = mapped_column(BigInteger)
    # Written by bots/flight_logger.py: why it authorised or flagged the visit
    logger_verdict: Mapped[str | None] = mapped_column(String(48))
    logger_detail: Mapped[str | None] = mapped_column(Text)
    # The #flight-logs alert for the visit, edited when the web resolves it
    alert_channel_id: Mapped[str | None] = mapped_column(String(32))
    alert_message_id: Mapped[str | None] = mapped_column(String(32))
    investigating_by: Mapped[str | None] = mapped_column(String(64))
    investigating_at: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (
        Index("ix_island_visits_user_guild_ts", "user_id", "guild_id", "timestamp"),
        Index("ix_island_visits_ign_ts", "ign", "timestamp"),
        Index("ix_island_visits_review_status", "review_status"),
        Index("ix_island_visits_dest_ts", "destination", "timestamp"),
    )


class Warning(Base):
    __tablename__ = "warnings"

    id: Mapped[int] = mapped_column(AutoId, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    guild_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    reason: Mapped[str | None] = mapped_column(Text)
    mod_id: Mapped[int | None] = mapped_column(BigInteger)
    timestamp: Mapped[int | None] = mapped_column(BigInteger, index=True)
    visit_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    action_type: Mapped[str] = mapped_column(String(64), nullable=False, default="WARN", index=True)
    # Website account (e.g. cp_usr_…) for members outside the Discord server
    web_user_id: Mapped[str | None] = mapped_column(String(64))
    r1_reminder_sent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    acknowledged_at: Mapped[int | None] = mapped_column(BigInteger)
    mod_name: Mapped[str | None] = mapped_column(String(255))

    __table_args__ = (
        Index("ix_warnings_user_guild_ts", "user_id", "guild_id", "timestamp"),
        Index("ix_warnings_web_user_id", "web_user_id"),
    )


class DodoRevealMessage(Base):
    __tablename__ = "dodo_reveal_messages"

    id: Mapped[int] = mapped_column(AutoId, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    island_clean: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    channel_id: Mapped[str | None] = mapped_column(String(64))
    message_url: Mapped[str] = mapped_column(Text, nullable=False)
    username: Mapped[str | None] = mapped_column(String(255))
    nickname: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # Where the reveal happened: 'website' or 'discord' (NULL for rows logged before tracking)
    source: Mapped[str | None] = mapped_column(String(16))

    __table_args__ = (
        Index("idx_dodo_reveal_island_id", "island_clean", "id"),
    )


class MemberIdentityEvent(Base):
    __tablename__ = "member_identity_events"

    id: Mapped[int] = mapped_column(AutoId, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    guild_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    old_display_name: Mapped[str | None] = mapped_column(String(255))
    new_display_name: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    __table_args__ = (
        Index("ix_member_identity_events_user_guild_ts", "user_id", "guild_id", "created_at"),
    )


class DashboardAuditEvent(Base):
    __tablename__ = "dashboard_audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_user_id: Mapped[str | None] = mapped_column(String(64), index=True)
    actor_name: Mapped[str | None] = mapped_column(String(255))
    action: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    target: Mapped[str | None] = mapped_column(String(255), index=True)
    details: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    ip_address: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    __table_args__ = (
        Index("ix_dashboard_audit_action_ts", "action", "created_at"),
    )


class CommandSearchEvent(Base):
    __tablename__ = "command_search_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    command: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    query: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    normalized_query: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    source: Mapped[str | None] = mapped_column(String(64))
    user_id: Mapped[str | None] = mapped_column(String(64), index=True)
    channel_id: Mapped[str | None] = mapped_column(String(64), index=True)
    found: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    result_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    __table_args__ = (
        Index("ix_command_search_command_ts", "command", "created_at"),
    )


class SearchAlias(Base):
    __tablename__ = "search_aliases"

    alias: Mapped[str] = mapped_column(String(255), primary_key=True)
    target: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(64), nullable=False, default="item", primary_key=True)
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)


class DodoQueueEntry(Base):
    __tablename__ = "dodo_queue"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    island_clean: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    island_name: Mapped[str] = mapped_column(String(255), nullable=False)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    username: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(64), nullable=False, default="waiting", index=True)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    __table_args__ = (
        Index("ix_dodo_queue_island_status_ts", "island_clean", "status", "created_at"),
    )


class AuthToken(Base):
    __tablename__ = "auth_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_json: Mapped[str] = mapped_column(LongText, nullable=False)
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # The account (payload user_id); existing tables get it from utils/auth_tokens.py
    user_id: Mapped[str | None] = mapped_column(String(128), index=True)


class CommunityLoadout(Base):
    __tablename__ = "community_loadouts"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    short_code: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    tags: Mapped[str] = mapped_column(String(255), nullable=False, default="[]")
    category: Mapped[str] = mapped_column(String(64), nullable=False, default="General")
    order_items: Mapped[str] = mapped_column(LongText, nullable=False, default="[]")
    drop_items: Mapped[str] = mapped_column(LongText, nullable=False, default="[]")
    user_id: Mapped[str | None] = mapped_column(String(64), index=True)
    created_by: Mapped[str] = mapped_column(String(255), nullable=False, default="Community")
    upvotes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    views: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_official: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_community_loadouts_upvotes", "upvotes", "created_at"),
        Index("ix_community_loadouts_category", "category"),
    )




class CommunityLoadoutUpvote(Base):
    __tablename__ = "community_loadout_upvotes"

    loadout_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_loadout_upvotes_user", "user_id"),
    )


class UserSavedCharacter(Base):
    __tablename__ = "user_saved_characters"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ign: Mapped[str] = mapped_column(String(255), nullable=False)
    island_name: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str | None] = mapped_column(String(255))
    icon: Mapped[str | None] = mapped_column(String(64))
    is_default: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_user_saved_characters_user_id", "user_id"),
    )


class UserFavoriteIsland(Base):
    __tablename__ = "user_favorite_islands"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    island_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_user_fav_islands_user_id", "user_id"),
    )


class UserPublicPassport(Base):
    __tablename__ = "user_public_passports"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(255), nullable=False)
    is_public: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    show_character_and_island: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    profile_visibility: Mapped[str | None] = mapped_column(Text)
    featured_islands: Mapped[str | None] = mapped_column(Text)
    pronouns: Mapped[str | None] = mapped_column(String(64))
    birth_day: Mapped[str | None] = mapped_column(String(16))
    birth_month: Mapped[str | None] = mapped_column(String(32))
    native_fruit: Mapped[str | None] = mapped_column(String(32))
    favourite_colour: Mapped[str | None] = mapped_column(String(32))
    favourite_song: Mapped[str | None] = mapped_column(String(128))
    country: Mapped[str | None] = mapped_column(String(128))
    language: Mapped[str | None] = mapped_column(String(64))
    personality: Mapped[str | None] = mapped_column(String(64))
    hobbies: Mapped[str | None] = mapped_column(String(255))
    favourite_shows_films: Mapped[str | None] = mapped_column(String(255))
    about_you: Mapped[str | None] = mapped_column(Text)
    favourite_villagers: Mapped[str | None] = mapped_column(Text)
    # The avatar, subscriber tier and character shown on a passport are read from the account and
    # its default saved character (api/flask_api.py _passport_derived), not stored here.
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_user_public_passports_username", "username"),
    )


class OrderBotQueue(Base):
    __tablename__ = "order_bot_queue"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    username: Mapped[str | None] = mapped_column(String(255))
    command: Mapped[str] = mapped_column(Text, nullable=False)
    order_type: Mapped[str] = mapped_column(String(64), nullable=False, default="order")
    status: Mapped[str] = mapped_column(String(64), nullable=False, default="queued", index=True)
    queue_position: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    estimated_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    dodo_code: Mapped[str | None] = mapped_column(String(32))
    island_name: Mapped[str | None] = mapped_column(String(255), default="Sinta")
    message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # Lets a signed-out visitor follow their own order (api/flask_api.py)
    guest_token_hash: Mapped[str | None] = mapped_column(String(64))

    __table_args__ = (
        Index("ix_order_bot_queue_user_status", "user_id", "status", "created_at"),
    )


class OrderRating(Base):
    """A thumbs up (1) or down (-1) from the website's "How was your order?" chip, one per order."""
    __tablename__ = "order_ratings"

    order_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(String(64), index=True)
    island_name: Mapped[str | None] = mapped_column(String(255))
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class OrderNotification(Base):
    __tablename__ = "order_notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    notification_type: Mapped[str] = mapped_column(String(64), nullable=False, default="ready")
    dodo_code: Mapped[str | None] = mapped_column(String(32))
    sent_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index("ix_order_notifications_order_type", "order_id", "notification_type", unique=True),
    )


class UserCustomPreset(Base):
    __tablename__ = "user_custom_presets"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(64))
    tags: Mapped[str | None] = mapped_column(Text)
    order_items: Mapped[str | None] = mapped_column(LongText)
    drop_items: Mapped[str | None] = mapped_column(LongText)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_user_custom_presets_user", "user_id", "updated_at"),
    )


class SharedPocket(Base):
    """A pocket someone shared by link (api/flask_api.py /api/pockets/share)."""
    __tablename__ = "shared_pockets"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="ACNH Pocket")
    order_items: Mapped[str] = mapped_column(LongText, nullable=False, default="[]")
    drop_items: Mapped[str] = mapped_column(LongText, nullable=False, default="[]")
    created_by: Mapped[str | None] = mapped_column(String(255))
    views: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)


class PocketBundle(Base):
    """A curated item bundle (api/flask_api.py /api/bundles); views/orders count distinct viewers per day."""
    __tablename__ = "pocket_bundles"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(64), nullable=False, default="Popular")
    icon: Mapped[str] = mapped_column(String(64), nullable=False, default="fa-box-open")
    is_official: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_by: Mapped[str | None] = mapped_column(String(255))
    order_items: Mapped[str] = mapped_column(LongText, nullable=False, default="[]")
    drop_items: Mapped[str] = mapped_column(LongText, nullable=False, default="[]")
    starts_at: Mapped[int | None] = mapped_column(BigInteger)
    ends_at: Mapped[int | None] = mapped_column(BigInteger)
    repeat_yearly: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    views: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    orders: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_pocket_bundles_cat", "category", "is_official"),
    )


class IncidentWorkflow(Base):
    """Moderator triage state for a Mod Console incident (api/dashboard.py /api/incidents).

    One row per derived signal: (source_kind, source_id) names it, e.g. ("unknown_traveler", visit id).
    """

    __tablename__ = "incident_workflow"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    source_id: Mapped[str] = mapped_column(String(191), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open", index=True)
    severity: Mapped[str] = mapped_column(String(32), nullable=False, default="attention")
    assigned_to: Mapped[str | None] = mapped_column(String(80))
    note: Mapped[str | None] = mapped_column(Text)
    actor_user_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    __table_args__ = (
        UniqueConstraint("source_kind", "source_id", name="uq_incident_workflow_source"),
    )


class FeatureAnnouncement(Base):
    """A "What's New" entry on the website (api/announcements.py). Display fields live in `content` (JSON)."""

    __tablename__ = "feature_announcements"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # draft: staff only; live: listed and can pop the spotlight; archived: listed as history
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft", index=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    added_at: Mapped[str] = mapped_column(String(10), nullable=False)  # YYYY-MM-DD
    content: Mapped[str] = mapped_column(LongText, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_by_name: Mapped[str | None] = mapped_column(String(255))


class WebsiteLoginEvent(Base):
    """One website sign-in (api/flask_api.py _record_website_login). Matches api/dashboard.py's DDL.

    A snapshot of who signed in and how. Roles and staff flags are copied on purpose: they record
    what the person had at that moment. Names and avatars live on user_provider_links.
    created_at is ISO-8601 UTC text. Rows from before `provider` existed carry it in account_name
    as "patreon:<name>" / "twitch:<name>" (no prefix = Discord)."""

    __tablename__ = "website_login_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(16))        # discord, patreon, twitch
    username: Mapped[str | None] = mapped_column(String(255))       # display name at sign-in
    account_name: Mapped[str | None] = mapped_column(String(255))   # the login's handle at sign-in
    roles: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    is_admin: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_mod: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ip_address: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(Text)
    return_to: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)

    __table_args__ = (
        Index("ix_website_login_user_created", "user_id", "created_at"),
    )


class AccountNote(Base):
    """A private moderator note on a website account (Mod Console > Users). Soft-deleted."""

    __tablename__ = "account_notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(String(128), nullable=False)
    author_id: Mapped[str] = mapped_column(String(64), nullable=False)
    author_name: Mapped[str | None] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    deleted_at: Mapped[int | None] = mapped_column(BigInteger)
    deleted_by: Mapped[str | None] = mapped_column(String(255))

    __table_args__ = (
        Index("ix_account_notes_account", "account_id", "created_at"),
    )


class UserItem(Base):
    """A catalog item on one of a user's lists (utils/user_items.py). Replaces user_collection_items
    and user_wishlist_items."""
    __tablename__ = "user_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # keeps the order added
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    list_name: Mapped[str] = mapped_column(String(16), nullable=False)  # "collection" or "wishlist"
    item_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)  # ISO-8601

    __table_args__ = (
        Index("ix_user_items_uid_list_item", "user_id", "list_name", "item_id", unique=True),
    )


class UserPocketState(Base):
    __tablename__ = "user_pocket_states"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    order_items: Mapped[str] = mapped_column(LongText, nullable=False, default="[]")
    drop_items: Mapped[str] = mapped_column(LongText, nullable=False, default="[]")
    villager: Mapped[str | None] = mapped_column(String(255))
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False)


class UserCaughtCritter(Base):
    __tablename__ = "user_caught_critters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    critter_name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    hemisphere: Mapped[str] = mapped_column(String(16), nullable=False, default="north")
    caught_at: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_user_critters_uid_name_hemi", "user_id", "critter_name", "hemisphere", unique=True),
    )


class UserInAppNotification(Base):
    __tablename__ = "user_in_app_notifications"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    type: Mapped[str] = mapped_column(String(32), nullable=False, default="info")
    is_read: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    timestamp: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    __table_args__ = (
        Index("ix_user_notifications_uid_ts", "user_id", "timestamp"),
    )


class BroadcastNotification(Base):
    """utils/notifications.py: one notice for a whole audience (members, staff, admins, owners).

    Stored once, not per person: each account's NotificationCursor says how far it has read or
    cleared. Personal notices stay in user_in_app_notifications.
    """
    __tablename__ = "broadcast_notifications"

    id: Mapped[int] = mapped_column(AutoId, primary_key=True, autoincrement=True)
    audience: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="info")
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    href: Mapped[str | None] = mapped_column(String(255))
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_by_name: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[int | None] = mapped_column(BigInteger)
    # Automatic notices (an island down) set this so several processes send one copy
    dedupe_key: Mapped[str | None] = mapped_column(String(128), unique=True)

    __table_args__ = (
        Index("ix_broadcast_notifications_aud_id", "audience", "id"),
    )


class NotificationCursor(Base):
    """utils/notifications.py: per account, the last broadcast notice read and the last cleared."""
    __tablename__ = "notification_cursors"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    read_through: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cleared_through: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class UserSettings(Base):
    """One row of settings per user id (utils/user_settings.py). Replaces user_sub_rules_accepted,
    user_order_rules_accepted, user_privacy_settings and user_catalog_prefs."""
    __tablename__ = "user_settings"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # ISO-8601 text, NULL = not accepted (or revoked)
    sub_rules_accepted_at: Mapped[str | None] = mapped_column(String(64))
    order_rules_accepted_at: Mapped[str | None] = mapped_column(String(64))
    # 1 = list this member in Who's online only as an anonymous resident
    hide_presence: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    catalog_language: Mapped[str | None] = mapped_column(String(16))
    ui_language: Mapped[str | None] = mapped_column(String(16))
    passport_frame: Mapped[str | None] = mapped_column(String(32))  # equipped frame id (utils/passport_stamps.py)
    # Seasonal decorations on the website: 1 on, 0 off, NULL = never chosen (the device decides)
    festive_effects: Mapped[int | None] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")


class UserModerationStatus(Base):
    __tablename__ = "user_moderation_status"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    discord_id: Mapped[str | None] = mapped_column(String(64), index=True)
    action_type: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    mod_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[int | None] = mapped_column(BigInteger)
    is_active: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    reverted_at: Mapped[int | None] = mapped_column(BigInteger)
    reverted_by: Mapped[str | None] = mapped_column(String(255))
    mod_name: Mapped[str | None] = mapped_column(String(255))

    __table_args__ = (
        Index("ix_mod_status_user", "user_id", "is_active"),
        Index("ix_mod_status_discord", "discord_id", "is_active"),
    )


class ControlPanelIdempotency(Base):
    __tablename__ = "control_panel_idempotency"

    key: Mapped[str] = mapped_column("key", String(255), primary_key=True)
    response_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class IslandDropbotPanel(Base):
    __tablename__ = "island_dropbot_panels"

    channel_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    island_name: Mapped[str] = mapped_column(String(128), nullable=False)
    message_id: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[str | None] = mapped_column(String(64))



class UserCheckin(Base):
    """One row per day a member stamped their passport (utils/passport_stamps.py).

    `day` is the member's local calendar date (YYYY-MM-DD). is_grace=1 marks a missed day that a
    grace ticket covered: it keeps the streak alive but is not counted as a check-in.
    """
    __tablename__ = "user_checkins"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    day: Mapped[str] = mapped_column(String(10), nullable=False)
    is_grace: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index("ix_user_checkins_uid_day", "user_id", "day", unique=True),
    )


class UserAchievement(Base):
    """A passport stamp (milestone) a member has earned. Ids are defined in utils/passport_stamps.py."""
    __tablename__ = "user_achievements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    achievement_id: Mapped[str] = mapped_column(String(64), nullable=False)
    earned_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index("ix_user_achievements_uid_aid", "user_id", "achievement_id", unique=True),
    )


# --------------------------------------------------------------------------------------------
# Tables that used to be created by CREATE TABLE statements in the code that uses them.
# --------------------------------------------------------------------------------------------

class CodeSharingAlert(Base):
    """utils/code_sharing.py: how many strangers used a revealer's Dodo code, and when staff were told."""
    __tablename__ = "code_sharing_alerts"

    revealer_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    strangers: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    alerted_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class CommunityEventDaily(Base):
    """api/flask_api.py: community activity counts per day and kind."""
    __tablename__ = "community_event_daily"

    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    events: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class CommunityLoadoutView(Base):
    """One viewer of a community loadout per day (dedupes community_loadouts.views)."""
    __tablename__ = "community_loadout_views"

    loadout_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    viewer: Mapped[str] = mapped_column(String(64), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)

    __table_args__ = (Index("ix_loadout_views_day", "day"),)


class PocketBundleView(Base):
    """One viewer of a bundle per day (dedupes pocket_bundles.views)."""
    __tablename__ = "pocket_bundle_views"

    bundle_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    viewer: Mapped[str] = mapped_column(String(64), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)

    __table_args__ = (Index("ix_bundle_views_day", "day"),)


class PocketBundleOrder(Base):
    """One orderer of a bundle per day (dedupes pocket_bundles.orders)."""
    __tablename__ = "pocket_bundle_orders"

    bundle_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    orderer: Mapped[str] = mapped_column(String(64), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)

    __table_args__ = (Index("ix_bundle_orders_day", "day"),)


class SiteVisitDaily(Base):
    __tablename__ = "site_visit_daily"

    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    visits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class ControlPanelAudit(Base):
    """Island bot control actions from Discord and the web (bots/cogs/control_panel_cog.py)."""
    __tablename__ = "control_panel_audit"

    id: Mapped[int] = mapped_column(AutoId, primary_key=True, autoincrement=True)
    island_name: Mapped[str | None] = mapped_column(String(128))
    action: Mapped[str | None] = mapped_column(Text)
    user_id: Mapped[str | None] = mapped_column(String(64))
    user_name: Mapped[str | None] = mapped_column(Text)
    ok: Mapped[int | None] = mapped_column(Integer)
    message: Mapped[str | None] = mapped_column(Text)
    created_at = mapped_column(DateTime, server_default=NOW)


class ControlPanelDiscordSync(Base):
    """Discord side effects (DM, case log, alert edit) of a web moderation action (api/control_panel.py)."""
    __tablename__ = "control_panel_discord_sync"

    id: Mapped[int] = mapped_column(AutoId, primary_key=True, autoincrement=True)
    visit_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    case_id: Mapped[str | None] = mapped_column(String(32))
    dm_status: Mapped[str | None] = mapped_column(String(16))
    case_log_url: Mapped[str | None] = mapped_column(Text)
    case_log_status: Mapped[str | None] = mapped_column(String(16))
    alert_status: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (Index("ix_cp_discord_sync_visit", "visit_id"),)


class DashboardStaffGrant(Base):
    """utils/dashboard_access.py: Mod Console access granted to a Discord member by an admin."""
    __tablename__ = "dashboard_staff_grants"

    discord_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    access: Mapped[str] = mapped_column(String(16), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    granted_by: Mapped[str | None] = mapped_column(String(64))
    granted_by_name: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class DodoRevealPanel(Base):
    __tablename__ = "dodo_reveal_panels"

    channel_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    message_id: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class IslandControlPanel(Base):
    __tablename__ = "island_control_panels"

    channel_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    island_name: Mapped[str] = mapped_column(String(128), nullable=False)
    message_id: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[str | None] = mapped_column(String(64))


class IslandStatusPanel(Base):
    __tablename__ = "island_status_panels"

    channel_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    message_id: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[int | None] = mapped_column(BigInteger)


class OrderBotPanel(Base):
    __tablename__ = "order_bot_panels"

    channel_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    message_id: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[int | None] = mapped_column(BigInteger)


class IslandEchoSetting(Base):
    """Which SysBot events are echoed to an island's Discord channel (bots/cogs/control_panel_cog.py)."""
    __tablename__ = "island_echo_settings"

    island_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    echo_dodo: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    echo_arrivals: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    echo_updates: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[str | None] = mapped_column(String(64))


class IslandDropsLog(Base):
    """Item drop requests sent to island bots (bots/cogs/dropbot, api/flask_api.py)."""
    __tablename__ = "island_drops_log"

    id: Mapped[int] = mapped_column(AutoId, primary_key=True, autoincrement=True)
    island_name: Mapped[str | None] = mapped_column(String(128))
    items: Mapped[str | None] = mapped_column(Text)
    requested_by_user_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str | None] = mapped_column(Text)
    response_message: Mapped[str | None] = mapped_column(Text)
    created_at = mapped_column(DateTime, server_default=NOW)

    __table_args__ = (Index("idx_island_drops_log_island_id", "island_name", "id"),)


class VillagerInjectionsLog(Base):
    """Villager injection requests sent to island bots (bots/cogs/dropbot, api/flask_api.py)."""
    __tablename__ = "villager_injections_log"

    id: Mapped[int] = mapped_column(AutoId, primary_key=True, autoincrement=True)
    island_name: Mapped[str] = mapped_column(String(128), nullable=False)
    villager_name: Mapped[str] = mapped_column(String(128), nullable=False)
    plot_number: Mapped[int | None] = mapped_column(Integer)
    requested_by_user_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str | None] = mapped_column(String(32), default="queued")
    response_message: Mapped[str | None] = mapped_column(Text)
    created_at = mapped_column(DateTime, nullable=False, server_default=NOW)

    __table_args__ = (
        Index("idx_villager_inj_island_id", "island_name", "id"),
        Index("ix_villager_inj_island_ts", "island_name", "created_at"),
    )


class IslandEventLog(Base):
    """Events read from each island's SysBot (utils/sysbot_telemetry.py)."""
    __tablename__ = "island_events_log"

    id: Mapped[int] = mapped_column(AutoId, primary_key=True, autoincrement=True)
    event_id: Mapped[int | None] = mapped_column(BigInteger)
    island_name: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    player: Mapped[str | None] = mapped_column(String(128))
    origin_island: Mapped[str | None] = mapped_column(String(128))
    dodo_code: Mapped[str | None] = mapped_column(String(16))
    network_id: Mapped[str | None] = mapped_column(String(64))
    timestamp = mapped_column(DateTime, nullable=False, server_default=NOW)

    __table_args__ = (
        Index("ix_island_events_name_ts", "island_name", "timestamp"),
        Index("uq_island_event_id", "island_name", "event_id", unique=True),
        Index("ix_island_events_type", "event_type"),
    )


class DropbotCart(Base):
    __tablename__ = "dropbot_carts"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    island_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SanrioWizardState(Base):
    __tablename__ = "sanrio_wizard_state"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    island_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    target_villager: Mapped[str] = mapped_column(Text, nullable=False)
    placeholder_villager: Mapped[str] = mapped_column(Text, nullable=False)
    step1_done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[int | None] = mapped_column(BigInteger)
    plot: Mapped[int | None] = mapped_column(Integer)


class ModerationBanIdentifier(Base):
    """utils/ban_identifiers.py: identifiers (IGN, island, ...) recorded with a ban, to catch alts."""
    __tablename__ = "moderation_ban_identifiers"

    id: Mapped[int] = mapped_column(AutoId, primary_key=True, autoincrement=True)
    status_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    account_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    value: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index("ix_ban_ident_kind_value", "kind", "value"),
        Index("ix_ban_ident_status", "status_id"),
    )


class OrderBotCart(Base):
    __tablename__ = "order_bot_carts"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class OrderBotLoadout(Base):
    __tablename__ = "order_bot_loadouts"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class OrderBotDiscordOrder(Base):
    __tablename__ = "order_bot_discord_orders"

    order_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    summary: Mapped[str | None] = mapped_column(Text)
    dm_sent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cart: Mapped[str | None] = mapped_column(Text)
    next_sent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class OrderBotNotify(Base):
    __tablename__ = "order_bot_notify"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class UnifiedAccount(Base):
    """utils/unified_auth.py: one website account, linking one or more sign-in providers."""
    __tablename__ = "unified_accounts"

    unified_user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    primary_username: Mapped[str] = mapped_column(String(255), nullable=False)
    primary_avatar: Mapped[str | None] = mapped_column(String(512))
    primary_email: Mapped[str | None] = mapped_column(String(255))
    primary_provider: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class UserProviderLink(Base):
    """utils/unified_auth.py: a provider login (Discord, Patreon, Twitch) linked to a unified account."""
    __tablename__ = "user_provider_links"

    provider: Mapped[str] = mapped_column(String(32), primary_key=True)
    provider_user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    unified_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    email: Mapped[str | None] = mapped_column(String(255))
    username: Mapped[str | None] = mapped_column(String(255))
    avatar: Mapped[str | None] = mapped_column(String(512))
    roles_json: Mapped[str | None] = mapped_column(Text)
    raw_profile_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    tier_checked_at: Mapped[int | None] = mapped_column(BigInteger)
    external_ref: Mapped[str | None] = mapped_column(String(128))
    linked_discord_id: Mapped[str | None] = mapped_column(String(64))

    __table_args__ = (
        Index("ix_upl_unified_uid", "unified_user_id"),
        Index("ix_upl_email", "email"),
        Index("ix_upl_linked_discord", "linked_discord_id"),
    )


class ProviderToken(Base):
    """utils/provider_auth.py: a provider's OAuth token, encrypted."""
    __tablename__ = "provider_tokens"

    provider: Mapped[str] = mapped_column(String(32), primary_key=True)
    provider_user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    token_enc: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class UserFeatureSeen(Base):
    __tablename__ = "user_features_seen"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    feature_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    seen_at: Mapped[str | None] = mapped_column(String(64))


class UserFriend(Base):
    """api/flask_api.py: a one-way friend link between two accounts."""
    __tablename__ = "user_friends"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    friend_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class UserTracker(Base):
    """api/flask_api.py: one Pocket Guide tracker's saved state per user."""
    __tablename__ = "user_trackers"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tracker: Mapped[str] = mapped_column(String(32), primary_key=True)
    data: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class UserOnlinePresence(Base):
    """api/flask_api.py: one row per open website tab, kept 90 seconds after its last heartbeat.

    Name, avatar, role and tier columns are a snapshot of that tab's live session, not copies of
    stored account data.
    """
    __tablename__ = "user_online_presence"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(String(64))
    username: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(255))
    avatar_url: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str | None] = mapped_column(String(32), default="resident")
    status: Mapped[str | None] = mapped_column(String(32), default="online")
    current_activity: Mapped[str | None] = mapped_column(String(255))
    # quote=True: CURRENT_PATH is reserved in MariaDB 12, and SQLAlchemy does not know it
    current_path: Mapped[str | None] = mapped_column("current_path", String(255), quote=True)
    current_island: Mapped[str | None] = mapped_column(String(64))
    ign: Mapped[str | None] = mapped_column(String(64))
    island_name: Mapped[str | None] = mapped_column(String(64))
    native_fruit: Mapped[str | None] = mapped_column(String(32))
    is_guest: Mapped[int | None] = mapped_column(Integer, default=0)
    viewing_item: Mapped[str | None] = mapped_column(String(160))
    ordering_items: Mapped[str | None] = mapped_column(Text)
    sub_tier: Mapped[int | None] = mapped_column(Integer, default=0)
    is_booster: Mapped[int | None] = mapped_column(Integer, default=0)
    tier_role_id: Mapped[str | None] = mapped_column(String(32))
    staff_role_id: Mapped[str | None] = mapped_column(String(32))
    last_heartbeat: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index("ix_presence_last_heartbeat", "last_heartbeat"),
        Index("ix_presence_user_id", "user_id"),
    )


class UserWave(Base):
    """api/flask_api.py: a wave between two accounts (guests: sessions), kept for two minutes."""
    __tablename__ = "user_waves"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    from_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    from_session_id: Mapped[str | None] = mapped_column(String(64))
    to_user_id: Mapped[str | None] = mapped_column(String(64))
    to_session_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str | None] = mapped_column(String(32), default="pending")
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index("ix_waves_to_uid", "to_user_id", "status", "created_at"),
        Index("ix_waves_to_sess", "to_session_id", "status", "created_at"),
    )


def _mirror_defaults_in_ddl() -> None:
    """Give every column with a constant Python default the same database DEFAULT.

    Most writes are hand-written INSERTs that leave out columns, so a default that only exists in
    Python never applies and a NOT NULL column without a database default makes the insert fail.
    """
    for table in Base.metadata.tables.values():
        for column in table.columns:
            default = column.default
            if column.server_default is not None or not isinstance(default, ScalarElementColumnDefault):
                continue
            value = default.arg
            column.server_default = DefaultClause(str(int(value)) if isinstance(value, bool) else str(value))


_mirror_defaults_in_ddl()
