"""/dashboard/api/analytics/active-users ranks members by island visits in a window."""

import time

import pytest
from flask import Flask

from utils import database
from utils.config import Config


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    from api import control_panel
    from api import dashboard as dash

    monkeypatch.setattr(dash, "_check_bearer", lambda: True)
    monkeypatch.setattr(dash, "_resolve_discord_usernames", lambda ids: {str(i): f"name-{i}" for i in ids})
    monkeypatch.setattr(control_panel, "get_sub_island_names", lambda: {"subby"})
    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(dash.dashboard, url_prefix="/dashboard")

    yield app.test_client()
    database.get_engine.cache_clear()


def _visit(user_id, ign, destination, days_ago, hours=0):
    ts = int(time.time()) - int(days_ago * 86400) - hours * 3600
    conn = database.connect_db()
    try:
        conn.execute(
            "INSERT INTO island_visits (ign, origin_island, destination, user_id, authorized, timestamp, island_type, has_island_access) "
            "VALUES (?, ?, ?, ?, 0, ?, 'free', 0)",
            (ign, "Home", destination, user_id, ts),
        )
        conn.commit()
    finally:
        conn.close()


BIG_ID = 987654321098765432  # bigger than a JS number holds exactly


def test_empty(client):
    data = client.get("/dashboard/api/analytics/active-users").get_json()
    assert data == {"ok": True, "days": 30, "users": [], "active_members": 0, "visits": 0}


def test_ranks_by_account_across_igns(client):
    # BIG_ID flies under two IGNs: 3 visits in all, on 2 days, to 2 islands
    _visit(BIG_ID, "OldName", "Subby", days_ago=3)
    _visit(BIG_ID, "NewName", "Freebie", days_ago=0, hours=1)
    _visit(BIG_ID, "NewName", "Freebie", days_ago=0, hours=2)
    _visit(222, "Two", "Freebie", days_ago=1)
    _visit(None, "Ghost", "Freebie", days_ago=1)  # no account: not ranked
    _visit(333, "Old", "Freebie", days_ago=40)  # outside 30 days

    data = client.get("/dashboard/api/analytics/active-users").get_json()
    assert [u["user_id"] for u in data["users"]] == [str(BIG_ID), "222"]
    top = data["users"][0]
    assert top["name"] == f"name-{BIG_ID}"
    assert top["igns"] == ["NewName", "OldName"]
    assert top["visits"] == 3
    assert top["islands"] == 2
    assert 2 <= top["active_days"] <= 3  # the two "today" flights can straddle GMT+8 midnight
    assert data["active_members"] == 2
    assert data["visits"] == 4

    week = client.get("/dashboard/api/analytics/active-users?days=90").get_json()
    assert [u["user_id"] for u in week["users"]] == [str(BIG_ID), "222", "333"]


def test_island_type_filter(client):
    _visit(111, "A", "Subby", days_ago=1)
    _visit(222, "B", "Freebie", days_ago=1)
    _visit(222, "B", "Freebie", days_ago=2)

    sub = client.get("/dashboard/api/analytics/active-users?island_type=sub").get_json()
    assert [u["user_id"] for u in sub["users"]] == ["111"]
    free = client.get("/dashboard/api/analytics/active-users?island_type=free").get_json()
    assert [u["user_id"] for u in free["users"]] == ["222"]


def test_bad_days_falls_back(client):
    assert client.get("/dashboard/api/analytics/active-users?days=5").get_json()["days"] == 30
    assert client.get("/dashboard/api/analytics/active-users?days=x").get_json()["days"] == 30
