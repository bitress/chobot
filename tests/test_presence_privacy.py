"""Who's online opt-out: /api/user/privacy and how a hidden member's heartbeat is recorded."""

import pytest

from utils import database
from utils.config import Config
from utils.database import connect_db

USER = {"user_id": "123456789012345678", "discord_id": "123456789012345678", "username": "bitress",
        "nickname": "Bitress", "avatar": "https://cdn.example/a.png", "is_admin": True}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    from api import flask_api
    who = {"user": USER}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: who["user"])
    flask_api._privacy_cache.clear()
    c = flask_api.app.test_client()
    c.who = who
    yield c
    flask_api._privacy_cache.clear()
    database.get_engine.cache_clear()


def _presence_rows():
    conn = connect_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT session_id, user_id, username, display_name, avatar_url, is_guest, role FROM user_online_presence"
        ).fetchall()]
    finally:
        conn.close()


def _beat(client):
    sid = f"usr_{USER['user_id']}"
    r = client.post("/api/presence/heartbeat", json={"sessionId": sid, "path": "/islands", "ign": "Tom",
                                                    "islandName": "Nook"}, headers={"x-session-id": sid})
    assert r.status_code == 200, r.get_json()


def test_default_is_visible_and_needs_sign_in(client):
    assert client.get("/api/user/privacy").get_json() == {"ok": True, "hide_presence": False}
    client.who["user"] = None
    assert client.get("/api/user/privacy").status_code == 401
    assert client.put("/api/user/privacy", json={"hide_presence": True}).status_code == 401


def test_put_validates(client):
    assert client.put("/api/user/privacy", data="hide_presence=1",
                      content_type="application/x-www-form-urlencoded").status_code == 415
    assert client.put("/api/user/privacy", json={"hide_presence": "yes"}).status_code == 400


def test_hidden_member_is_an_anonymous_resident(client):
    _beat(client)
    [row] = _presence_rows()
    assert row["user_id"] == USER["user_id"] and row["display_name"] == "Bitress"

    r = client.put("/api/user/privacy", json={"hide_presence": True})
    assert r.get_json() == {"ok": True, "hide_presence": True}
    assert _presence_rows() == []   # taken off the roster straight away

    _beat(client)
    [row] = _presence_rows()
    assert row["user_id"] is None and row["is_guest"] == 1 and row["role"] == "resident"
    assert row["username"].startswith("Resident #") and row["display_name"] == row["username"]
    assert USER["user_id"][-4:] not in row["username"]   # not derived from their account ID
    assert "example" not in (row["avatar_url"] or "")
    assert client.get("/api/user/privacy").get_json()["hide_presence"] is True

    online = client.get("/api/presence/online").get_json()
    assert "bitress" not in str(online).lower()

    # Turning it back on shows them again on the next beat
    client.put("/api/user/privacy", json={"hide_presence": False})
    _beat(client)
    [row] = _presence_rows()
    assert row["user_id"] == USER["user_id"] and row["is_guest"] == 0
