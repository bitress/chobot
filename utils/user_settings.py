"""One row of settings per user id: rule acceptances, Who's online privacy, catalog and UI languages,
passport frame, festive effects.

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

from sqlalchemy import case, column, func, select, text, update
from sqlalchemy import table as sa_table

from utils.database import connect_db
from utils.db_core import upsert
from utils.db_models import UserSettings

S = UserSettings.__table__

logger = logging.getLogger("UserSettings")

RULE_COLUMNS = {"sub": S.c.sub_rules_accepted_at, "order": S.c.order_rules_accepted_at}

# (old table, its columns, the user_settings column they fill)
_LEGACY = (
    ("user_sub_rules_accepted", "user_id, accepted_at", "sub_rules_accepted_at"),
    ("user_order_rules_accepted", "user_id, accepted_at", "order_rules_accepted_at"),
    ("user_privacy_settings", "user_id, hide_presence", "hide_presence"),
    ("user_catalog_prefs", "user_id, language", "catalog_language"),
    ("user_passport_progress", "user_id, equipped_frame", "passport_frame"),
)

_ready = False
_ready_lock = threading.Lock()


def _ids(user_ids: Iterable) -> list[str]:
    return list(dict.fromkeys(str(u).strip() for u in user_ids if str(u or "").strip()))


def _rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


def _ensure(conn) -> None:
    """Move the old tables' rows in (table declared in utils/db_models.py), once per process."""
    global _ready
    if _ready:
        return
    with _ready_lock:
        if _ready:
            return
        for table, columns, target in _LEGACY:
            _migrate(conn, table, columns, target)
        _ready = True


def _migrate(conn, table: str, columns: str, target: str) -> None:
    try:
        names = [c.strip() for c in columns.split(",")]
        rows = conn.run(select(*(column(n) for n in names)).select_from(sa_table(table))).fetchall()
    except Exception:
        _rollback(conn)  # already moved, or never created
        return
    # Fill only what the new table doesn't have yet: another process may have written it already
    if target == "hide_presence":
        def fill(new):
            return {"hide_presence": case((S.c.hide_presence == 1, 1), else_=new["hide_presence"])}
    else:
        def fill(new):
            return {target: func.coalesce(S.c[target], new[target])}
    try:
        now = int(time.time())
        for row in rows:
            uid, value = str(row[0] or "").strip(), row[1]
            if not uid or value is None:
                continue
            if target == "hide_presence":
                value = 1 if int(value or 0) else 0
            conn.run(upsert(S, {"user_id": uid[:64], target: value, "updated_at": now}, key=["user_id"], update=fill))
        conn.commit()
    except Exception as exc:
        _rollback(conn)
        logger.warning("Could not move %s into user_settings (will retry): %s", table, exc)
        return
    # Out of the way, so a later start doesn't copy revoked acceptances back in. Kept, not dropped.
    for name in (f"{table}_legacy", f"{table}_legacy_{int(time.time())}"):
        try:
            conn.run(text(f"ALTER TABLE {table} RENAME TO {name}"))
            conn.commit()
            logger.info("Moved %d row(s) of %s into user_settings; old table is now %s", len(rows), table, name)
            return
        except Exception:
            _rollback(conn)
    logger.warning("Copied %s into user_settings but could not rename it", table)


def _set(conn, user_id: str, column: str, value) -> None:
    conn.run(upsert(S, {"user_id": str(user_id)[:64], column: value, "updated_at": int(time.time())}, key=["user_id"]))


# ── Rule acceptance ───────────────────────────────────────────────────────────

def rules_accepted_at(kind: str, user_ids: Iterable) -> Optional[str]:
    """When any of these ids accepted the rules ("sub" or "order"), or None."""
    column = RULE_COLUMNS[kind]
    ids = _ids(user_ids)
    if not ids:
        return None
    with connect_db() as conn:
        _ensure(conn)
        return conn.run(select(column).where(S.c.user_id.in_(ids), column.is_not(None)).limit(1)).scalar()


