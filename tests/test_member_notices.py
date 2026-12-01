"""Moderation notices in the website bell (utils/member_notices.py) and the bell reading linked IDs."""

import pytest
from flask import Flask

from utils import database, member_notices, website_identity
from utils.config import Config
from utils.database import connect_db

DISCORD_ID = "123456789012345678"
ACCOUNT_ID = "cp_usr_abc"


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(Config, "DASHBOARD_SECRET", "s3cret", raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)
    conn = connect_db()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_in_app_notifications (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, "
        "title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT 'info', "
        "is_read INTEGER NOT NULL DEFAULT 0, timestamp INTEGER NOT NULL)"
    )
    conn.commit()
    conn.close()
    # No website accounts unless a test adds one
    accounts = {}
    monkeypatch.setattr(website_identity, "load_website_account", lambda uid: accounts.get(str(uid)))
    yield accounts
    database.get_engine.cache_clear()


def _rows():
    conn = connect_db()
    try:
        return [tuple(r) for r in conn.execute(
            "SELECT user_id, title, body, type, is_read FROM user_in_app_notifications ORDER BY timestamp, id").fetchall()]
    finally:
        conn.close()


def test_warning_without_website_account_goes_under_discord_id(db):
    assert member_notices.notify_action(DISCORD_ID, action="warn", reason="**Griefing** the island")
    [(uid, title, body, ntype, read)] = _rows()
    assert uid == DISCORD_ID and ntype == "moderation" and read == 0
    assert title == "You received an official warning"
    assert body == "Reason: Griefing the island"   # Discord markdown stripped


def test_warning_goes_under_the_website_account_when_there_is_one(db):
    db[DISCORD_ID] = {"user_id": ACCOUNT_ID}
    member_notices.notify_action(None, DISCORD_ID, action="R1", reason="Rule 1")
    assert _rows()[0][:2] == (ACCOUNT_ID, "You received an official warning")


def test_notes_flags_and_admits_are_not_sent(db):
    for action in ("NOTE", "FLAG", "ADMIT", "DISMISS"):
        assert member_notices.notify_action(DISCORD_ID, action=action, reason="x") is False
    assert _rows() == []


def test_notice_texts():
    import time
    title, body = member_notices.action_notice("timeout", "spam", expires_at=int(time.time()) + 6 * 3600)
    assert title == "Your island access is paused" and "for 6 hours" in body and body.endswith("Reason: spam")
    assert member_notices.action_notice("timeout", "spam", converted_from="kick")[0] == "You were removed from the island"
    assert member_notices.action_notice("timeout", "spam")[1] == "You can't fly to ChoPaeng islands for now. Reason: spam"
    assert member_notices.action_notice("KICK", "")[0] == "You were kicked from the Discord server"
    assert member_notices.action_notice("ban", None)[1].startswith("Reason: No reason given.")


def test_bell_reads_marks_and_clears_every_linked_id(db, monkeypatch):
    from api import flask_api
    from utils import unified_auth

    member_notices.notify_action(DISCORD_ID, action="warn", reason="before they had an account")
    db[DISCORD_ID] = {"user_id": ACCOUNT_ID}
    member_notices.notify_member(DISCORD_ID, title="Your timeout was lifted", ntype=member_notices.PARDON)
    member_notices.notify_member("someone_else", title="not yours")

    user = {"user_id": ACCOUNT_ID, "discord_id": DISCORD_ID}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: user)
    monkeypatch.setattr(unified_auth, "resolve_all_user_ids", lambda u: [ACCOUNT_ID, DISCORD_ID])
    c = flask_api.app.test_client()

    data = c.get("/api/user/notifications").get_json()
    assert [n["title"] for n in data["notifications"]] == ["Your timeout was lifted", "You received an official warning"]
    assert [n["type"] for n in data["notifications"]] == ["pardon", "moderation"]
    assert data["unreadCount"] == 2

    assert c.post("/api/user/notifications/read").status_code == 200
    assert c.get("/api/user/notifications").get_json()["unreadCount"] == 0

    assert c.delete("/api/user/notifications").status_code == 200
    assert c.get("/api/user/notifications").get_json()["notifications"] == []
    assert [r[1] for r in _rows()] == ["not yours"]   # other members untouched


@pytest.fixture()
def panel(db, monkeypatch):
    """The control panel blueprint with a mod signed in and Discord / XLog side effects stubbed out."""
    from api import control_panel as cp
    from utils import flight_discord, xlog_sync

    cp.init_control_panel_db()
    monkeypatch.setattr(cp, "_get_current_user",
                        lambda: {"user_id": "999", "discord_id": "999", "username": "modname", "is_admin": True})
    monkeypatch.setattr(cp, "require_mod_auth", lambda f: f, raising=False)
    monkeypatch.setattr(cp, "_sync_action_to_discord", lambda **_: None)
    monkeypatch.setattr(xlog_sync, "post_xlog_event_async", lambda *a, **k: None)
    monkeypatch.setattr(flight_discord, "warn_count", lambda *a, **k: 1, raising=False)
    # Removing Island Access opens a second connection, which waits on SQLite's write lock
    from utils import discord_membership
    monkeypatch.setattr(discord_membership, "revoke_sub_rules_acceptance", lambda *a, **k: True)
    monkeypatch.setattr(discord_membership, "snapshot_sub_rules_acceptance", lambda *a, **k: None, raising=False)
    app = Flask(__name__)
    app.register_blueprint(cp.control_panel_bp, url_prefix="/api/control-panel")
    return app.test_client(), cp


def test_website_warn_reaches_a_discord_members_bell(panel):
    client, cp = panel
    conn = connect_db()
    # Columns the flight logger adds at runtime
    for table, cols in {
        "island_visits": ("alert_channel_id", "alert_message_id", "handled_by", "handled_at", "investigating_by",
                          "investigating_at", "logger_detail", "user_id", "review_status"),
        "warnings": ("mod_name", "web_user_id", "acknowledged_at", "action_type", "visit_id"),
    }.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col in cols:
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
    cur = conn.execute(
        "INSERT INTO island_visits (ign, destination, origin_island, review_status, timestamp, "
        "authorized, island_type, has_island_access) VALUES ('Tom', 'Kilala', 'Nook', 'pending', 0, 0, 'sub', 0)"
    )
    visit_id = cur.lastrowid
    conn.commit()
    conn.close()

    r = client.post("/api/control-panel/action", json={
        "action": "warn", "visit_id": visit_id, "discord_id": DISCORD_ID, "reason": "Took the bells",
    }, headers={"Authorization": "Bearer s3cret", "X-User-ID": "999"})
    assert r.status_code == 200, r.get_json()
    [(uid, title, body, ntype, _read)] = _rows()
    assert (uid, title, ntype) == (DISCORD_ID, "You received an official warning", "moderation")
    assert body == "Reason: Took the bells"
