"""One row of settings per user id: rule acceptances, Who's online privacy, catalog language,
passport frame.

Replaces one-row-per-user tables, whose rows are copied in once and the old tables then
renamed to <name>_legacy:

    user_sub_rules_accepted    -> sub_rules_accepted_at
    user_order_rules_accepted  -> order_rules_accepted_at
    user_privacy_settings      -> hide_presence
    user_catalog_prefs         -> catalog_language
    user_passport_progress     -> passport_frame (its streak totals are replayed from
                                  user_checkins instead, see utils.passport_stamps)

Rule acceptance is stored under every id a person goes by (Discord id and website account id,
see utils.unified_auth.resolve_all_user_ids), so its readers take a list of ids. Revoking an
acceptance clears the column rather than deleting the row, which holds the other settings.
accepted_at values are ISO-8601 text, as before: punishment records keep snapshots of them
for the dashboard's Undo (utils.discord_membership).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Iterable, Optional

from utils.database import connect_db

logger = logging.getLogger("UserSettings")

RULE_COLUMNS = {"sub": "sub_rules_accepted_at", "order": "order_rules_accepted_at"}

# (old table, its columns, the user_settings column they fill)
_LEGACY = (
    ("user_sub_rules_accepted", "user_id, accepted_at", "sub_rules_accepted_at"),
    ("user_order_rules_accepted", "user_id, accepted_at", "order_rules_accepted_at"),
    ("user_privacy_settings", "user_id, hide_presence", "hide_presence"),
    ("user_catalog_prefs", "user_id, language", "catalog_language"),
    ("user_passport_progress", "user_id, equipped_frame", "passport_frame"),
)

# Columns added after the table first shipped: (name, DDL)
_ADDED_COLUMNS = (("passport_frame", "VARCHAR(32) DEFAULT NULL"),)

_ready = False
_retry_at = 0.0  # after a failed ALTER, wait before trying again
_ready_lock = threading.Lock()


def _ids(user_ids: Iterable) -> list[str]:
    return list(dict.fromkeys(str(u).strip() for u in user_ids if str(u or "").strip()))


def _rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


def _ensure(conn) -> None:
    """Create the table (also declared in utils/db_models.py) and move the old tables' rows in, once per process."""
    global _ready, _retry_at
    if _ready or time.time() < _retry_at:
        return
    with _ready_lock:
        if _ready or time.time() < _retry_at:
            return
        conn.execute(
            "CREATE TABLE IF NOT EXISTS user_settings ("
            "user_id VARCHAR(64) PRIMARY KEY, "
            "sub_rules_accepted_at VARCHAR(64) DEFAULT NULL, "
            "order_rules_accepted_at VARCHAR(64) DEFAULT NULL, "
            "hide_presence INTEGER NOT NULL DEFAULT 0, "
            "catalog_language VARCHAR(16) DEFAULT NULL, "
            "passport_frame VARCHAR(32) DEFAULT NULL, "
            "updated_at BIGINT NOT NULL DEFAULT 0)"
        )
        conn.commit()
        for name, ddl in _ADDED_COLUMNS:
            try:
                conn.execute(f"SELECT {name} FROM user_settings LIMIT 0").fetchall()
            except Exception:
                _rollback(conn)
                try:
                    conn.execute(f"ALTER TABLE user_settings ADD COLUMN {name} {ddl}")
                    conn.commit()
                except Exception as exc:
                    # Not ready: the old tables stay where they are and this is retried next time
                    _rollback(conn)
                    logger.warning("Could not add user_settings.%s (retrying in 10 minutes): %s", name, exc)
                    _retry_at = time.time() + 600
                    return
        for table, columns, target in _LEGACY:
            _migrate(conn, table, columns, target)
        _ready = True


def _migrate(conn, table: str, columns: str, target: str) -> None:
    try:
        rows = conn.execute(f"SELECT {columns} FROM {table}").fetchall()
    except Exception:
        _rollback(conn)  # already moved, or never created
        return
    # Fill only what the new table doesn't have yet: another process may have written it already
    if target == "hide_presence":
        update = "hide_presence = CASE WHEN hide_presence = 1 THEN 1 ELSE excluded.hide_presence END"
    else:
        update = f"{target} = COALESCE({target}, excluded.{target})"
    try:
        now = int(time.time())
        for row in rows:
            uid, value = str(row[0] or "").strip(), row[1]
            if not uid or value is None:
                continue
            if target == "hide_presence":
                value = 1 if int(value or 0) else 0
            conn.execute(
                f"INSERT INTO user_settings (user_id, {target}, updated_at) VALUES (?, ?, ?) "
                f"ON CONFLICT(user_id) DO UPDATE SET {update}",
                (uid[:64], value, now),
            )
        conn.commit()
    except Exception as exc:
        _rollback(conn)
        logger.warning("Could not move %s into user_settings (will retry): %s", table, exc)
        return
    # Out of the way, so a later start doesn't copy revoked acceptances back in. Kept, not dropped.
    for name in (f"{table}_legacy", f"{table}_legacy_{int(time.time())}"):
        try:
            conn.execute(f"ALTER TABLE {table} RENAME TO {name}")
            conn.commit()
            logger.info("Moved %d row(s) of %s into user_settings; old table is now %s", len(rows), table, name)
            return
        except Exception:
            _rollback(conn)
    logger.warning("Copied %s into user_settings but could not rename it", table)