def rules_acceptances(kind: str, user_ids: Iterable) -> list[dict]:
    """Each id's acceptance, as [{"user_id", "accepted_at"}] (the snapshot an undo restores)."""
    column = RULE_COLUMNS[kind]
    ids = _ids(user_ids)
    if not ids:
        return []
    with connect_db() as conn:
        _ensure(conn)
        rows = conn.run(select(S.c.user_id, column).where(S.c.user_id.in_(ids), column.is_not(None))).fetchall()
    return [{"user_id": str(r[0]), "accepted_at": r[1]} for r in rows]


def accept_rules(kind: str, user_ids: Iterable, accepted_at: str) -> None:
    column = RULE_COLUMNS[kind]
    with connect_db() as conn:
        _ensure(conn)
        for uid in _ids(user_ids):
            _set(conn, uid, column.name, accepted_at)
        conn.commit()


def restore_rules(kind: str, acceptances: Iterable[dict]) -> bool:
    """Put back acceptances from rules_acceptances(). True if any were restored."""
    column = RULE_COLUMNS[kind]
    restored = False
    with connect_db() as conn:
        _ensure(conn)
        for item in acceptances or []:
            if item.get("user_id") and item.get("accepted_at"):
                _set(conn, item["user_id"], column.name, item["accepted_at"])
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
        conn.run(update(S).where(S.c.user_id.in_(ids)).values({column: None, S.c.updated_at: int(time.time())}))
        conn.commit()


# ── Who's online privacy ──────────────────────────────────────────────────────

def hide_presence(user_id: str) -> bool:
    with connect_db() as conn:
        _ensure(conn)
        value = conn.run(select(S.c.hide_presence).where(S.c.user_id == str(user_id))).scalar()
    return bool(int(value or 0))


def set_hide_presence(conn, user_id: str, hide: bool) -> None:
    """On the caller's connection: the privacy endpoint clears presence in the same commit."""
    _ensure(conn)
    _set(conn, user_id, "hide_presence", 1 if hide else 0)


# ── Catalog language ──────────────────────────────────────────────────────────

def catalog_language(user_id) -> Optional[str]:
    with connect_db() as conn:
        _ensure(conn)
        return conn.run(select(S.c.catalog_language).where(S.c.user_id == str(user_id))).scalar()


def set_catalog_language(user_id, language: str) -> None:
    with connect_db() as conn:
        _ensure(conn)
        _set(conn, user_id, "catalog_language", language)
        conn.commit()


# ── UI language ───────────────────────────────────────────────────────────────

def ui_language(user_id) -> Optional[str]:
    with connect_db() as conn:
        _ensure(conn)
        return conn.run(select(S.c.ui_language).where(S.c.user_id == str(user_id))).scalar()


def set_ui_language(user_id, language: str) -> None:
    with connect_db() as conn:
        _ensure(conn)
        _set(conn, user_id, "ui_language", language)
        conn.commit()


# ── Passport frame ────────────────────────────────────────────────────────────

def passport_frame(conn, user_id: str) -> Optional[str]:
    """On the caller's connection: the passport endpoints read it inside their own transaction."""
    _ensure(conn)
    return conn.run(select(S.c.passport_frame).where(S.c.user_id == str(user_id))).scalar()


def set_passport_frame(conn, user_id: str, frame: Optional[str]) -> None:
    """On the caller's connection, which commits."""
    _ensure(conn)
    _set(conn, user_id, "passport_frame", frame)


# ── Festive effects ───────────────────────────────────────────────────────────

def festive_effects(user_id) -> Optional[bool]:
    """Whether this member wants the website's seasonal decorations; None if they never chose."""
    with connect_db() as conn:
        _ensure(conn)
        value = conn.run(select(S.c.festive_effects).where(S.c.user_id == str(user_id))).scalar()
    return None if value is None else bool(int(value))


def set_festive_effects(user_id, enabled: Optional[bool]) -> None:
    """None clears the choice, so each device goes back to its own switch."""
    with connect_db() as conn:
        _ensure(conn)
        _set(conn, user_id, "festive_effects", None if enabled is None else int(bool(enabled)))
        conn.commit()
