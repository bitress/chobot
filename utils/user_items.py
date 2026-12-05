"""Catalog items a user keeps in a list: their collection and their wishlist.

One table, user_items(user_id, list_name, item_id), replaces user_collection_items and
user_wishlist_items, which had identical columns. Their rows are copied in once per database, in
their original order, and the old tables renamed to <name>_legacy.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Iterable

logger = logging.getLogger("UserItems")

COLLECTION = "collection"
WISHLIST = "wishlist"
LISTS = (COLLECTION, WISHLIST)
_LEGACY = (("user_collection_items", COLLECTION), ("user_wishlist_items", WISHLIST))

ITEM_ID_MAX = 128

_ready = False
_ready_lock = threading.Lock()


def _rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


def ensure(conn) -> None:
    """Create user_items (also declared in utils/db_models.py) and move the old tables in, once per process."""
    global _ready
    if _ready:
        return
    with _ready_lock:
        if _ready:
            return
        conn.execute(
            "CREATE TABLE IF NOT EXISTS user_items ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id VARCHAR(64) NOT NULL, "
            "list_name VARCHAR(16) NOT NULL, "
            "item_id VARCHAR(128) NOT NULL, "
            "created_at VARCHAR(64) NOT NULL)"
        )
        conn.commit()
        for sql in ("CREATE UNIQUE INDEX IF NOT EXISTS ix_user_items_uid_list_item ON user_items (user_id, list_name, item_id)",
                    "CREATE UNIQUE INDEX ix_user_items_uid_list_item ON user_items (user_id, list_name, item_id)"):
            try:
                conn.execute(sql)
                conn.commit()
                break
            except Exception:
                _rollback(conn)
        for table, kind in _LEGACY:
            _migrate(conn, table, kind)
        _ready = True


def _migrate(conn, table: str, kind: str) -> None:
    try:
        conn.execute(f"SELECT id FROM {table} LIMIT 1").fetchall()
    except Exception:
        _rollback(conn)  # already moved, or never created
        return
    try:
        # Rows already copied (another process got here first) are skipped by the unique index
        conn.execute(
            f"INSERT OR IGNORE INTO user_items (user_id, list_name, item_id, created_at) "
            f"SELECT user_id, '{kind}', item_id, created_at FROM {table} ORDER BY id",
        )
        conn.commit()
    except Exception as exc:
        _rollback(conn)
        logger.warning("Could not move %s into user_items (will retry): %s", table, exc)
        return
    for name in (f"{table}_legacy", f"{table}_legacy_{int(time.time())}"):
        try:
            conn.execute(f"ALTER TABLE {table} RENAME TO {name}")
            conn.commit()
            logger.info("Moved %s into user_items; old table is now %s", table, name)
            return
        except Exception:
            _rollback(conn)
    logger.warning("Copied %s into user_items but could not rename it", table)


def _clean(item_id) -> str:
    return str(item_id or "").strip()[:ITEM_ID_MAX]


def items(conn, user_id: str, kind: str) -> list[str]:
    """The list's item ids, oldest first."""
    ensure(conn)
    rows = conn.execute(
        "SELECT item_id FROM user_items WHERE user_id = ? AND list_name = ? ORDER BY id ASC", (user_id, kind),
    ).fetchall()
    return [r[0] for r in rows if r[0]]


def count(conn, user_id: str, kind: str) -> int:
    ensure(conn)
    row = conn.execute("SELECT COUNT(*) FROM user_items WHERE user_id = ? AND list_name = ?", (user_id, kind)).fetchone()
    return int(row[0] or 0) if row else 0


def add(conn, user_id: str, kind: str, item_id, created_at: str) -> None:
    ensure(conn)
    conn.execute(
        "INSERT OR IGNORE INTO user_items (user_id, list_name, item_id, created_at) VALUES (?, ?, ?, ?)",
        (user_id, kind, _clean(item_id), created_at),
    )


def remove(conn, user_id: str, kind: str, item_id) -> None:
    ensure(conn)
    conn.execute("DELETE FROM user_items WHERE user_id = ? AND list_name = ? AND item_id = ?",
                 (user_id, kind, _clean(item_id)))


def clear(conn, user_id: str, kind: str) -> None:
    ensure(conn)
    conn.execute("DELETE FROM user_items WHERE user_id = ? AND list_name = ?", (user_id, kind))


def replace(conn, user_id: str, kind: str, item_ids: Iterable, created_at: str) -> None:
    clear(conn, user_id, kind)
    for item_id in item_ids:
        if _clean(item_id):
            add(conn, user_id, kind, item_id, created_at)
