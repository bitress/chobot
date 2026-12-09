"""/api/auth/logout-all (sign out on every device) and /api/user/export (GDPR right of access)."""

import json
import time

import pytest
from sqlalchemy import insert, select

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


def test_sign_in_history_returns_only_the_members_last_ten_events(client):
    from utils.database import connect_db
    from utils.db_models import WebsiteLoginEvent

    conn = connect_db()
    try:
        for i in range(12):
            conn.run(insert(WebsiteLoginEvent).values(
                user_id=DISCORD, provider="discord", username=f"login-{i}",
                ip_address=f"192.0.2.{i}", user_agent=f"Browser/{i}",
                created_at=f"2026-12-01T00:{i:02d}:00Z", return_to="/private",
            ))
        conn.run(insert(WebsiteLoginEvent).values(
            user_id=OTHER, provider="twitch", username="someone-else",
            ip_address="198.51.100.1", user_agent="Other/1",
            created_at="2026-12-01T01:00:00Z",
        ))
        conn.commit()
    finally:
        conn.close()

    r = client.get("/api/user/sign-ins")
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    events = r.get_json()["sign_ins"]
    assert len(events) == 10
    assert events[0]["username"] == "login-11"
    assert events[-1]["username"] == "login-2"
    assert "user_id" not in events[0] and "return_to" not in events[0]


def test_account_deletion_clears_exported_data_but_keeps_moderation_and_revokes_sessions(client):
    from utils.auth_tokens import get_auth_user, make_auth_token
    from utils.database import connect_db
    from utils.db_models import UserModerationStatus, Warning

    _seed()
    conn = connect_db()
    try:
        conn.run(insert(Warning).values(
            user_id=int(DISCORD), web_user_id=DISCORD, reason="Keep ban history",
            timestamp=int(time.time()), action_type="WARN",
        ))
        conn.run(insert(UserModerationStatus).values(
            user_id=DISCORD, discord_id=DISCORD, action_type="BAN", reason="Keep sanction",
            mod_id="mod", created_at=int(time.time()), is_active=1,
        ))
        conn.commit()
    finally:
        conn.close()
    token = make_auth_token(dict(USER))

    assert client.post("/api/user/delete-account", json={"confirm": "no"}).status_code == 400
    r = client.post("/api/user/delete-account", json={"confirm": "DELETE"})
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    assert get_auth_user(token) is None

    conn = connect_db()
    try:
        from utils.db_models import OrderBotQueue, UserPublicPassport, UserSettings
        assert conn.run(select(UserPublicPassport.user_id).where(UserPublicPassport.user_id == DISCORD)).fetchone() is None
        assert conn.run(select(UserSettings.user_id).where(UserSettings.user_id == DISCORD)).fetchone() is None
        assert conn.run(select(OrderBotQueue.id).where(OrderBotQueue.user_id == DISCORD)).fetchone() is None
        assert conn.run(select(Warning.id).where(Warning.web_user_id == DISCORD)).fetchone() is not None
        assert conn.run(select(UserModerationStatus.id).where(UserModerationStatus.user_id == DISCORD)).fetchone() is not None
    finally:
        conn.close()


def test_account_deletion_waits_for_active_orders(client):
    from utils.database import connect_db
    from utils.db_core import upsert
    from utils.db_models import OrderBotQueue, UserSettings

    _seed()
    conn = connect_db()
    try:
        now = int(time.time())
        conn.run(upsert(OrderBotQueue, {
            "id": "ord_open", "user_id": DISCORD, "command": "Turnips",
            "status": "ready", "created_at": now, "updated_at": now,
        }, key=["id"]))
        conn.commit()
    finally:
        conn.close()

    r = client.post("/api/user/delete-account", json={"confirm": "DELETE"})
    assert r.status_code == 409
    conn = connect_db()
    try:
        assert conn.run(select(UserSettings.user_id).where(UserSettings.user_id == DISCORD)).fetchone() is not None
    finally:
        conn.close()
