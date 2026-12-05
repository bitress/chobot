"""SQLAlchemy-backed database compatibility helpers.

The app historically used sqlite3/aiosqlite directly.  This module keeps the
small DB-API surface the rest of the code expects while allowing the backend to
be selected with configuration.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any, Iterable
from urllib.parse import quote_plus

from sqlalchemy import create_engine, event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from utils.config import Config

logger = logging.getLogger("Database")


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SQLITE_PATH = os.path.join(PROJECT_ROOT, "chobot.db")
_schema_lock = threading.Lock()
_schema_ready = False


DbError = SQLAlchemyError
DbOperationalError = Exception


class Row:
    def __init__(self, values: Iterable[Any], columns: Iterable[str] | None = None):
        self._values = tuple(values)
        self._columns = list(columns or [])
        self._index = {name: idx for idx, name in enumerate(self._columns)}

    def __getitem__(self, key):
        if isinstance(key, str):
            return self._values[self._index[key]]
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def keys(self):
        return self._columns

    def items(self):
        return ((key, self[key]) for key in self._columns)

    def get(self, key: str, default: Any = None) -> Any:
        return self[key] if key in self._index else default


class Cursor:
    def __init__(self, cursor, rowcount_override: int | None = None):
        self._cursor = cursor
        self._rowcount_override = rowcount_override

    @property
    def rowcount(self):
        if self._rowcount_override is not None:
            return self._rowcount_override
        return self._cursor.rowcount

    @property
    def lastrowid(self):
        return getattr(self._cursor, "lastrowid", None)

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is None:
            return None
        return Row(row, self._columns())

    def fetchall(self):
        columns = self._columns()
        return [Row(row, columns) for row in self._cursor.fetchall()]

    def _columns(self):
        return [col[0] for col in self._cursor.description or []]


class CoreCursor:
    """A SQLAlchemy result shaped like Cursor: rows answer row["col"], row[0] and row.get()."""

    def __init__(self, result):
        self._result = result
        self._keys = list(result.keys()) if result.returns_rows else []

    @property
    def rowcount(self):
        return self._result.rowcount

    @property
    def lastrowid(self):
        return getattr(self._result, "lastrowid", None)

    def fetchone(self):
        row = self._result.fetchone()
        return None if row is None else Row(row, self._keys)

    def fetchall(self):
        return [Row(row, self._keys) for row in self._result.fetchall()]

    def scalar(self):
        return self._result.scalar()


class Connection:
    """One pooled connection for hand-written SQL (execute) and SQLAlchemy Core (run).

    Both go through the same DBAPI connection, so they share one transaction: a function moved
    to Core can still be called with a connection the caller opened. execute() rewrites SQLite
    SQL for MySQL (_adapt_sql); run() needs no rewriting, SQLAlchemy compiles for the database.
    """

    def __init__(self, sa_conn, dialect: str):
        self._sa = sa_conn
        self._conn = sa_conn.connection  # the pooled DBAPI connection under it
        self._dialect = dialect
        self._last_rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type:
                self.rollback()
            else:
                self.commit()
        finally:
            self.close()
        return False

    def execute(self, sql: str, params: Iterable[Any] | None = None):
        if self._dialect == "mysql" and _is_select_changes(sql):
            return StaticCursor([(self._last_rowcount,)], ["changes()"])

        sql, params = _adapt_sql(sql, params or (), self._dialect)
        
        retries = 3
        while True:
            try:
                cur = self._conn.cursor()
                cur.execute(sql, tuple(params or ()))
                self._last_rowcount = cur.rowcount
                return Cursor(cur)
            except Exception as e:
                err_str = str(e).lower()
                if self._dialect == "mysql" and re.search(r"CREATE\s+INDEX", sql, re.I):
                    if "duplicate key name" in err_str or "1061" in err_str:
                        return StaticCursor([], [])
                if "database is locked" in err_str or "operationalerror" in err_str:
                    try:
                        self._conn.rollback()
                    except Exception:
                        pass
                    retries -= 1
                    if retries > 0:
                        import time
                        time.sleep(0.15)
                        continue
                raise

    def run(self, statement, params: dict | list[dict] | None = None):
        """Execute a SQLAlchemy Core statement (select/insert/update/delete, or upsert())."""
        retries = 3
        while True:
            try:
                result = self._sa.execute(statement, params) if params is not None else self._sa.execute(statement)
                self._last_rowcount = result.rowcount
                return CoreCursor(result)
            except Exception as e:
                if "database is locked" in str(e).lower() and retries > 1:
                    self.rollback()
                    retries -= 1
                    import time
                    time.sleep(0.15)
                    continue
                raise

    def executemany(self, sql: str, seq_of_params: Iterable[Iterable[Any]]):
        rows = list(seq_of_params)
        if not rows:
            return StaticCursor([], [])

        last_cur = None
        for p in rows:
            last_cur = self.execute(sql, p)
        return last_cur

    def commit(self):
        # SQLAlchemy only commits a transaction it began (run()); execute() writes go straight
        # to the DBAPI connection, so commit that too (a no-op when nothing is pending).
        if self._sa.in_transaction():
            self._sa.commit()
        self._conn.commit()

    def rollback(self):
        if self._sa.in_transaction():
            self._sa.rollback()
        self._conn.rollback()

    def close(self):
        # Returning the connection to the pool already rolls back (reset_on_return="rollback"),
        # so an explicit rollback here was a second round-trip on every request.
        self._sa.close()


class StaticCursor:
    def __init__(self, rows: list[tuple], columns: list[str]):
        self._rows = rows
        self._columns = columns
        self.rowcount = len(rows)
        self.lastrowid = None

    def fetchone(self):
        if not self._rows:
            return None
        return Row(self._rows.pop(0), self._columns)

    def fetchall(self):
        rows = self._rows
        self._rows = []
        return [Row(row, self._columns) for row in rows]


# Async DB work runs on its own threads, not asyncio's default executor (only cpu+4
# threads, shared with everything else). Checkouts and work on held connections use
# separate executors: when the pool is drained, threads blocked waiting for a
# connection would otherwise take every worker, and the coroutines holding connections
# could never run the query/close that gives one back (pool timeouts until each wait expires).
_ASYNC_ACQUIRE_WORKERS = 8
_ASYNC_WORK_WORKERS = 48  # >= pool_size + max_overflow, so every held connection can progress
_executor_lock = threading.Lock()
_executors: dict[str, ThreadPoolExecutor] = {}


def _executor(kind: str) -> ThreadPoolExecutor:
    pool = _executors.get(kind)
    if pool is None:
        with _executor_lock:
            pool = _executors.get(kind)
            if pool is None:
                workers = _ASYNC_ACQUIRE_WORKERS if kind == "acquire" else _ASYNC_WORK_WORKERS
                pool = _executors[kind] = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"db-{kind}")
    return pool


async def _run_db(kind: str, fn, *args):
    return await asyncio.get_running_loop().run_in_executor(_executor(kind), functools.partial(fn, *args))


class AsyncCursor:
    def __init__(self, cursor: Cursor):
        self._cursor = cursor

    @property
    def rowcount(self):
        return self._cursor.rowcount

    @property
    def lastrowid(self):
        return self._cursor.lastrowid

    async def fetchone(self):
        return await _run_db("work", self._cursor.fetchone)

    async def fetchall(self):
        return await _run_db("work", self._cursor.fetchall)


class AsyncConnection:
    def __init__(self, conn: Connection | None = None):
        self._conn = conn

    async def __aenter__(self):
        if self._conn is None:
            acquire_task = asyncio.ensure_future(_run_db("acquire", connect_db))
            try:
                self._conn = await asyncio.shield(acquire_task)
            except asyncio.CancelledError:
                conn = await acquire_task
                await _run_db("work", conn.close)
                raise
        return self

    async def __aexit__(self, exc_type, exc, tb):
        try:
            if exc_type:
                await self.rollback()
            else:
                await self.commit()
        finally:
            await self.close()
        return False

    async def execute(self, sql: str, params: Iterable[Any] | None = None):
        cursor = await _run_db("work", self._get_connection().execute, sql, params)
        return AsyncCursor(cursor)

    async def run(self, statement, params: dict | list[dict] | None = None):
        cursor = await _run_db("work", self._get_connection().run, statement, params)
        return AsyncCursor(cursor)

    async def commit(self):
        await _run_db("work", self._get_connection().commit)

    async def rollback(self):
        await _run_db("work", self._get_connection().rollback)

    async def close(self):
        if self._conn is not None:
            await _run_db("work", self._conn.close)

    def _get_connection(self) -> Connection:
        if self._conn is None:
            raise RuntimeError("Async database connection must be entered before use")
        return self._conn


def get_backend() -> str:
    backend = (Config.DB_BACKEND or "sqlite").strip().lower()
    if backend in {"mysql", "mariadb"}:
        return "mysql"
    return "sqlite"


def get_database_url() -> str:
    if Config.DATABASE_URL:
        return Config.DATABASE_URL
    if get_backend() == "mysql":
        missing = [
            name for name, value in {
                "MYSQL_HOST": Config.MYSQL_HOST,
                "MYSQL_USER": Config.MYSQL_USER,
                "MYSQL_DATABASE": Config.MYSQL_DATABASE,
            }.items()
            if not value
        ]
        if missing:
            raise RuntimeError(f"Missing MySQL database setting(s): {', '.join(missing)}")
        user = quote_plus(Config.MYSQL_USER)
        password = quote_plus(Config.MYSQL_PASSWORD)
        host = Config.MYSQL_HOST
        return (
            f"mysql+pymysql://{user}:{password}"
            f"@{host}:{Config.MYSQL_PORT}/{Config.MYSQL_DATABASE}"
            "?charset=utf8mb4"
        )
    sqlite_path = Config.SQLITE_DB_PATH or DEFAULT_SQLITE_PATH
    return f"sqlite:///{sqlite_path.replace(os.sep, '/')}"


@lru_cache(maxsize=1)
def get_engine():
    kwargs = {
        "pool_pre_ping": True,
        "pool_recycle": 1800,
        "future": True,
    }
    if get_backend() == "sqlite":
        from sqlalchemy.pool import NullPool
        kwargs["poolclass"] = NullPool
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    else:
        kwargs.update({
            "pool_size": 20,
            "max_overflow": 20,
            "pool_timeout": 15,
            # MariaDB 11.6.2+ enables innodb_snapshot_isolation, so under the default
            # REPEATABLE READ a write to a row another connection changed after this
            # transaction's first read fails with 1020 "Record has changed since last read"
            # (e.g. two tabs' presence heartbeats: SELECT the session, then UPSERT it).
            # READ COMMITTED reads fresh data per statement and never raises 1020.
            "isolation_level": "READ COMMITTED",
        })
    engine = create_engine(get_database_url(), **kwargs)
    if get_backend() == "sqlite":
        event.listen(engine, "connect", _configure_sqlite_connection)
    return engine


def _configure_sqlite_connection(dbapi_conn, _connection_record) -> None:
    try:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA busy_timeout = 30000")
        cur.execute("PRAGMA journal_mode = WAL")
        cur.execute("PRAGMA synchronous = NORMAL")
        cur.close()
        dbapi_conn.commit()
    except Exception:
        pass


@lru_cache(maxsize=1)
def get_session_factory():
    return sessionmaker(bind=get_engine(), autoflush=False, autocommit=False, future=True)


_ALEMBIC_INI = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "alembic.ini")
_SCHEMA_LOCK_NAME = "chobot_schema_upgrade"


def upgrade_schema(engine=None) -> None:
    """Bring the database to the newest migration (migrations/versions). Raises on failure.

    On MySQL a named lock keeps two processes (the bot and the API, or two deploys) from
    migrating at the same time; the second waits and then finds nothing left to do.
    """
    from alembic import command
    from alembic.config import Config as AlembicConfig
    from sqlalchemy import text

    engine = engine or get_engine()
    cfg = AlembicConfig(_ALEMBIC_INI)
    with engine.connect() as conn:
        locked = conn.dialect.name in ("mysql", "mariadb")
        if locked and not conn.execute(text("SELECT GET_LOCK(:n, 300)"), {"n": _SCHEMA_LOCK_NAME}).scalar():
            raise RuntimeError("Timed out waiting for another process to finish migrating the schema")
        try:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            conn.commit()
        finally:
            if locked:
                conn.execute(text("SELECT RELEASE_LOCK(:n)"), {"n": _SCHEMA_LOCK_NAME})


def ensure_schema() -> None:
    """Run pending migrations once per process, before the first query.

    A failed migration is logged, not raised: the existing tables keep the app running, and the
    migration is tried again on the next start.
    """
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        try:
            upgrade_schema()
        except Exception:
            logger.exception("Schema migration failed; continuing with the tables as they are")
        _schema_ready = True


def create_model_table(name: str) -> None:
    """(Re)create one table from utils/db_models.py, with its indexes, if it does not exist.

    For code that moves an old-layout table aside at runtime (after migrations have run).
    Commit that rename/drop first: this uses its own connection.
    """
    from utils.db_models import Base

    Base.metadata.tables[name].create(get_engine(), checkfirst=True)


def connect_db(*_, **__) -> Connection:
    ensure_schema()
    return Connection(get_engine().connect(), get_backend())


def connect_async_db(*_, **__) -> AsyncConnection:
    return AsyncConnection()


def _is_select_changes(sql: str) -> bool:
    return re.sub(r"\s+", " ", sql.strip()).lower() == "select changes()"


def _adapt_sql(sql: str, params: Iterable[Any], dialect: str):
    if dialect != "mysql":
        return sql, params

    adapted = sql
    adapted = _adapt_mysql_ddl(adapted)
    adapted = _adapt_mysql_datetime_functions(adapted)
    adapted = _adapt_mysql_upsert(adapted)
    adapted = adapted.replace("INSERT OR IGNORE INTO", "INSERT IGNORE INTO")
    adapted = adapted.replace("INSERT OR REPLACE INTO", "REPLACE INTO")
    adapted = re.sub(r"\browid\b", "id", adapted, flags=re.I)
    adapted = re.sub(r'"([A-Za-z_][A-Za-z0-9_]*)"', r"`\1`", adapted)
    adapted = _quote_settings_key(adapted)
    # Escape existing % characters so PyMySQL doesn't misinterpret them
    adapted = adapted.replace("%", "%%")
    adapted = _replace_qmarks(adapted)
    return adapted, params


def _replace_qmarks(sql: str) -> str:
    out = []
    in_single = False
    in_double = False
    for ch in sql:
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        if ch == "?" and not in_single and not in_double:
            out.append("%s")
        else:
            out.append(ch)
    return "".join(out)


def _adapt_mysql_ddl(sql: str) -> str:
    if not re.search(r"CREATE\s+TABLE", sql, re.I):
        if re.search(r"CREATE\s+INDEX", sql, re.I):
            sql = re.sub(r"\s+COLLATE\s+NOCASE ", "", sql, flags=re.I)
            sql = re.sub(r"\bIF\s+NOT\s+EXISTS\s+", "", sql, flags=re.I)
            # Prevent MySQL Error 1071 (max key length 3072 bytes) on unconstrained TEXT columns
            sql = re.sub(r"\bdestination(?!\s*\(\d+\))\b", "destination(128)", sql, flags=re.I)
        return sql

    replacements = [
        (r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "BIGINT PRIMARY KEY AUTO_INCREMENT"),
        (r"\bINTEGER\s+PRIMARY\s+KEY\b", "BIGINT PRIMARY KEY"),
        (r"\buser_id\s+TEXT\s+PRIMARY\s+KEY\b", "user_id VARCHAR(64) PRIMARY KEY"),
        (r"\buser_id\s+TEXT\s+NOT\s+NULL\b", "user_id VARCHAR(64) NOT NULL"),
        (r"\buser_id\s+TEXT\b", "user_id VARCHAR(64)"),
        (r"\bid\s+TEXT\s+PRIMARY\s+KEY\b", "id VARCHAR(255) PRIMARY KEY"),
        (r"\bid\s+TEXT\s+NOT\s+NULL\b", "id VARCHAR(255) NOT NULL"),
        (r"\busername\s+TEXT\s+NOT\s+NULL\b", "username VARCHAR(255) NOT NULL"),
        (r"\busername\s+TEXT\b", "username VARCHAR(255)"),
        (r"\bisland_id\s+TEXT\s+NOT\s+NULL\b", "island_id VARCHAR(64) NOT NULL"),
        (r"\bisland_name\s+TEXT\s+NOT\s+NULL\b", "island_name VARCHAR(128) NOT NULL"),
        (r"\bisland_name\s+TEXT\b", "island_name VARCHAR(128)"),
        (r"\bevent_type\s+TEXT\s+NOT\s+NULL\b", "event_type VARCHAR(64) NOT NULL"),
        (r"\bvillager_name\s+TEXT\s+NOT\s+NULL\b", "villager_name VARCHAR(128) NOT NULL"),
        (r"\bdestination\s+TEXT\s+NOT\s+NULL\b", "destination VARCHAR(255) NOT NULL"),
        (r"\borigin_island\s+TEXT\s+NOT\s+NULL\b", "origin_island VARCHAR(255) NOT NULL"),
        (r"\bign\s+TEXT\s+NOT\s+NULL\b", "ign VARCHAR(255) NOT NULL"),
        (r"\bname\s+TEXT\s+PRIMARY\s+KEY\b", "name VARCHAR(255) PRIMARY KEY"),
        (r"\bkey\s+TEXT\s+PRIMARY\s+KEY\b", "`key` VARCHAR(255) PRIMARY KEY"),
        (r"\bisland_id\s+TEXT\s+PRIMARY\s+KEY\b", "island_id VARCHAR(255) PRIMARY KEY"),
        (r"\bisland_clean\s+TEXT\s+NOT\s+NULL\b", "island_clean VARCHAR(255) NOT NULL"),
        (r"\bkind\s+TEXT\s+NOT\s+NULL\b", "kind VARCHAR(64) NOT NULL"),
        (r"\bchannel_id\s+TEXT\s+PRIMARY\s+KEY\b", "channel_id VARCHAR(64) PRIMARY KEY"),
        (r"\bchannel_id\s+TEXT\b", "channel_id VARCHAR(64)"),
        (r"\bfeature_id\s+TEXT\s+NOT\s+NULL\b", "feature_id VARCHAR(128) NOT NULL"),
        (r"\bfeature_id\s+TEXT\b", "feature_id VARCHAR(128)"),
        (r"\bisland_name\s+TEXT\s+PRIMARY\s+KEY\b", "island_name VARCHAR(128) PRIMARY KEY"),
    ]
    for pattern, replacement in replacements:
        sql = re.sub(pattern, replacement, sql, flags=re.I)
    if re.search(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+warnings\b", sql, re.I) and not re.search(r"\bid\b", sql, re.I):
        sql = re.sub(r"\(\s*", "(\n                id BIGINT PRIMARY KEY AUTO_INCREMENT,\n                ", sql, count=1)
    return sql


def _adapt_mysql_datetime_functions(sql: str) -> str:
    sql = re.sub(
        r"strftime\('%s','now','\+8 hours','start of day','-8 hours'\)",
        "UNIX_TIMESTAMP(DATE_SUB(DATE(UTC_TIMESTAMP() + INTERVAL 8 HOUR), INTERVAL 8 HOUR))",
        sql,
        flags=re.I,
    )
    sql = re.sub(
        r"strftime\('%s','now','-(\d+) days'\)",
        r"UNIX_TIMESTAMP(DATE_SUB(UTC_TIMESTAMP(), INTERVAL \1 DAY))",
        sql,
        flags=re.I,
    )
    sql = re.sub(
        r"DATE\(timestamp,\s*'unixepoch',\s*'\+8 hours'\)",
        # A string like SQLite's: a MySQL DATE comes back as datetime.date, which
        # jsonify renders as "Thu, 26 Nov 2026 00:00:00 GMT" (an invalid date to JS).
        "DATE_FORMAT(FROM_UNIXTIME(timestamp) + INTERVAL 8 HOUR, '%Y-%m-%d')",
        sql,
        flags=re.I,
    )
    sql = re.sub(
        r"datetime\(timestamp,\s*'unixepoch',\s*'\+8 hours'\)",
        "DATE_FORMAT(FROM_UNIXTIME(timestamp) + INTERVAL 8 HOUR, '%Y-%m-%d %H:%i:%s')",
        sql,
        flags=re.I,
    )
    sql = re.sub(
        r"CAST\(strftime\('%H',\s*timestamp,\s*'unixepoch',\s*'\+8 hours'\)\s+AS\s+INTEGER\)",
        "CAST(DATE_FORMAT(FROM_UNIXTIME(timestamp) + INTERVAL 8 HOUR, '%H') AS UNSIGNED)",
        sql,
        flags=re.I,
    )
    sql = re.sub(
        r"CAST\(strftime\('%w',\s*timestamp,\s*'unixepoch',\s*'\+8 hours'\)\s+AS\s+INTEGER\)",
        "(DAYOFWEEK(FROM_UNIXTIME(timestamp) + INTERVAL 8 HOUR) - 1)",
        sql,
        flags=re.I,
    )
    return sql


def _adapt_mysql_upsert(sql: str) -> str:
    marker = re.search(r"\s+ON\s+CONFLICT\s*\(([^)]+)\)\s+DO\s+UPDATE\s+SET\s+", sql, re.I)
    if not marker:
        return sql

    before = sql[: marker.start()]
    assignments = sql[marker.end():]
    assignments = re.sub(
        r"\bexcluded\.(`?)([A-Za-z_][A-Za-z0-9_]*)\1",
        lambda match: f"VALUES({match.group(1)}{match.group(2)}{match.group(1)})",
        assignments,
    )
    return f"{before} ON DUPLICATE KEY UPDATE {assignments}"


def _quote_settings_key(sql: str) -> str:
    if not re.search(r"\b(settings|control_panel_idempotency)\b", sql, re.I):
        return sql
    # `key` is reserved in MySQL. Only rewrite it after these keywords so PRIMARY KEY and
    # ON DUPLICATE KEY UPDATE (already produced by _adapt_mysql_upsert) are left alone.
    sql = re.sub(r"\b(SELECT|WHERE|AND|OR|ORDER\s+BY)\s+key\b", r"\1 `key`", sql, flags=re.I)
    sql = re.sub(r"\bWHERE\s+key\s*=", "WHERE `key` =", sql, flags=re.I)
    sql = re.sub(r"\bON\s+CONFLICT\s*\(\s*`?key`?\s*\)", "ON CONFLICT(`key`)", sql, flags=re.I)
    sql = re.sub(r"\(\s*key\s*,", "(`key`,", sql, flags=re.I)
    return sql
