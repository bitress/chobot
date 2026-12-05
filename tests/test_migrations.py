"""Alembic migrations (migrations/versions): new databases, older layouts, and model drift."""

import json
import sqlite3

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from utils import database
from utils.config import Config
from utils.db_models import Base


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(path), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)
    yield path
    database.get_engine.cache_clear()


def _sql(path, sql, params=()):
    con = sqlite3.connect(path)
    try:
        rows = con.execute(sql, params).fetchall()
        con.commit()
        return rows
    finally:
        con.close()


def _columns(path, table):
    return {r[1] for r in _sql(path, f"PRAGMA table_info({table})")}


def _tables(path):
    return {r[0] for r in _sql(path, "SELECT name FROM sqlite_master WHERE type='table'")}


def _indexes(path, table):
    return {r[1] for r in _sql(path, f"PRAGMA index_list({table})")}


def test_new_database_matches_the_models(db_path):
    database.upgrade_schema()
    assert _tables(db_path) == set(Base.metadata.tables) | {"alembic_version"}
    assert _sql(db_path, "SELECT version_num FROM alembic_version") == [("0001",)]


def test_models_and_migrations_agree(db_path):
    """A model change without a migration fails here: run `alembic revision --autogenerate -m ...`."""
    database.upgrade_schema()
    with database.get_engine().connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
    assert diff == []


def test_running_again_changes_nothing(db_path):
    database.upgrade_schema()
    before = {t: (_columns(db_path, t), _indexes(db_path, t)) for t in _tables(db_path)}
    database.upgrade_schema()
    assert {t: (_columns(db_path, t), _indexes(db_path, t)) for t in _tables(db_path)} == before


def test_an_older_database_is_brought_up_to_date(db_path):
    # Layouts written by earlier releases, before Alembic
    _sql(db_path, "CREATE TABLE islands (id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL DEFAULT '', "
                  "items TEXT NOT NULL DEFAULT '[]', theme TEXT NOT NULL DEFAULT 'teal', cat TEXT NOT NULL DEFAULT "
                  "'public', description TEXT NOT NULL DEFAULT '', seasonal TEXT NOT NULL DEFAULT '', status TEXT "
                  "NOT NULL DEFAULT 'OFFLINE', visitors INTEGER NOT NULL DEFAULT 0, dodo_code TEXT, map_url TEXT, "
                  "updated_at TEXT)")
    _sql(db_path, "INSERT INTO islands (id, name) VALUES ('kilig', 'KILIG')")
    _sql(db_path, "CREATE TABLE island_bot_status (island_id TEXT PRIMARY KEY, island_name TEXT, is_online INTEGER)")
    _sql(db_path, "CREATE TABLE island_metadata (name TEXT PRIMARY KEY, notes TEXT)")
    _sql(db_path, "INSERT INTO island_metadata VALUES ('KILIG', 'keep me')")
    _sql(db_path, "CREATE TABLE auth_tokens (token_hash VARCHAR(64) PRIMARY KEY, user_json TEXT NOT NULL, "
                  "expires_at INTEGER NOT NULL, created_at INTEGER NOT NULL)")
    _sql(db_path, "INSERT INTO auth_tokens VALUES ('h1', ?, 9, 1)", (json.dumps({"user_id": "333"}),))
    _sql(db_path, "INSERT INTO auth_tokens VALUES ('h2', '{}', 9, 1)")
    _sql(db_path, "CREATE TABLE user_waves (id VARCHAR(64) PRIMARY KEY, from_username VARCHAR(255) NOT NULL, "
                  "created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL)")
    _sql(db_path, "CREATE TABLE island_visits (id INTEGER PRIMARY KEY AUTOINCREMENT, ign TEXT NOT NULL, "
                  "origin_island TEXT NOT NULL, destination TEXT NOT NULL, user_id INTEGER, guild_id INTEGER, "
                  "authorized INTEGER NOT NULL DEFAULT 0, timestamp INTEGER NOT NULL)")
    _sql(db_path, "INSERT INTO island_visits (ign, origin_island, destination, authorized, timestamp) "
                  "VALUES ('Tom', 'Nook', 'Kilig', 1, 5)")
    _sql(db_path, "CREATE TABLE website_login_events (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id VARCHAR(64) "
                  "NOT NULL, account_name VARCHAR(255), roles TEXT NOT NULL, role_count INTEGER NOT NULL, "
                  "is_admin INTEGER NOT NULL, is_mod INTEGER NOT NULL, created_at VARCHAR(40) NOT NULL)")

    database.upgrade_schema()

    tables = _tables(db_path)
    assert set(Base.metadata.tables) <= tables
    assert "island_bot_status" not in tables
    assert "island_metadata" not in tables and _sql(db_path, "SELECT notes FROM island_metadata_legacy") == [("keep me",)]
    assert not _columns(db_path, "islands") & {"status", "visitors", "dodo_code"}
    assert {"required_roles", "channel_id", "display_name", "is_visible"} <= _columns(db_path, "islands")
    assert _sql(db_path, "SELECT id, required_roles, is_visible FROM islands") == [("kilig", "[]", 1)]
    # Sessions saved before auth_tokens.user_id: filled in from the payload where it has one
    assert dict(_sql(db_path, "SELECT token_hash, user_id FROM auth_tokens")) == {"h1": "333", "h2": None}
    assert "from_username" not in _columns(db_path, "user_waves")
    assert {"review_status", "logger_verdict", "investigating_at"} <= _columns(db_path, "island_visits")
    # Added with its 'pending' default, as the old startup code did; 'pending' is never rewritten
    assert _sql(db_path, "SELECT review_status FROM island_visits") == [("pending",)]
    assert "role_count" not in _columns(db_path, "website_login_events")
    assert "provider" in _columns(db_path, "website_login_events")


def test_existing_tables_only_get_the_indexes_the_old_startup_code_made(db_path):
    # warnings existed long before its model indexes; only the one the old startup code created is added
    _sql(db_path, "CREATE TABLE warnings (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, guild_id INTEGER, "
                  "reason TEXT, mod_id INTEGER, timestamp INTEGER)")
    database.upgrade_schema()
    assert _indexes(db_path, "warnings") == {"ix_warnings_web_user_id"}


def test_an_index_under_an_older_name_is_not_duplicated(db_path):
    _sql(db_path, "CREATE TABLE user_favorite_islands (user_id TEXT NOT NULL, island_id TEXT NOT NULL, "
                  "created_at TEXT NOT NULL, PRIMARY KEY (user_id, island_id))")
    _sql(db_path, "CREATE INDEX ix_user_fav_islands ON user_favorite_islands (user_id)")
    database.upgrade_schema()
    assert "ix_user_fav_islands_user_id" not in _indexes(db_path, "user_favorite_islands")


def test_a_failed_migration_does_not_stop_the_app(db_path, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("no ALTER privilege")

    monkeypatch.setattr(database, "upgrade_schema", boom)
    database.ensure_schema()          # logged, not raised
    assert database._schema_ready
