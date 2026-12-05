"""Database connections: SQLAlchemy engine, pooled connections and schema migrations.

Production runs MariaDB (DB_BACKEND=mysql); the test suite uses temporary SQLite files.
Queries are SQLAlchemy Core statements (tables in utils/db_models.py) run with
connect_db().run(...), so the same code compiles for either database.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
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
    """One pooled connection. Queries are SQLAlchemy Core statements, run with run(), which
    compiles them for the configured database (MariaDB in production).

    execute() passes raw SQL straight to the database driver in its own dialect and paramstyle,
    untranslated: for tests and one-off scripts only (tests/test_schema_single_source.py keeps it
    out of the app). Both share one transaction.
    """

    def __init__(self, sa_conn, dialect: str):
        self._sa = sa_conn
        self._conn = sa_conn.connection  # the pooled DBAPI connection under it
        self._dialect = dialect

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
        """Raw SQL for tests and scripts, sent as written (no translation between databases)."""
        cur = self._conn.cursor()
        cur.execute(sql, tuple(params or ()))
        return Cursor(cur)

    def run(self, statement, params: dict | list[dict] | None = None):
        """Execute a SQLAlchemy Core statement (select/insert/update/delete, or upsert())."""
        retries = 3
        while True:
            try:
                result = self._sa.execute(statement, params) if params is not None else self._sa.execute(statement)
                return CoreCursor(result)
            except Exception as e:
                if "database is locked" in str(e).lower() and retries > 1:
                    self.rollback()
                    retries -= 1
                    import time
                    time.sleep(0.15)
                    continue
                raise

    def commit(self):
        # SQLAlchemy only commits a transaction it began (run()); raw execute() writes go straight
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
