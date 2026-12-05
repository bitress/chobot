"""SQLAlchemy Core helpers for statements whose SQL differs between SQLite and MySQL.

Run statements with Connection.run() (utils/database.py), on the same connection and transaction
as hand-written SQL:

    from sqlalchemy import select
    from utils.db_core import upsert
    from utils.db_models import UserSettings as S

    conn.run(select(S.catalog_language).where(S.user_id == uid)).scalar()
    conn.run(upsert(S, {"user_id": uid, "catalog_language": "JPja"}, key=["user_id"]))

Columns come from utils/db_models.py, so a misspelt column fails when the statement is built,
not as SQL that only breaks on the production database.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping

from sqlalchemy import Table
from sqlalchemy.dialects import mysql, sqlite

from utils.database import get_backend


def _table(model_or_table) -> Table:
    return getattr(model_or_table, "__table__", model_or_table)


def upsert(
    model_or_table,
    values: Mapping[str, Any],
    key: Iterable[str],
    update: Iterable[str] | Callable[[Any], Mapping[str, Any]] | None = None,
):
    """INSERT, or UPDATE the existing row when `key` (a primary key or unique index) matches.

    update: the columns to overwrite with the new values (default: every inserted column that
    is not part of the key), or a function given `new` (new["col"] is the value being inserted)
    returning {column: expression}, e.g. lambda new: {"visits": T.c.visits + 1}.
    MySQL: ON DUPLICATE KEY UPDATE. SQLite: ON CONFLICT (key) DO UPDATE.
    """
    table = _table(model_or_table)
    key = list(key)
    if get_backend() == "mysql":
        stmt = mysql.insert(table).values(**values)
        new = stmt.inserted
    else:
        stmt = sqlite.insert(table).values(**values)
        new = stmt.excluded
    if callable(update):
        set_ = dict(update(new))
    else:
        columns = list(update) if update is not None else [c for c in values if c not in key]
        set_ = {c: new[c] for c in columns}
    if not set_:
        return insert_ignore(table, values, key)
    if get_backend() == "mysql":
        return stmt.on_duplicate_key_update(set_)
    return stmt.on_conflict_do_update(index_elements=key, set_=set_)


def insert_ignore(model_or_table, values: Mapping[str, Any], key: Iterable[str] | None = None):
    """INSERT that does nothing when the row already exists (any unique key on SQLite unless `key`)."""
    table = _table(model_or_table)
    if get_backend() == "mysql":
        return mysql.insert(table).values(**values).prefix_with("IGNORE")
    stmt = sqlite.insert(table).values(**values)
    return stmt.on_conflict_do_nothing(index_elements=list(key) if key else None)
