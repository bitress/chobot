"""MariaDB fixes found by rehearsing the migration on a copy of production (2026-12-05).

1. Auto-numbered ids without AUTO_INCREMENT. On production, dashboard_audit_events.id was a
   plain BIGINT NOT NULL, so every insert failed ("Field 'id' doesn't have a default value")
   and the audit log, which undo also reads, stayed empty. Every table whose model has an
   auto-numbered id gets AUTO_INCREMENT added where it is missing, keeping the column's
   current integer type. Raises if one can't be fixed, so the next start tries again.
2. dashboard_audit_events.details was VARCHAR(255); details are JSON and often longer
   (an update's git output alone is up to 2,000 characters). Now TEXT, target VARCHAR(255).
3. Four indexes 0001 could not create because their columns were TEXT (MySQL can't index
   TEXT without a prefix): the columns become the models' VARCHARs, then the indexes are
   added. A column whose data is longer than the new type is left as it is (logged).
4. island_events_log.event_id INT -> BIGINT, as in the model.

MySQL/MariaDB only: SQLite databases are built from the models and already match. Every step
checks the current state first, so running it twice changes nothing.
"""
import logging
import re

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.0002")

# Tables whose model id is auto-numbered (frozen at this revision)
AUTO_ID_TABLES = (
    "account_notes", "command_search_events", "control_panel_audit", "control_panel_discord_sync",
    "dashboard_audit_events", "dodo_queue", "dodo_reveal_messages", "incident_workflow", "island_drops_log",
    "island_events_log", "island_visits", "member_identity_events", "moderation_ban_identifiers",
    "order_notifications", "user_achievements", "user_caught_critters", "user_checkins", "user_items",
    "user_moderation_status", "villager_injections_log", "warnings", "website_login_events",
)

# (table, column, definition, longest value that fits or None for no limit)
COLUMNS = (
    ("dashboard_audit_events", "details", "TEXT NOT NULL DEFAULT '{}'", None),
    ("dashboard_audit_events", "target", "VARCHAR(255) NULL", 255),
    ("island_events_log", "event_id", "BIGINT NULL", None),
    ("island_events_log", "island_name", "VARCHAR(128) NOT NULL", 128),
    ("order_bot_queue", "user_id", "VARCHAR(64) NOT NULL", 64),
    ("order_bot_queue", "status", "VARCHAR(64) NOT NULL DEFAULT 'queued'", 64),
    ("pocket_bundles", "category", "VARCHAR(64) NOT NULL DEFAULT 'Popular'", 64),
    ("user_custom_presets", "user_id", "VARCHAR(64) NOT NULL", 64),
    ("user_custom_presets", "updated_at", "VARCHAR(64) NOT NULL", 64),
)

# The indexes 0001 meant to add, once their columns can be indexed
INDEXES = (
    ("ix_island_events_name_ts", "island_events_log", ("island_name", "timestamp")),
    ("ix_order_bot_queue_user_status", "order_bot_queue", ("user_id", "status", "created_at")),
    ("ix_pocket_bundles_cat", "pocket_bundles", ("category", "is_official")),
    ("ix_user_custom_presets_user", "user_custom_presets", ("user_id", "updated_at")),
)


def _rows(sql: str, **params) -> list:
    return list(op.get_bind().execute(sa.text(sql), params))


def _column(table: str, column: str):
    found = _rows("SELECT column_type AS column_type, data_type AS data_type, extra AS extra, "
                  "is_nullable AS is_nullable "
                  "FROM information_schema.columns WHERE table_schema = DATABASE() "
                  "AND table_name = :t AND column_name = :c", t=table, c=column)
    return found[0] if found else None


def _fix_auto_ids() -> None:
    failed = []
    for table in AUTO_ID_TABLES:
        col = _column(table, "id")
        if col is None or "auto_increment" in (col.extra or "").lower():
            continue
        if col.data_type not in ("int", "bigint", "mediumint", "smallint", "tinyint"):
            log.warning("%s.id is %s, not an integer: left as it is", table, col.column_type)
            continue
        try:
            op.execute(f"ALTER TABLE `{table}` MODIFY `id` {col.column_type} NOT NULL AUTO_INCREMENT")
            log.warning("%s.id was not AUTO_INCREMENT (inserts without an id failed): fixed", table)
        except Exception as exc:
            failed.append(f"{table}: {str(exc).splitlines()[0][:200]}")
    if failed:
        # Without AUTO_INCREMENT these tables reject every new row: don't mark the revision done
        raise RuntimeError("Could not add AUTO_INCREMENT to: " + "; ".join(failed))


def _same_definition(col, definition: str) -> bool:
    """Type and nullability already as wanted (int display widths like bigint(20) ignored)."""
    def norm(t: str) -> str:
        return re.sub(r"^(tinyint|smallint|mediumint|int|bigint)\(\d+\)", r"\1", t.lower().split(" ")[0])
    want = definition.lower()
    return norm(col.column_type) == norm(want) and (col.is_nullable == "YES") == ("not null" not in want)


def _conform_columns() -> None:
    for table, column, definition, max_len in COLUMNS:
        col = _column(table, column)
        if col is None or _same_definition(col, definition):
            continue
        if max_len is not None:
            longest = _rows(f"SELECT MAX(CHAR_LENGTH(`{column}`)) AS n FROM `{table}`")[0].n or 0
            if longest > max_len:
                log.warning("%s.%s holds a value of %d characters, too long for %s: left as %s",
                            table, column, longest, definition, col.column_type)
                continue
        if "NOT NULL" in definition:
            nulls = _rows(f"SELECT COUNT(*) AS n FROM `{table}` WHERE `{column}` IS NULL")[0].n
            if nulls:
                log.warning("%s.%s has %d empty rows, can't become NOT NULL: left as %s",
                            table, column, nulls, col.column_type)
                continue
        op.execute(f"ALTER TABLE `{table}` MODIFY `{column}` {definition}")
        log.info("%s.%s: %s -> %s", table, column, col.column_type, definition)


def _add_indexes() -> None:
    for name, table, columns in INDEXES:
        existing = {r.index_name for r in _rows(
            "SELECT DISTINCT index_name AS index_name FROM information_schema.statistics "
            "WHERE table_schema = DATABASE() AND table_name = :t", t=table)}
        if not existing and not _rows("SELECT 1 FROM information_schema.tables WHERE table_schema = DATABASE() "
                                      "AND table_name = :t", t=table):
            continue
        if name in existing:
            continue
        try:
            op.create_index(name, table, list(columns))
        except Exception as exc:
            log.warning("Could not create index %s on %s: %s", name, table, str(exc).splitlines()[0][:200])


def upgrade() -> None:
    if op.get_bind().dialect.name not in ("mysql", "mariadb"):
        return
    _fix_auto_ids()
    _conform_columns()
    _add_indexes()


def downgrade() -> None:
    raise NotImplementedError("0002 only repairs columns; there is nothing to go back to.")
