"""Tests run on MariaDB, like production.

The database is CHOBOT_TEST_DB (default "chobot_test") on the server configured in .env
(DB_HOST / DB_PORT / DB_USER / DB_PASSWORD). Its name must end in "_test": the suite drops
every table in it. It is built once per run with the real Alembic migration, and each test's
rows are removed after it.

Tests of the upgrade path (old table layouts) use `scratch_db`: an empty database of their own.
"""

from __future__ import annotations

import os

import pymysql
import pytest

from utils import database
from utils.config import Config

TEST_DB = os.getenv("CHOBOT_TEST_DB", "chobot_test")
SCRATCH_DB = f"{TEST_DB}_scratch"
if not TEST_DB.endswith("_test"):
    raise RuntimeError(f"CHOBOT_TEST_DB={TEST_DB!r}: the test database's name must end in _test")


def _use(name: str) -> None:
    """Point the app at database `name` on the configured MariaDB server."""
    Config.DB_BACKEND = "mysql"
    Config.DATABASE_URL = ""
    for attr in ("MYSQL_DATABASE", "DB_NAME", "MARIADB_DATABASE"):
        setattr(Config, attr, name)
    database.get_engine.cache_clear()
    database._schema_ready = False


def _server():
    return pymysql.connect(host=Config.MYSQL_HOST, port=Config.MYSQL_PORT, user=Config.MYSQL_USER,
                           password=Config.MYSQL_PASSWORD, autocommit=True, charset="utf8mb4")


def _recreate(name: str) -> None:
    assert name.endswith(("_test", "_test_scratch")), name
    con = _server()
    try:
        cur = con.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS `{name}`")
        cur.execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    finally:
        con.close()


def _tables_with_rows(cur, name: str) -> list[str]:
    cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = %s "
                "AND table_type = 'BASE TABLE' AND table_name <> 'alembic_version'", (name,))
    tables = [r[0] for r in cur.fetchall()]
    if not tables:
        return []
    cur.execute(" UNION ALL ".join(f"(SELECT '{t}' FROM `{name}`.`{t}` LIMIT 1)" for t in tables))
    return [r[0] for r in cur.fetchall()]


@pytest.fixture(scope="session", autouse=True)
def mariadb_schema():
    """Build the test database once with the migration, as a deploy would."""
    _recreate(TEST_DB)
    _use(TEST_DB)
    database.ensure_schema()
    with database.connect_db() as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    assert version, "the migration did not run on the test database"
    yield
    database.get_engine().dispose()
    con = _server()
    try:
        con.cursor().execute(f"DROP DATABASE IF EXISTS `{SCRATCH_DB}`")
    finally:
        con.close()


@pytest.fixture(autouse=True)
def clean_tables(mariadb_schema, tmp_path, monkeypatch):
    """Every test starts on the migrated schema with no rows; what it wrote is removed after.
    Backups go to the test's own folder and never to R2."""
    _use(TEST_DB)
    database._schema_ready = True
    monkeypatch.setattr(Config, "BACKUP_DIR", str(tmp_path / "backups"), raising=False)
    monkeypatch.setattr(Config, "R2_BACKUP_BUCKET", "", raising=False)
    from utils.ops_status import clear_maintenance_cache
    clear_maintenance_cache()   # a few seconds' cache must not carry one test's switches into the next
    yield
    clear_maintenance_cache()
    database.get_engine().dispose()
    con = _server()
    try:
        cur = con.cursor()
        dirty = _tables_with_rows(cur, TEST_DB)
        if dirty:
            cur.execute("SET FOREIGN_KEY_CHECKS = 0")
            for table in dirty:
                cur.execute(f"TRUNCATE TABLE `{TEST_DB}`.`{table}`")
            cur.execute("SET FOREIGN_KEY_CHECKS = 1")
    finally:
        con.close()


@pytest.fixture()
def scratch_db():
    """An empty database for tests that build an old layout and run the migration on it.
    Yields its name; the app points at it until the test ends."""
    _recreate(SCRATCH_DB)
    _use(SCRATCH_DB)
    yield SCRATCH_DB
    database.get_engine().dispose()
    _use(TEST_DB)
    database._schema_ready = True


def raw(sql: str, params=(), db: str | None = None):
    """Run raw SQL (pymysql %s placeholders) on the current test database; returns all rows."""
    con = pymysql.connect(host=Config.MYSQL_HOST, port=Config.MYSQL_PORT, user=Config.MYSQL_USER,
                          password=Config.MYSQL_PASSWORD, database=db or Config.MYSQL_DATABASE,
                          autocommit=True, charset="utf8mb4")
    try:
        cur = con.cursor()
        cur.execute(sql, params)
        return cur.fetchall()
    finally:
        con.close()
