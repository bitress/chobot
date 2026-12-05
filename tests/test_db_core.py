"""SQLAlchemy Core on the app's connection (Connection.run) and the upsert helpers."""

from unittest import mock

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import mysql

from utils import database, db_core, settings_store
from utils.config import Config
from utils.db_models import Setting, SiteVisitDaily, UserItem


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)
    yield
    database.get_engine.cache_clear()


def _value(key):
    with database.connect_db() as conn:
        return settings_store.get(conn, key)


def test_raw_sql_and_core_share_one_transaction(db):
    conn = database.connect_db()
    conn.execute("INSERT INTO settings (key, value) VALUES ('raw', '1')")
    settings_store.put(conn, "core", "2")
    assert conn.execute("SELECT value FROM settings WHERE key = 'core'").fetchone()[0] == "2"  # sees its own write
    conn.rollback()
    conn.close()
    assert _value("raw") is None and _value("core") is None

    with database.connect_db() as conn:   # commits on exit
        conn.execute("INSERT INTO settings (key, value) VALUES ('raw', '1')")
        settings_store.put(conn, "core", "2")
    assert (_value("raw"), _value("core")) == ("1", "2")


def test_rows_read_like_the_raw_cursor(db):
    with database.connect_db() as conn:
        settings_store.put(conn, "a", "x")
        row = conn.run(select(Setting.key, Setting.value)).fetchone()
    assert (row["key"], row[1], row.get("value"), row.get("missing", "-")) == ("a", "x", "x", "-")


def test_upsert_overwrites_or_applies_the_given_update(db):
    with database.connect_db() as conn:
        settings_store.put(conn, "k", "1")
        settings_store.put(conn, "k", "2")
        for _ in range(3):
            conn.run(db_core.upsert(SiteVisitDaily, {"day": "2026-12-05", "visits": 1}, key=["day"],
                                    update=lambda new: {"visits": SiteVisitDaily.visits + 1}))
        visits = conn.run(select(SiteVisitDaily.visits)).scalar()
    assert _value("k") == "2" and visits == 3


def test_insert_ignore_keeps_the_existing_row(db):
    row = {"user_id": "u", "list_name": "wishlist", "item_id": "i", "created_at": "first"}
    with database.connect_db() as conn:
        conn.run(db_core.insert_ignore(UserItem, row))
        conn.run(db_core.insert_ignore(UserItem, {**row, "created_at": "second"}))
        rows = conn.run(select(UserItem.created_at)).fetchall()
    assert [r[0] for r in rows] == ["first"]


def test_mysql_gets_its_own_upsert_syntax():
    with mock.patch.object(db_core, "get_backend", lambda: "mysql"):
        sql = str(db_core.upsert(Setting, {"key": "a", "value": "b"}, key=["key"]).compile(dialect=mysql.dialect()))
        ignore = str(db_core.insert_ignore(Setting, {"key": "a", "value": "b"}).compile(dialect=mysql.dialect()))
    assert "ON DUPLICATE KEY UPDATE value = VALUES(value)" in sql and "`key`" in sql
    assert ignore.startswith("INSERT IGNORE INTO settings")
