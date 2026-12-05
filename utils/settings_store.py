"""The `settings` key/value table, in SQLAlchemy Core.

Each function takes the caller's connection (utils.database.connect_db()), so a read and a write
can share the caller's transaction. `key` is a reserved word in MySQL; Core quotes it.
"""

from __future__ import annotations

from typing import Iterable, Optional

from sqlalchemy import delete, select

from utils.db_core import upsert
from utils.db_models import Setting

T = Setting.__table__


def get(conn, key: str, default: Optional[str] = None) -> Optional[str]:
    row = conn.run(select(T.c.value).where(T.c.key == key)).fetchone()
    return default if row is None else row[0]


def get_many(conn, keys: Iterable[str]) -> dict[str, str]:
    keys = list(keys)
    if not keys:
        return {}
    return {r[0]: r[1] for r in conn.run(select(T.c.key, T.c.value).where(T.c.key.in_(keys))).fetchall()}


def with_prefix(conn, prefix: str) -> dict[str, str]:
    stmt = select(T.c.key, T.c.value).where(T.c.key.startswith(prefix, autoescape=True))
    return {r[0]: r[1] for r in conn.run(stmt).fetchall()}


def all_settings(conn) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in conn.run(select(T.c.key, T.c.value).order_by(T.c.key)).fetchall()]


def put(conn, key: str, value: str) -> None:
    conn.run(upsert(T, {"key": key, "value": value}, key=["key"]))


def remove(conn, key: str) -> None:
    conn.run(delete(T).where(T.c.key == key))
