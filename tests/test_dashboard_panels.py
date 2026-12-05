"""Mod Console panels: island health, audit log, incident workflow, drop-log timestamps."""

import time
from datetime import datetime

import pytest
from flask import Flask

from utils import database
from utils.config import Config

OWNER = {"user_id": "712983261684432897", "username": "bitress", "is_admin": True}
ADMIN = {"user_id": "660198924946243609", "username": "other", "is_admin": True}
FULL_MOD = {"user_id": "111", "username": "mod", "is_admin": False, "dashboard_access": "full"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(Config, "DASHBOARD_SECRET", "s3cret", raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    from api import dashboard as dash
    from utils import dashboard_access

    dash.init_dashboard_db()
    who = {"user": OWNER}
    monkeypatch.setattr(dash, "_dashboard_bearer_user", lambda: who["user"])
    monkeypatch.setattr(dashboard_access, "dashboard_access",
                        lambda user: "full" if user else None)

    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(dash.dashboard, url_prefix="/dashboard")
    c = app.test_client()
    c.who, c.dash = who, dash
    yield c
    database.get_engine.cache_clear()


# ---------------------------------------------------------------- island health

def _island(**over):
    base = {"id": "alpha", "name": "ALPHA", "display_name": "Alpha", "cat": "public", "is_visible": True,
            "status": "ONLINE", "dodo_code": "ABCDE", "visitors": 2, "latency_ms": 120,
            "discord_bot_online": True, "last_updated": time.time(), "notice": None}
    base.update(over)
    return base


def _health(client, monkeypatch, islands, telemetry=None):
    monkeypatch.setattr(client.dash, "_dashboard_islands_with_telemetry", lambda: (islands, telemetry or {}))
    r = client.get("/dashboard/api/island-health")
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def test_healthy_island_has_no_warnings(client, monkeypatch):
    data = _health(client, monkeypatch, [_island()])
    assert data["problem_count"] == 0
    assert data["islands"][0]["tone"] == "ok" and data["islands"][0]["warnings"] == []


def test_offline_with_notice_is_not_flagged_but_plain_offline_is(client, monkeypatch):
    data = _health(client, monkeypatch, [
        _island(id="a", name="A", status="OFFLINE", dodo_code=None, notice={"label": "Updating"}),
        _island(id="b", name="B", status="OFFLINE", dodo_code=None),
    ])
    by_id = {i["id"]: i for i in data["islands"]}
    assert by_id["a"]["warnings"] == []
    assert [w["code"] for w in by_id["b"]["warnings"]] == ["offline"]
    assert data["islands"][0]["id"] == "b"  # worst first
    assert data["bad_count"] == 1


def test_degraded_signals(client, monkeypatch):
    stale = time.time() - 600
    data = _health(client, monkeypatch,
                   [_island(dodo_code=None, latency_ms=2000, discord_bot_online=False, last_updated=stale)],
                   {"alpha": {"consecutive_errors": 4, "queue_count": 9}})
    codes = {w["code"]: w["tone"] for w in data["islands"][0]["warnings"]}
    assert codes == {"connection_errors": "bad", "no_dodo": "warn", "high_latency": "warn",
                     "long_queue": "warn", "bot_offline": "warn", "stale_telemetry": "warn"}


def test_hidden_islands_do_not_count(client, monkeypatch):
    data = _health(client, monkeypatch, [_island(status="OFFLINE", is_visible=False)])
    assert data["problem_count"] == 0 and data["islands"][0]["tone"] == "bad"


# ---------------------------------------------------------------- audit log

def _seed_audit(dash, n=5):
    db = dash.get_db()
    for i in range(n):
        db.execute(
            "INSERT INTO dashboard_audit_events (actor_user_id, actor_name, action, target, details, ip_address, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (str(i % 2), f"mod_{i % 2}", "island_reset" if i % 2 else "SETTING_SAVE", f"T{i}", '{"k": "v%d"}' % i, "1.2.3.4", 1000 + i),
        )
    db.commit()
    db.close()


def test_audit_is_admin_only(client):
    _seed_audit(client.dash)
    client.who["user"] = FULL_MOD
    assert client.get("/dashboard/api/audit-events").status_code == 403
    client.who["user"] = None
    assert client.get("/dashboard/api/audit-events").status_code in (401, 403)


def test_audit_ip_only_for_owner(client):
    _seed_audit(client.dash)
    owner = client.get("/dashboard/api/audit-events").get_json()
    assert owner["entries"][0]["ip_address"] == "1.2.3.4"
    client.who["user"] = ADMIN
    admin = client.get("/dashboard/api/audit-events").get_json()
    assert "ip_address" not in admin["entries"][0]
    assert admin["entries"][0]["details"] == {"k": "v4"}


def test_audit_filters_and_paging(client):
    _seed_audit(client.dash, n=5)
    data = client.get("/dashboard/api/audit-events?action=island_reset").get_json()
    assert {e["action"] for e in data["entries"]} == {"island_reset"} and len(data["entries"]) == 2
    assert {a["action"]: a["count"] for a in data["actions"]} == {"SETTING_SAVE": 3, "island_reset": 2}

    assert [e["target"] for e in client.get("/dashboard/api/audit-events?q=v3").get_json()["entries"]] == ["T3"]
    assert len(client.get("/dashboard/api/audit-events?actor=mod_1").get_json()["entries"]) == 2

    page1 = client.get("/dashboard/api/audit-events?limit=3").get_json()
    assert [e["target"] for e in page1["entries"]] == ["T4", "T3", "T2"] and page1["next_before"]
    page2 = client.get(f"/dashboard/api/audit-events?limit=3&before={page1['next_before']}").get_json()
    assert [e["target"] for e in page2["entries"]] == ["T1", "T0"] and page2["next_before"] is None


# ---------------------------------------------------------------- incidents

def test_incident_patch_keeps_fields_it_was_not_sent(client):
    r = client.patch("/dashboard/api/incidents", json={
        "kind": "unknown_traveler", "source_id": "77", "title": "X visited Y",
        "status": "investigating", "severity": "warning", "assigned_to": "mod_a", "note": "checking",
    })
    assert r.status_code == 200, r.get_json()
    r = client.patch("/dashboard/api/incidents", json={"kind": "unknown_traveler", "source_id": "77", "status": "resolved"})
    inc = r.get_json()["incident"]
    assert inc["status"] == "resolved"
    assert (inc["severity"], inc["assigned_to"], inc["note"]) == ("warning", "mod_a", "checking")


def test_incident_patch_can_clear_assignee(client):
    client.patch("/dashboard/api/incidents", json={"kind": "k", "source_id": "1", "assigned_to": "mod_a", "severity": "info"})
    inc = client.patch("/dashboard/api/incidents", json={"kind": "k", "source_id": "1", "assigned_to": ""}).get_json()["incident"]
    assert inc["assigned_to"] == "" and inc["severity"] == "info"


# ---------------------------------------------------------------- drop logs

def test_drop_log_timestamps_from_either_backend():
    from api.flask_api import _drop_log_ts

    assert _drop_log_ts("2026-12-01 00:00:00") == 1796083200
    assert _drop_log_ts(datetime(2026, 12, 1)) == 1796083200
    assert _drop_log_ts(None) is None and _drop_log_ts("garbage") is None


# ---------------------------------------------------------------- legacy table migration

@pytest.mark.parametrize("legacy_rows", [0, 1])
def test_legacy_incident_table_is_replaced(tmp_path, monkeypatch, legacy_rows):
    import sqlite3

    path = tmp_path / "legacy.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE incident_workflow (id INTEGER PRIMARY KEY, incident_id TEXT, island_name TEXT NOT NULL, "
                "reason TEXT, status TEXT, assigned_to TEXT, created_at INTEGER NOT NULL, resolved_at INTEGER)")
    if legacy_rows:
        con.execute("INSERT INTO incident_workflow (incident_id, island_name, created_at) VALUES ('x', 'A', 1)")
    con.commit()
    con.close()

    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(path), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)
    try:
        conn = database.connect_db()
        cols = [r[1] for r in conn.execute("PRAGMA table_info(incident_workflow)").fetchall()]
        legacy = conn.execute("SELECT name FROM sqlite_master WHERE name = 'incident_workflow_legacy'").fetchall()
        conn.close()
    finally:
        database.get_engine.cache_clear()
    assert "source_kind" in cols and "incident_id" not in cols
    assert bool(legacy) == bool(legacy_rows)


