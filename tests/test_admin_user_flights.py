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
