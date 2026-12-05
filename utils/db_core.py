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

import time
from typing import Any, Callable, Iterable, Mapping

from sqlalchemy import Integer, String, Table, case, literal, literal_column
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.expression import FunctionElement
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


# ---------------------------------------------------------------------------
# Manila (UTC+8, no daylight saving) calendar fields of an epoch-seconds column.
# MySQL: TIMESTAMPADD from the epoch, so the server's time_zone does not shift the result
# (FROM_UNIXTIME converts to the session time zone). Formats are bound, keeping % out of the SQL.

MANILA_OFFSET = 8 * 3600


class _ManilaField(FunctionElement):
    inherit_cache = True


class local_day(_ManilaField):
    """'YYYY-MM-DD' in Manila (a string on both databases, so jsonify never sees a date object)."""
    type = String()
    name = "local_day"
    inherit_cache = True


class local_datetime(_ManilaField):
    """'YYYY-MM-DD HH:MM:SS' in Manila."""
    type = String()
    name = "local_datetime"
    inherit_cache = True


class local_hour(_ManilaField):
    """0-23 in Manila."""
    type = Integer()
    name = "local_hour"
    inherit_cache = True


class local_weekday(_ManilaField):
    """0 = Sunday ... 6 = Saturday in Manila (SQLite's %w)."""
    type = Integer()
    name = "local_weekday"
    inherit_cache = True


def _mysql_manila(compiler, element, **kw):
    return f"TIMESTAMPADD(SECOND, {compiler.process(list(element.clauses)[0], **kw)} + {MANILA_OFFSET}, '1970-01-01')"


def _bound(compiler, value, **kw):
    return compiler.process(literal(value, String()), **kw)


@compiles(local_day, "mysql")
def _local_day_mysql(element, compiler, **kw):
    return f"DATE_FORMAT({_mysql_manila(compiler, element, **kw)}, {_bound(compiler, '%Y-%m-%d', **kw)})"


@compiles(local_datetime, "mysql")
def _local_datetime_mysql(element, compiler, **kw):
    return f"DATE_FORMAT({_mysql_manila(compiler, element, **kw)}, {_bound(compiler, '%Y-%m-%d %H:%i:%s', **kw)})"


@compiles(local_hour, "mysql")
def _local_hour_mysql(element, compiler, **kw):
    return f"HOUR({_mysql_manila(compiler, element, **kw)})"


@compiles(local_weekday, "mysql")
def _local_weekday_mysql(element, compiler, **kw):
    return f"(DAYOFWEEK({_mysql_manila(compiler, element, **kw)}) - 1)"


def _sqlite_manila(fn: str, element, compiler, fmt: str | None = None, **kw) -> str:
    first = f"'{fmt}', " if fmt else ""
    return f"{fn}({first}{compiler.process(list(element.clauses)[0], **kw)}, 'unixepoch', '+8 hours')"


@compiles(local_day, "sqlite")
def _local_day_sqlite(element, compiler, **kw):
    return _sqlite_manila("date", element, compiler, **kw)


@compiles(local_datetime, "sqlite")
def _local_datetime_sqlite(element, compiler, **kw):
    return _sqlite_manila("datetime", element, compiler, **kw)


@compiles(local_hour, "sqlite")
def _local_hour_sqlite(element, compiler, **kw):
    return f"CAST({_sqlite_manila('strftime', element, compiler, fmt='%H', **kw)} AS INTEGER)"


@compiles(local_weekday, "sqlite")
def _local_weekday_sqlite(element, compiler, **kw):
    return f"CAST({_sqlite_manila('strftime', element, compiler, fmt='%w', **kw)} AS INTEGER)"


def days_ago(days: float, now: float | None = None) -> int:
    """Epoch seconds `days` days before now: the cutoff for "the last N days"."""
    return int((time.time() if now is None else now) - days * 86400)


def manila_day_start(now: float | None = None) -> int:
    """Epoch seconds of today's midnight in Manila."""
    now = time.time() if now is None else now
    return int((now + MANILA_OFFSET) // 86400 * 86400 - MANILA_OFFSET)
