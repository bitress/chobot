"""/api/auth/logout-all (sign out on every device) and /api/user/export (GDPR right of access)."""

import json
import time

import pytest

DISCORD = "423456789012345678"
OTHER = "523456789012345678"
USER = {"user_id": DISCORD, "discord_id": DISCORD, "username": "bitress", "email": "me@example.test",
        "provider": "discord", "roles": ["Member"], "is_admin": False}


@pytest.fixture()
def client(monkeypatch):
    from api import flask_api
    who = {"user": dict(USER)}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: who["user"])
    monkeypatch.setattr(flask_api, "_export_hits", {})
    c = flask_api.app.test_client()
    c.who = who
    return c


def _seed():
    from utils.database import connect_db
    from utils.db_core import upsert
    from utils.db_models import OrderBotQueue, UserPublicPassport, UserSettings
    now = int(time.time())
    conn = connect_db()
    try:
        conn.run(upsert(UserPublicPassport, {"user_id": DISCORD, "username": "bitress", "is_public": 1,
                                             "favourite_villagers": '["Raymond"]', "updated_at": "2026-12-01"},
                        key=["user_id"]))
        for oid, uid in (("ord_mine", DISCORD), ("ord_theirs", OTHER)):
            conn.run(upsert(OrderBotQueue, {"id": oid, "user_id": uid, "command": "Gold nugget 30",
                                            "status": "completed", "created_at": now, "updated_at": now,
                                            "guest_token_hash": "f" * 64}, key=["id"]))
        conn.run(upsert(UserSettings, {"user_id": DISCORD, "hide_presence": 1, "updated_at": now}, key=["user_id"]))
        conn.commit()
    finally:
        conn.close()


def test_logout_all_revokes_every_session_of_the_account_only(client):
    from utils.auth_tokens import get_auth_user, make_auth_token
    mine = [make_auth_token(dict(USER)) for _ in range(2)]
    theirs = make_auth_token({"user_id": OTHER, "discord_id": OTHER, "username": "someone"})

    r = client.post("/api/auth/logout-all")
    assert r.status_code == 200 and r.get_json()["sessions"] >= 2
    assert all(get_auth_user(t) is None for t in mine)
    assert get_auth_user(theirs) is not None


def test_logout_all_and_export_need_a_signed_in_member(client):
    client.who["user"] = None
    assert client.post("/api/auth/logout-all").status_code == 401
    assert client.get("/api/user/export").status_code == 401
    client.who["user"] = {**USER, "_internal_secret_auth": True}
    assert client.get("/api/user/export").status_code == 401


def test_export_holds_the_members_data_and_no_secrets(client):
    _seed()
    r = client.get("/api/user/export")
    assert r.status_code == 200
    assert "attachment" in r.headers["Content-Disposition"]
    assert r.headers["Cache-Control"] == "no-store"
    data = r.get_json()

    assert data["account"]["email"] == "me@example.test"
    assert data["passport"][0]["username"] == "bitress"
    assert data["passport"][0]["favourite_villagers"] == ["Raymond"]
    assert [o["id"] for o in data["orders"]] == ["ord_mine"]
    assert data["settings"][0]["hide_presence"] == 1
    assert data["entitlements"]["roles"] == ["Member"]

    text = json.dumps(data)
    assert "guest_token_hash" not in text and "token_hash" not in text and OTHER not in text


def test_export_is_rate_limited(client):
    for _ in range(3):
        assert client.get("/api/user/export").status_code == 200
    r = client.get("/api/user/export")
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
