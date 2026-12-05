"""Mod Console > Users > flight history (/api/control-panel/users/<uid>/flights)."""

import json

import pytest
from flask import Flask

from utils import database
from utils.config import Config

DISCORD = "712983261684432897"
WEB = "cp_usr_abc"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(Config, "DASHBOARD_SECRET", "s3cret", raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    from api import admin_users
    from utils.unified_auth import _ensure_unified_auth_tables

    conn = database.connect_db()
    _ensure_unified_auth_tables(conn)
    for col in ("logger_verdict VARCHAR(48)", "logger_detail TEXT"):
        try:
            conn.execute(f"ALTER TABLE island_visits ADD COLUMN {col}")
        except Exception:
            pass  # the schema already has it
    for uid, provider, pid in ((DISCORD, "discord", DISCORD), (WEB, "patreon", "999")):
        conn.execute("INSERT INTO unified_accounts VALUES (?, 'name', NULL, NULL, ?, 1, 1)", (uid, provider))
        conn.execute(
            "INSERT INTO user_provider_links (provider, provider_user_id, unified_user_id, created_at, updated_at) "
            "VALUES (?, ?, ?, 1, 1)", (provider, pid, uid))

    def visit(ign, dest, ts, user_id=None, status="authorised", detail=None):
        cur = conn.execute(
            "INSERT INTO island_visits (ign, origin_island, destination, user_id, authorized, timestamp, island_type, "
            "has_island_access, review_status, logger_detail) VALUES (?, 'Home', ?, ?, 1, ?, 'sub', 1, ?, ?)",
            (ign, dest, user_id, ts, status, json.dumps(detail) if detail else None))
        return cur.lastrowid

    ids = [visit("Bit", "KIWI", 100 + i, user_id=int(DISCORD), status="pending" if i == 4 else "authorised") for i in range(5)]
    visit("Bit", "MANGO", 200, user_id=int(DISCORD), status="actioned")
    visit("Bit", "KIWI", 300, user_id=None)  # same IGN, someone else: must not count
    visit("Webby", "PEACH", 400, detail={"member": {"id": WEB, "name": "Webby"}})
    conn.execute("INSERT INTO warnings (user_id, reason, timestamp, visit_id, action_type) VALUES (?, 'x', 1, ?, 'WARN')",
                 (int(DISCORD), ids[0]))
    conn.commit()
    conn.close()

    from api import control_panel

    admin = {"user_id": "1", "is_admin": True}
    monkeypatch.setattr(control_panel, "_get_current_user", lambda: admin)
    monkeypatch.setattr(admin_users, "_get_current_user", lambda: admin)
    app = Flask(__name__)
    app.register_blueprint(admin_users.admin_users_bp)
    yield app.test_client(), ids
    database.get_engine.cache_clear()


def test_discord_account_history_and_summary(client):
    c, ids = client
    data = c.get(f"/api/control-panel/users/{DISCORD}/flights").get_json()
    assert [f["destination"] for f in data["flights"]] == ["MANGO", "KIWI", "KIWI", "KIWI", "KIWI", "KIWI"]
    assert data["next_before"] is None
    s = data["summary"]
    assert s["total"] == 6 and (s["first_at"], s["last_at"]) == (100, 200)
    assert s["by_status"] == {"authorised": 4, "pending": 1, "actioned": 1}
    assert s["destinations"][0] == {"destination": "KIWI", "count": 5}
    assert s["igns"] == [{"ign": "Bit", "origin_island": "Home", "count": 6, "last_at": 200}]
    assert next(f for f in data["flights"] if f["id"] == ids[0])["actions"] == ["WARN"]


def test_paging_and_status_filter(client):
    c, _ = client
    p1 = c.get(f"/api/control-panel/users/{DISCORD}/flights?limit=4").get_json()
    assert len(p1["flights"]) == 4 and p1["next_before"] and p1["summary"]
    p2 = c.get(f"/api/control-panel/users/{DISCORD}/flights?limit=4&before={p1['next_before']}").get_json()
    assert len(p2["flights"]) == 2 and p2["next_before"] is None and p2["summary"] is None
    only = c.get(f"/api/control-panel/users/{DISCORD}/flights?status=pending").get_json()["flights"]
    assert [f["review_status"] for f in only] == ["pending"]
    assert c.get(f"/api/control-panel/users/{DISCORD}/flights?status=bogus").status_code == 400


def test_website_account_matches_logger_detail(client):
    c, _ = client
    data = c.get(f"/api/control-panel/users/{WEB}/flights").get_json()
    assert [f["ign"] for f in data["flights"]] == ["Webby"]


def test_unknown_account_is_404(client):
    c, _ = client
    assert c.get("/api/control-panel/users/nobody/flights").status_code == 404


# ---------------------------------------------------------------- moderation, sign-ins, notes

def _db():
    return database.connect_db()


def test_moderation_states_warnings_and_reveals(client):
    c, ids = client
    now = int(__import__("time").time())
    conn = _db()
    ins = ("INSERT INTO user_moderation_status (user_id, discord_id, action_type, reason, mod_id, created_at, expires_at, "
           "is_active, reverted_at, reverted_by) VALUES (?, ?, ?, ?, 'm', ?, ?, ?, ?, ?)")
    conn.execute(ins, (DISCORD, DISCORD, "timeout", "spam", now - 50, now + 3600, 1, None, None))
    conn.execute(ins, (DISCORD, DISCORD, "timeout", "old", now - 9000, now - 10, 1, None, None))
    conn.execute(ins, (DISCORD, DISCORD, "ban", "oops", now - 99999, None, 0, now - 5000, "mod_b"))
    conn.execute("INSERT INTO warnings (web_user_id, reason, timestamp, action_type) VALUES (?, 'web warn', 5, 'WARN')", (WEB,))
    # KIWI reveal at 100: they land at 100 (ids[0]); an unlinked "Bit" lands at 300, inside the 40-min window
    conn.execute("INSERT INTO dodo_reveal_messages (user_id, island_clean, message_url, created_at, source) VALUES (?, 'kiwi', 'u', 100, 'website')", (DISCORD,))
    conn.execute("INSERT INTO dodo_reveal_messages (user_id, island_clean, message_url, created_at, source) VALUES (?, 'peach', 'u', 390, 'discord')", (DISCORD,))
    conn.commit()
    conn.close()

    data = c.get(f"/api/control-panel/users/{DISCORD}/moderation").get_json()
    assert [r["state"] for r in data["restrictions"]] == ["active", "expired", "pardoned"]
    assert data["active_restriction"]["reason"] == "spam" and data["active_restriction"]["action_type"] == "TIMEOUT"
    assert [w["action_type"] for w in data["warnings"]] == ["WARN"] and data["warnings"][0]["flight"]["destination"] == "KIWI"
    assert data["reveal_total"] == 2
    peach, kiwi = data["reveals"]
    assert kiwi["flew"]["visit_id"] == ids[0] and kiwi["others_after"] == 1  # the unlinked "Bit" at 300
    assert peach["flew"] is None and peach["others_after"] == 1  # Webby landed at PEACH, not them

    web = c.get(f"/api/control-panel/users/{WEB}/moderation").get_json()
    assert [w["reason"] for w in web["warnings"]] == ["web warn"] and web["restrictions"] == []


def test_sign_ins_hide_ip_unless_owner(client, monkeypatch):
    c, _ = client
    conn = _db()
    # ISO created_at, as api/flask_api.py _record_website_login writes it. The first two rows are
    # from before the provider column (provider in account_name); the last is the current shape.
    for i, (provider, account, ua) in enumerate((
        (None, "", "Mozilla/5.0 (Windows NT 10.0) AppleWebKit Chrome/120 Safari/537"),
        (None, "patreon:bitty", "Mozilla/5.0 (iPhone; CPU iPhone OS 17) Version/17 Mobile Safari/604"),
        ("twitch", "bitty", "Mozilla/5.0 (Windows NT 10.0) Firefox/121"),
    )):
        conn.execute("INSERT INTO website_login_events (user_id, provider, roles, is_admin, is_mod, ip_address, "
                     "user_agent, account_name, created_at) VALUES (?, ?, '[]', 0, 0, ?, ?, ?, ?)",
                     (DISCORD, provider, f"10.0.0.{i}", ua, account, f"1970-01-01T00:16:4{i}Z"))
    conn.commit()
    conn.close()

    data = c.get(f"/api/control-panel/users/{DISCORD}/sign-ins").get_json()
    assert [(s["provider"], s["device"], s["at"]) for s in data["sign_ins"]] == [
        ("twitch", "Firefox on Windows", 1002), ("patreon", "Safari on iPhone", 1001),
        ("discord", "Chrome on Windows", 1000)]
    assert "ip_address" not in data["sign_ins"][0] and data["distinct_ips"] == 3 and not data["shows_ip"]

    from api import control_panel
    owner = {"user_id": DISCORD, "is_admin": True}
    monkeypatch.setattr(control_panel, "_get_current_user", lambda: owner)
    from api import admin_users
    monkeypatch.setattr(admin_users, "_get_current_user", lambda: owner)
    data = c.get(f"/api/control-panel/users/{DISCORD}/sign-ins").get_json()
    assert data["sign_ins"][0]["ip_address"] == "10.0.0.2" and data["shows_ip"]


def test_login_time_from_either_schema():
    from api.admin_users import _login_ts

    assert _login_ts({"logged_in_at": 1700000000}) == 1700000000
    assert _login_ts({"created_at": "2026-12-01T00:00:00Z"}) == 1796083200
    assert _login_ts({"created_at": "2026-12-01T00:00:00"}) == 1796083200
    assert _login_ts({}) == 0


def test_notes_add_list_and_delete(client, monkeypatch):
    c, _ = client
    assert c.post(f"/api/control-panel/users/{DISCORD}/notes", json={"body": "  "}).status_code == 400
    r = c.post(f"/api/control-panel/users/{DISCORD}/notes", json={"body": "shared account with X"})
    assert r.status_code == 201
    note = r.get_json()["notes"][0]
    assert note["body"] == "shared account with X" and note["author_id"] == "1"

    from api import admin_users, control_panel
    other = {"user_id": "2", "username": "other", "is_admin": True}
    monkeypatch.setattr(control_panel, "_get_current_user", lambda: other)
    monkeypatch.setattr(admin_users, "_get_current_user", lambda: other)
    assert c.delete(f"/api/control-panel/users/{DISCORD}/notes/{note['id']}").status_code == 403

    mine = {"user_id": "1", "username": "me", "is_admin": True}
    monkeypatch.setattr(control_panel, "_get_current_user", lambda: mine)
    monkeypatch.setattr(admin_users, "_get_current_user", lambda: mine)
    assert c.delete(f"/api/control-panel/users/{DISCORD}/notes/{note['id']}").status_code == 200
    assert c.get(f"/api/control-panel/users/{DISCORD}/notes").get_json()["notes"] == []
    conn = _db()
    actions = [r[0] for r in conn.execute("SELECT action FROM dashboard_audit_events ORDER BY id").fetchall()]
    conn.close()
    assert actions == ["ADMIN_USER_NOTE_ADD", "ADMIN_USER_NOTE_DELETE"]
