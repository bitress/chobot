"""api/admin_settings.py against a throwaway SQLite database."""

import json

import pytest
from flask import Flask

from utils import database
from utils.config import Config
from utils.database import _adapt_sql, connect_db
from utils.dashboard_access import can_manage_settings

OWNER = "712983261684432897"
BASE = "/api/control-panel/settings"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(Config, "DASHBOARD_SECRET", "s3cret", raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    conn = connect_db()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dashboard_audit_events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "actor_user_id TEXT, actor_name TEXT, action TEXT NOT NULL, target TEXT, details TEXT NOT NULL, "
        "ip_address TEXT, created_at INTEGER NOT NULL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", ("ad_provider", "adsense"))
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", ("maintenance_mode", "false"))
    conn.commit()
    conn.close()

    from api import admin_settings as mod

    who = {"user": {"user_id": OWNER, "username": "bitress", "is_admin": True}}
    monkeypatch.setattr(mod, "_get_current_user", lambda: who["user"])

    app = Flask(__name__)
    app.register_blueprint(mod.admin_settings_bp)
    c = app.test_client()
    c.who = who
    c.mod = mod
    yield c
    database.get_engine.cache_clear()


def _audit_rows():
    conn = connect_db()
    try:
        return [(r[0], r[1], json.loads(r[2])) for r in
                conn.execute("SELECT action, target, details FROM dashboard_audit_events ORDER BY id").fetchall()]
    finally:
        conn.close()


def _value(key):
    conn = connect_db()
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


# --- who gets in ------------------------------------------------------------

def test_can_manage_settings_owner_only():
    assert can_manage_settings({"user_id": OWNER})
    assert can_manage_settings({"user_id": "u_x", "connected_accounts": {"discord": {"id": OWNER}}})
    assert not can_manage_settings(None)
    assert not can_manage_settings({"user_id": "660198924946243609", "is_admin": True})
    assert not can_manage_settings({"user_id": OWNER, "discord_id": OWNER, "via_bot": True})


def test_anonymous_is_401(client):
    client.who["user"] = None
    assert client.get(BASE).status_code == 401


def test_other_admin_is_403(client):
    client.who["user"] = {"user_id": "660198924946243609", "username": "other", "is_admin": True}
    assert client.get(BASE).status_code == 403
    assert client.put(f"{BASE}/maintenance_mode", json={"value": "true"}).status_code == 403
    assert _value("maintenance_mode") == "false"


def test_bot_secret_is_refused_even_naming_the_owner(client, monkeypatch):
    from api.control_panel import _get_current_user as real
    monkeypatch.setattr(client.mod, "_get_current_user", real)
    auth = {"Authorization": "Bearer s3cret"}
    assert client.get(BASE, headers=auth).status_code == 401
    assert client.get(BASE, headers={**auth, "X-User-ID": OWNER}).status_code == 403


# --- reading and writing -----------------------------------------------------

def test_list(client):
    data = client.get(BASE).get_json()["settings"]
    assert [s["key"] for s in data] == ["ad_provider", "maintenance_mode"]
    ad = data[0]
    assert ad["kind"] == "enum" and ad["known"] and "nitropay" in ad["choices"]


def test_update_known_bool_normalises(client):
    r = client.put(f"{BASE}/maintenance_mode", json={"value": True, "expected": "false"})
    assert r.status_code == 200 and r.get_json()["setting"]["value"] == "true"
    assert _value("maintenance_mode") == "true"
    assert _audit_rows() == [("SETTING_UPDATE", "setting:maintenance_mode", {"old": "false", "new": "true"})]


def test_create_unknown_key(client):
    r = client.put(f"{BASE}/my_flag", json={"value": "hello", "expected": None})
    assert r.status_code == 201
    assert _value("my_flag") == "hello"
    assert _audit_rows()[0][0] == "SETTING_CREATE"
    # creating again with expected=None is a conflict
    assert client.put(f"{BASE}/my_flag", json={"value": "x", "expected": None}).status_code == 409


@pytest.mark.parametrize("key,value", [
    ("ad_provider", "foo"),
    ("maintenance_islands", "[1, 2]"),
    ("maintenance_islands", "{not json"),
    ("maintenance_mode", "maybe"),
    ("feature_announcements_seeded", "abc"),
    ("maintenance_message", "x" * 501),
])
def test_typed_validation(client, key, value):
    r = client.put(f"{BASE}/{key}", json={"value": value})
    assert r.status_code == 400 and r.get_json()["field"] == "value"


def test_json_object_is_reserialised(client):
    r = client.put(f"{BASE}/maintenance_islands", json={"value": '{ "a" :  {"queue_paused": true} }'})
    assert r.status_code == 201
    assert json.loads(_value("maintenance_islands")) == {"a": {"queue_paused": True}}


def test_bad_key(client):
    assert client.put(f"{BASE}/Bad Key", json={"value": "1"}).status_code == 400


def test_stale_expected_is_409(client):
    r = client.put(f"{BASE}/ad_provider", json={"value": "none", "expected": "nitropay"})
    assert r.status_code == 409 and r.get_json()["current"] == "adsense"
    assert _value("ad_provider") == "adsense"


def test_delete_needs_confirm(client):
    assert client.delete(f"{BASE}/ad_provider", json={"confirm": "nope"}).status_code == 400
    assert _value("ad_provider") == "adsense"
    assert client.delete(f"{BASE}/ad_provider", json={"confirm": "ad_provider"}).status_code == 200
    assert _value("ad_provider") is None
    assert _audit_rows()[-1] == ("SETTING_DELETE", "setting:ad_provider", {"old": "adsense"})
    assert client.delete(f"{BASE}/ad_provider", json={"confirm": "ad_provider"}).status_code == 404


# --- MySQL dialect ------------------------------------------------------------

def test_mysql_quotes_reserved_key_column():
    sql, _ = _adapt_sql("SELECT key, value FROM settings WHERE key IN (?, ?)", (), "mysql")
    assert sql == "SELECT `key`, value FROM settings WHERE `key` IN (%s, %s)"
    sql, _ = _adapt_sql('SELECT "key", value FROM settings ORDER BY "key"', (), "mysql")
    assert sql == "SELECT `key`, value FROM settings ORDER BY `key`"
    sql, _ = _adapt_sql(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (), "mysql")
    assert sql == "INSERT INTO settings (`key`, value) VALUES (%s, %s) ON DUPLICATE KEY UPDATE value=VALUES(value)"
    sql, _ = _adapt_sql("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)", (), "mysql")
    assert "PRIMARY KEY" in sql and "`key`" in sql