def _set(conn, user_id: str, column: str, value) -> None:
    conn.execute(
        f"INSERT INTO user_settings (user_id, {column}, updated_at) VALUES (?, ?, ?) "
        f"ON CONFLICT(user_id) DO UPDATE SET {column} = excluded.{column}, updated_at = excluded.updated_at",
        (str(user_id)[:64], value, int(time.time())),
    )


# ── Rule acceptance ───────────────────────────────────────────────────────────

def rules_accepted_at(kind: str, user_ids: Iterable) -> Optional[str]:
    """When any of these ids accepted the rules ("sub" or "order"), or None."""
    column = RULE_COLUMNS[kind]
    ids = _ids(user_ids)
    if not ids:
        return None
    with connect_db() as conn:
        _ensure(conn)
        row = conn.execute(
            f"SELECT {column} FROM user_settings WHERE user_id IN ({','.join('?' * len(ids))}) "
            f"AND {column} IS NOT NULL LIMIT 1",
            ids,
        ).fetchone()
    return row[0] if row else None


def rules_acceptances(kind: str, user_ids: Iterable) -> list[dict]:
    """Each id's acceptance, as [{"user_id", "accepted_at"}] (the snapshot an undo restores)."""
    column = RULE_COLUMNS[kind]
    ids = _ids(user_ids)
    if not ids:
        return []
    with connect_db() as conn:
        _ensure(conn)
        rows = conn.execute(
            f"SELECT user_id, {column} FROM user_settings WHERE user_id IN ({','.join('?' * len(ids))}) "
            f"AND {column} IS NOT NULL",
            ids,
        ).fetchall()
    return [{"user_id": str(r[0]), "accepted_at": r[1]} for r in rows]


def accept_rules(kind: str, user_ids: Iterable, accepted_at: str) -> None:
    column = RULE_COLUMNS[kind]
    with connect_db() as conn:
        _ensure(conn)
        for uid in _ids(user_ids):
            _set(conn, uid, column, accepted_at)
        conn.commit()


def restore_rules(kind: str, acceptances: Iterable[dict]) -> bool:
    """Put back acceptances from rules_acceptances(). True if any were restored."""
    column = RULE_COLUMNS[kind]
    restored = False
    with connect_db() as conn:
        _ensure(conn)
        for item in acceptances or []:
            if item.get("user_id") and item.get("accepted_at"):
                _set(conn, item["user_id"], column, item["accepted_at"])
                restored = True
        conn.commit()
    return restored


def revoke_rules(kind: str, user_ids: Iterable) -> None:
    column = RULE_COLUMNS[kind]
    ids = _ids(user_ids)
    if not ids:
        return
    with connect_db() as conn:
        _ensure(conn)
        conn.execute(
            f"UPDATE user_settings SET {column} = NULL, updated_at = ? WHERE user_id IN ({','.join('?' * len(ids))})",
            (int(time.time()), *ids),
        )
        conn.commit()


# ── Who's online privacy ──────────────────────────────────────────────────────

def hide_presence(user_id: str) -> bool:
    with connect_db() as conn:
        _ensure(conn)
        row = conn.execute("SELECT hide_presence FROM user_settings WHERE user_id = ?", (str(user_id),)).fetchone()
    return bool(row and int(row[0] or 0))


def set_hide_presence(conn, user_id: str, hide: bool) -> None:
    """On the caller's connection: the privacy endpoint clears presence in the same commit."""
    _ensure(conn)
    _set(conn, user_id, "hide_presence", 1 if hide else 0)


# ── Catalog language ──────────────────────────────────────────────────────────

def catalog_language(user_id) -> Optional[str]:
    with connect_db() as conn:
        _ensure(conn)
        row = conn.execute("SELECT catalog_language FROM user_settings WHERE user_id = ?", (str(user_id),)).fetchone()
    return row[0] if row else None


def set_catalog_language(user_id, language: str) -> None:
    with connect_db() as conn:
        _ensure(conn)
        _set(conn, user_id, "catalog_language", language)
        conn.commit()


# ── Passport frame ────────────────────────────────────────────────────────────

def passport_frame(conn, user_id: str) -> Optional[str]:
    """On the caller's connection: the passport endpoints read it inside their own transaction."""
    _ensure(conn)
    row = conn.execute("SELECT passport_frame FROM user_settings WHERE user_id = ?", (str(user_id),)).fetchone()
    return row[0] if row else None


def set_passport_frame(conn, user_id: str, frame: Optional[str]) -> None:
    """On the caller's connection, which commits."""
    _ensure(conn)
    _set(conn, user_id, "passport_frame", frame)
