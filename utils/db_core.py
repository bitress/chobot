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

from sqlalchemy import Table, case, literal_column
from sqlalchemy.dialects import mysql, sqlite

from utils.database import get_backend


def _table(model_or_table) -> Table:
    return getattr(model_or_table, "__table__", model_or_table)


def _first(values):
    return values[0] if isinstance(values, (list, tuple)) else values


def _values(stmt, values):
    return stmt.values(list(values)) if isinstance(values, (list, tuple)) else stmt.values(**values)


def upsert(
    model_or_table,
    values: Mapping[str, Any] | list[Mapping[str, Any]],
    key: Iterable[str],
    update: Iterable[str] | Callable[[Any], Mapping[str, Any]] | None = None,
    owned_by: str | None = None,
):
    """INSERT, or UPDATE the existing row when `key` (a primary key or unique index) matches.

    values: one row, or a list of rows (one multi-row INSERT).

    update: the columns to overwrite with the new values (default: every inserted column that
    is not part of the key), or a function given `new` (new["col"] is the value being inserted)
    returning {column: expression}, e.g. lambda new: {"visits": T.c.visits + 1}.
    MySQL: ON DUPLICATE KEY UPDATE. SQLite: ON CONFLICT (key) DO UPDATE.

    MySQL applies the SET list in order and later items see earlier ones' new values, so an
    expression that reads the row's old value must come before the column it reads is set.

    owned_by: a column (e.g. "user_id") that must match for the update to happen, for keys the
    client chooses: another owner's row with the same key is left as it is.
    """
    table = _table(model_or_table)
    key = list(key)
    if get_backend() == "mysql":
        stmt = _values(mysql.insert(table), values)
        new = stmt.inserted
    else:
        stmt = _values(sqlite.insert(table), values)
        new = stmt.excluded
    if callable(update):
        set_ = dict(update(new))
    else:
        columns = list(update) if update is not None else [c for c in _first(values) if c not in key]
        set_ = {c: new[c] for c in columns}
    if owned_by:
        same_owner = table.c[owned_by] == new[owned_by]
        set_ = {c: case((same_owner, v), else_=table.c[c]) for c, v in set_.items() if c != owned_by}
    if not set_:
        return insert_ignore(table, values, key)
    if get_backend() == "mysql":
        return stmt.on_duplicate_key_update(list(set_.items()))  # pairs keep the order; a dict is re-sorted
    return stmt.on_conflict_do_update(index_elements=key, set_=set_)


def insert_ignore(model_or_table, values: Mapping[str, Any] | list[Mapping[str, Any]] | None = None,
                  key: Iterable[str] | None = None, *, columns: Iterable[str] | None = None, select=None):
    """INSERT that does nothing when the row already exists (any unique key on SQLite unless `key`).
    values: one row, or a list of rows; or columns= and select= for INSERT ... SELECT.
    The result's rowcount is the number of rows inserted."""
    table = _table(model_or_table)

    def build(stmt):
        return stmt.from_select(list(columns), select) if select is not None else _values(stmt, values)

    if get_backend() == "mysql":
        return build(mysql.insert(table)).prefix_with("IGNORE")
    if select is not None:
        # SQLite parses "SELECT ... FROM t ON CONFLICT" as a join constraint without a WHERE
        select = select.where(literal_column("1") == 1)
    stmt = build(sqlite.insert(table))
    return stmt.on_conflict_do_nothing(index_elements=list(key) if key else None)
