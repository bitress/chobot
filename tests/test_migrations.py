"""Alembic migrations (migrations/versions) on MariaDB: new databases, older layouts, and model drift.

Each test starts from an empty scratch database (tests/conftest.py `scratch_db`).
"""

import json

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from conftest import raw
from utils import database
from utils.db_models import Base


@pytest.fixture()
def db(scratch_db):
    yield scratch_db


def _columns(table):
    return {r[0] for r in raw(f"SHOW COLUMNS FROM `{table}`")}


def _nullable(table, column):
    return {r[0]: r[2] for r in raw(f"SHOW COLUMNS FROM `{table}`")}[column] == "YES"


def _tables():
    return {r[0] for r in raw("SHOW TABLES")}


def _indexes(table):
    return {r[2] for r in raw(f"SHOW INDEX FROM `{table}`")} - {"PRIMARY"}


def test_new_database_matches_the_models(db):
    database.upgrade_schema()
    assert _tables() == set(Base.metadata.tables) | {"alembic_version"}
    assert raw("SELECT version_num FROM alembic_version") == (("0001",),)


def test_models_and_migrations_agree(db):
    """A model change without a migration fails here: run `alembic revision --autogenerate -m ...`."""
    database.upgrade_schema()
    with database.get_engine().connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
    assert diff == []


def test_running_again_changes_nothing(db):
    database.upgrade_schema()
    before = {t: (_columns(t), _indexes(t)) for t in _tables()}
    database.upgrade_schema()
    assert {t: (_columns(t), _indexes(t)) for t in _tables()} == before


def test_an_older_database_is_brought_up_to_date(db):
    # Layouts written by earlier releases, before Alembic
    raw("CREATE TABLE islands (id VARCHAR(255) PRIMARY KEY, name VARCHAR(255) NOT NULL, type TEXT NOT NULL DEFAULT '', "
        "items TEXT NOT NULL DEFAULT '[]', theme TEXT NOT NULL DEFAULT 'teal', cat TEXT NOT NULL DEFAULT "
        "'public', description TEXT NOT NULL DEFAULT '', seasonal TEXT NOT NULL DEFAULT '', status VARCHAR(32) "
        "NOT NULL DEFAULT 'OFFLINE', visitors INTEGER NOT NULL DEFAULT 0, dodo_code TEXT, map_url TEXT, "
        "updated_at TEXT)")
    raw("INSERT INTO islands (id, name) VALUES ('kilig', 'KILIG')")
    raw("CREATE TABLE island_bot_status (island_id VARCHAR(255) PRIMARY KEY, island_name TEXT, is_online INTEGER)")
    raw("CREATE TABLE island_metadata (name VARCHAR(255) PRIMARY KEY, notes TEXT)")
    raw("INSERT INTO island_metadata VALUES ('KILIG', 'keep me')")
    raw("CREATE TABLE auth_tokens (token_hash VARCHAR(64) PRIMARY KEY, user_json TEXT NOT NULL, "
        "expires_at INTEGER NOT NULL, created_at INTEGER NOT NULL)")
    raw("INSERT INTO auth_tokens VALUES ('h1', %s, 9, 1)", (json.dumps({"user_id": "333"}),))
    raw("INSERT INTO auth_tokens VALUES ('h2', '{}', 9, 1)")
    raw("CREATE TABLE user_waves (id VARCHAR(64) PRIMARY KEY, from_username VARCHAR(255) NOT NULL, "
        "created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL)")
    raw("CREATE TABLE island_visits (id INTEGER AUTO_INCREMENT PRIMARY KEY, ign VARCHAR(255) NOT NULL, "
        "origin_island VARCHAR(255) NOT NULL, destination VARCHAR(255) NOT NULL, user_id BIGINT, guild_id BIGINT, "
        "authorized INTEGER NOT NULL DEFAULT 0, timestamp INTEGER NOT NULL)")
    raw("INSERT INTO island_visits (ign, origin_island, destination, authorized, timestamp) "
        "VALUES ('Tom', 'Nook', 'Kilig', 1, 5)")
    raw("CREATE TABLE website_login_events (id BIGINT AUTO_INCREMENT PRIMARY KEY, user_id VARCHAR(64) "
        "NOT NULL, account_name VARCHAR(255), roles TEXT NOT NULL, role_count INTEGER NOT NULL, "
        "is_admin INTEGER NOT NULL, is_mod INTEGER NOT NULL, created_at VARCHAR(40) NOT NULL)")

    database.upgrade_schema()

    tables = _tables()
    assert set(Base.metadata.tables) <= tables
    assert "island_bot_status" not in tables
    assert "island_metadata" not in tables and raw("SELECT notes FROM island_metadata_legacy") == (("keep me",),)
    assert not _columns("islands") & {"status", "visitors", "dodo_code"}
    assert {"required_roles", "channel_id", "display_name", "is_visible"} <= _columns("islands")
    assert raw("SELECT id, required_roles, is_visible FROM islands") == (("kilig", "[]", 1),)
    # Sessions saved before auth_tokens.user_id: filled in from the payload where it has one
    assert dict(raw("SELECT token_hash, user_id FROM auth_tokens")) == {"h1": "333", "h2": None}
    assert "from_username" not in _columns("user_waves")
    assert {"review_status", "logger_verdict", "investigating_at"} <= _columns("island_visits")
    # Added with its 'pending' default, as the old startup code did; 'pending' is never rewritten
    assert raw("SELECT review_status FROM island_visits") == (("pending",),)
    # MariaDB keeps the derived role_count but makes it nullable, so new sign-ins can leave it out
    assert _nullable("website_login_events", "role_count")
    assert "provider" in _columns("website_login_events")


def test_existing_tables_only_get_the_indexes_the_old_startup_code_made(db):
    # warnings existed long before its model indexes; only the one the old startup code created is added
    raw("CREATE TABLE warnings (id BIGINT AUTO_INCREMENT PRIMARY KEY, user_id BIGINT, guild_id BIGINT, "
        "reason TEXT, mod_id BIGINT, timestamp BIGINT)")
    database.upgrade_schema()
    assert _indexes("warnings") == {"ix_warnings_web_user_id"}


def test_an_index_under_an_older_name_is_not_duplicated(db):
    raw("CREATE TABLE user_favorite_islands (user_id VARCHAR(64) NOT NULL, island_id VARCHAR(64) NOT NULL, "
        "created_at VARCHAR(64) NOT NULL, PRIMARY KEY (user_id, island_id))")
    raw("CREATE INDEX ix_user_fav_islands ON user_favorite_islands (user_id)")
    database.upgrade_schema()
    assert "ix_user_fav_islands_user_id" not in _indexes("user_favorite_islands")


def test_a_failed_migration_does_not_stop_the_app(db, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("no ALTER privilege")

    monkeypatch.setattr(database, "upgrade_schema", boom)
    database.ensure_schema()          # logged, not raised
    assert database._schema_ready
