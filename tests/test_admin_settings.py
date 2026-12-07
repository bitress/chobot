"""api/admin_settings.py against a throwaway SQLite database."""

import json

import pytest
from flask import Flask

from utils import database
from utils.config import Config
from utils.database import connect_db
from utils.dashboard_access import can_manage_settings

OWNER = "712983261684432897"
BASE = "/api/control-panel/settings"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DASHBOARD_SECRET", "s3cret", raising=False)

    from utils import settings_store
    with connect_db() as conn:
        settings_store.put(conn, "ad_provider", "adsense")
        settings_store.put(conn, "maintenance_mode", "false")

    from api import admin_settings as mod

    who = {"user": {"user_id": OWNER, "username": "bitress", "is_admin": True}}
    monkeypatch.setattr(mod, "_get_current_user", lambda: who["user"])

    app = Flask(__name__)
    app.register_blueprint(mod.admin_settings_bp)
    c = app.test_client()
    c.who = who
    c.mod = mod
    yield c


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
        from utils import settings_store
        return settings_store.get(conn, key)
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
    assert [s["key"] for s in data if s["is_set"]] == ["ad_provider", "maintenance_mode"]
    ad = data[0]
    assert ad["kind"] == "enum" and ad["known"] and "nitropay" in ad["choices"]
    assert ad["group"] == "Ads" and ad["default"] == "adsense" and "managed_in" not in ad


def test_list_shows_known_keys_that_are_not_set(client):
    data = {s["key"]: s for s in client.get(BASE).get_json()["settings"]}
    assert set(client.mod.KNOWN_SETTINGS) <= set(data)
    unset = data["autoreply_enabled"]
    assert unset["is_set"] is False and unset["value"] == "" and unset["default"] == "1"
    assert data["maintenance_mode"]["managed_in"] == "/dashboard/ops"
    assert [k for k in data] == sorted(data)


def test_list_groups_prefixed_keys_and_tells_who_changed_what(client):
    from utils import settings_store
    with connect_db() as conn:
        settings_store.put(conn, "chobait:123", '{"enabled": true}')
        settings_store.put(conn, "legacy_thing", "x")
    assert client.put(f"{BASE}/maintenance_mode", json={"value": "true"}).status_code == 200
    data = {s["key"]: s for s in client.get(BASE).get_json()["settings"]}
    assert (data["chobait:123"]["group"], data["chobait:123"]["display"], data["chobait:123"]["kind"]) == ("Discord bot", "json_object", "text")
    assert data["legacy_thing"]["group"] == "Other" and not data["legacy_thing"]["known"]
    assert data["maintenance_mode"]["updated_by"] == "bitress" and data["maintenance_mode"]["updated_at"] > 0
    assert "updated_at" not in data["ad_provider"]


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
    from sqlalchemy import select
    from sqlalchemy.dialects import mysql
    from utils.db_models import Setting

    sql = str(select(Setting.key, Setting.value).where(Setting.key.in_(["a", "b"]))
              .order_by(Setting.key).compile(dialect=mysql.dialect()))
    assert "`key`" in sql and " key " not in sql.replace("`key`", "")
