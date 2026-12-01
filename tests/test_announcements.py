"""api/announcements.py against a throwaway SQLite database."""

import json

import pytest
from flask import Flask

from utils import database
from utils.config import Config


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(Config, "DASHBOARD_SECRET", "s3cret", raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    from api import announcements as ann

    who = {"user": {"user_id": "42", "username": "mod_a"}, "access": "full"}
    monkeypatch.setattr(ann, "_get_current_user", lambda: who["user"])
    monkeypatch.setattr(ann, "dashboard_access", lambda user: who["access"] if user else None)

    app = Flask(__name__)
    app.register_blueprint(ann.public_announcements_bp)
    app.register_blueprint(ann.admin_announcements_bp)
    c = app.test_client()
    c.who = who
    yield c
    database.get_engine.cache_clear()


def entry(**over):
    base = {
        "id": "trip_planner_v1", "status": "draft", "priority": 120, "addedAt": "2026-12-01",
        "title": "New: Trip Planner", "subtitle": "Plan the best route across islands.",
        "badge": "NEW", "badgeVariant": "new", "icon": "fa-solid fa-route", "audience": "all", "category": "islands",
        "highlights": [{"icon": "fa-solid fa-star", "title": "Fast", "description": "Very fast.", "tag": "Quick", "tagColor": "info"}],
        "primaryAction": {"label": "Open planner", "path": "/trip-planner", "icon": "fa-solid fa-route"},
    }
    base.update(over)
    return base


def test_public_list_seeds_the_old_hardcoded_entries(client):
    data = client.get("/api/announcements").get_json()["announcements"]
    assert [a["id"] for a in data] == ["multi_pocket_autosplit_v1", "interactive_radar_maps_v1"]
    multi, radar = data
    assert multi["active"] is True and multi["audience"] == "subs" and multi["category"] == "order"
    assert radar["active"] is False and radar["status"] == "archived"
    assert len(multi["highlights"]) == 4 and multi["primaryAction"]["path"] == "/order"
    assert "updatedAt" not in multi  # admin-only fields stay off the public feed


def test_deleted_seed_stays_deleted(client):
    client.get("/api/announcements")
    assert client.delete("/api/control-panel/announcements/interactive_radar_maps_v1").status_code == 200
    ids = [a["id"] for a in client.get("/api/announcements").get_json()["announcements"]]
    assert ids == ["multi_pocket_autosplit_v1"]


def test_drafts_are_staff_only_until_published(client):
    r = client.post("/api/control-panel/announcements", json=entry())
    assert r.status_code == 201, r.get_json()
    created = r.get_json()["announcement"]
    assert created["status"] == "draft" and created["updatedByName"] == "mod_a"

    public_ids = [a["id"] for a in client.get("/api/announcements").get_json()["announcements"]]
    assert "trip_planner_v1" not in public_ids
    admin_ids = [a["id"] for a in client.get("/api/control-panel/announcements").get_json()["announcements"]]
    assert "trip_planner_v1" in admin_ids

    r = client.put("/api/control-panel/announcements/trip_planner_v1",
                   json=entry(status="live", updatedAt=created["updatedAt"]))
    assert r.status_code == 200, r.get_json()
    public = client.get("/api/announcements").get_json()["announcements"]
    assert public[0]["id"] == "trip_planner_v1" and public[0]["active"] is True


def test_stale_edit_is_refused(client):
    created = client.post("/api/control-panel/announcements", json=entry()).get_json()["announcement"]
    first = client.put("/api/control-panel/announcements/trip_planner_v1",
                       json=entry(title="New: Trip Planner 2", updatedAt=created["updatedAt"]))
    assert first.status_code == 200
    stale = client.put("/api/control-panel/announcements/trip_planner_v1",
                       json=entry(title="Mine wins", updatedAt=created["updatedAt"]))
    assert stale.status_code == 409 and stale.get_json()["code"] == "conflict"


def test_duplicate_id_and_validation(client):
    assert client.post("/api/control-panel/announcements", json=entry()).status_code == 201
    dup = client.post("/api/control-panel/announcements", json=entry())
    assert dup.status_code == 409 and dup.get_json()["field"] == "id"

    bad_link = client.post("/api/control-panel/announcements",
                           json=entry(id="x_link", primaryAction={"label": "Go", "path": "javascript:alert(1)"}))
    assert bad_link.status_code == 400 and bad_link.get_json()["field"] == "primaryAction.path"
    offsite = client.post("/api/control-panel/announcements",
                          json=entry(id="x_off", primaryAction={"label": "Go", "path": "//evil.example"}))
    assert offsite.status_code == 400
    bad_icon = client.post("/api/control-panel/announcements", json=entry(id="x_icon", icon="fa-solid fa-x\" onload"))
    assert bad_icon.status_code == 400 and bad_icon.get_json()["field"] == "icon"
    bad_date = client.post("/api/control-panel/announcements", json=entry(id="x_date", addedAt="2026-13-01"))
    assert bad_date.status_code == 400 and bad_date.get_json()["field"] == "addedAt"
    no_hl_title = client.post("/api/control-panel/announcements",
                              json=entry(id="x_hl", highlights=[{"icon": "fa-solid fa-star", "title": "", "description": "d"}]))
    assert no_hl_title.status_code == 400 and no_hl_title.get_json()["field"] == "highlights.0.title"
    bad_id = client.post("/api/control-panel/announcements", json=entry(id="Has Spaces"))
    assert bad_id.status_code == 400 and bad_id.get_json()["field"] == "id"


def test_writes_are_audited(client):
    client.post("/api/control-panel/announcements", json=entry())
    client.delete("/api/control-panel/announcements/trip_planner_v1")
    conn = database.connect_db()
    try:
        rows = conn.execute(
            "SELECT action, target, details FROM dashboard_audit_events WHERE target = ? ORDER BY id",
            ("announcement:trip_planner_v1",),
        ).fetchall()
    finally:
        conn.close()
    assert [r[0] for r in rows] == ["ANNOUNCEMENT_CREATE", "ANNOUNCEMENT_DELETE"]
    assert json.loads(rows[0][2])["title"] == "New: Trip Planner"


def test_limited_and_signed_out_cannot_write(client):
    client.who["access"] = "limited"
    assert client.post("/api/control-panel/announcements", json=entry()).status_code == 403
    assert client.get("/api/control-panel/announcements").status_code == 403
    client.who["user"] = None
    assert client.post("/api/control-panel/announcements", json=entry()).status_code == 401
    # The public feed needs no sign-in
    assert client.get("/api/announcements").status_code == 200
    # The bot's dashboard secret is accepted
    ok = client.post("/api/control-panel/announcements", json=entry(), headers={"Authorization": "Bearer s3cret"})
    assert ok.status_code == 201