def test_incident_list_reflects_workflow(client):
    db = client.dash.get_db()
    db.execute("INSERT INTO island_visits (ign, origin_island, destination, user_id, authorized, timestamp, has_island_access, island_type) "
               "VALUES ('Zed', 'Zz', 'ALPHA', '99', 0, ?, 1, 'sub')", (int(time.time()),))
    db.commit()
    db.close()
    data = client.get("/dashboard/api/incidents").get_json()
    assert data["ok"], data
    ev = next(e for e in data["events"] if e["kind"] == "unknown_traveler")
    assert ev["status"] == "new" and ev["severity"] == "warning"

    client.patch("/dashboard/api/incidents", json={"kind": ev["kind"], "source_id": ev["source_id"], "title": ev["title"],
                                                   "severity": ev["severity"], "status": "investigating", "assigned_to": "mod"})
    ev = next(e for e in client.get("/dashboard/api/incidents").get_json()["events"] if e["kind"] == "unknown_traveler")
    assert ev["status"] == "investigating" and ev["assigned_to"] == "mod"


@pytest.mark.parametrize("legacy_rows", [0, 1])
def test_legacy_login_table_is_replaced(tmp_path, monkeypatch, legacy_rows):
    """The old ORM layout (logged_in_at, no account_name) is moved aside so sign-ins can be saved."""
    import sqlite3

    path = tmp_path / "legacy_login.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE website_login_events (id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, roles TEXT NOT NULL, "
                "highest_role TEXT, logged_in_at INTEGER NOT NULL, session_id TEXT)")
    if legacy_rows:
        con.execute("INSERT INTO website_login_events (user_id, roles, logged_in_at) VALUES ('1', '[]', 5)")
    con.commit()
    con.close()

    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(path), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)
    try:
        from api.flask_api import _record_website_login

        conn = database.connect_db()
        cols = [r[1] for r in conn.execute("PRAGMA table_info(website_login_events)").fetchall()]
        legacy = conn.execute("SELECT name FROM sqlite_master WHERE name = 'website_login_events_legacy'").fetchall()
        conn.close()
        assert "account_name" in cols and "logged_in_at" not in cols
        assert bool(legacy) == bool(legacy_rows)

        # The real writer now succeeds against the new table
        _record_website_login({"user_id": "42", "provider": "patreon", "account_name": "x", "roles": [],
                               "created_at": "2026-12-01T00:00:00Z"})
        conn = database.connect_db()
        saved = conn.execute("SELECT user_id, provider, account_name, created_at FROM website_login_events").fetchall()
        conn.close()
        assert [tuple(r) for r in saved] == [("42", "patreon", "x", "2026-12-01T00:00:00Z")]
    finally:
        database.get_engine.cache_clear()
