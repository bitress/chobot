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

from sqlalchemy import column, delete, func, literal, select, text
from sqlalchemy import table as sa_table

from utils.db_core import insert_ignore
from utils.db_models import UserItem

T = UserItem.__table__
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
    """Move the old list tables into user_items (declared in utils/db_models.py), once per process."""
    global _ready
    if _ready:
        return
    with _ready_lock:
        if _ready:
            return
        for table, kind in _LEGACY:
            _migrate(conn, table, kind)
        _ready = True


def _migrate(conn, table: str, kind: str) -> None:
    try:
        conn.run(select(column("id")).select_from(sa_table(table)).limit(1)).fetchall()
    except Exception:
        _rollback(conn)  # already moved, or never created
        return
    try:
        # Rows already copied (another process got here first) are skipped by the unique index
        old = sa_table(table, column("id"), column("user_id"), column("item_id"), column("created_at"))
        conn.run(insert_ignore(
            UserItem, columns=["user_id", "list_name", "item_id", "created_at"],
            select=select(old.c.user_id, literal(kind), old.c.item_id, old.c.created_at).order_by(old.c.id),
        ))
        conn.commit()
    except Exception as exc:
        _rollback(conn)
        logger.warning("Could not move %s into user_items (will retry): %s", table, exc)
        return
    for name in (f"{table}_legacy", f"{table}_legacy_{int(time.time())}"):
        try:
            conn.run(text(f"ALTER TABLE {table} RENAME TO {name}"))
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
    rows = conn.run(
        select(T.c.item_id).where(T.c.user_id == user_id, T.c.list_name == kind).order_by(T.c.id)
    ).fetchall()
    return [r[0] for r in rows if r[0]]


def count(conn, user_id: str, kind: str) -> int:
    ensure(conn)
    return int(conn.run(
        select(func.count()).select_from(T).where(T.c.user_id == user_id, T.c.list_name == kind)
    ).scalar() or 0)


def add(conn, user_id: str, kind: str, item_id, created_at: str) -> None:
    ensure(conn)
    conn.run(insert_ignore(T, {"user_id": user_id, "list_name": kind, "item_id": _clean(item_id),
                               "created_at": created_at}))


def remove(conn, user_id: str, kind: str, item_id) -> None:
    ensure(conn)
    conn.run(delete(T).where(T.c.user_id == user_id, T.c.list_name == kind, T.c.item_id == _clean(item_id)))


def clear(conn, user_id: str, kind: str) -> None:
    ensure(conn)
    conn.run(delete(T).where(T.c.user_id == user_id, T.c.list_name == kind))


def replace(conn, user_id: str, kind: str, item_ids: Iterable, created_at: str) -> None:
    clear(conn, user_id, kind)
    for item_id in item_ids:
        if _clean(item_id):
            add(conn, user_id, kind, item_id, created_at)
