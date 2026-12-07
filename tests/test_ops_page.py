"""Ops page endpoints (/dashboard/api/ops/*) and the owner gate on the older ops endpoints."""

import pytest
from flask import Flask

from utils import database, ops_status, ota_update
from utils.config import Config

OWNER = {"user_id": "712983261684432897", "username": "bitress", "is_admin": True}
OTHER_ADMIN = {"user_id": "660198924946243609", "username": "other", "is_admin": True}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DASHBOARD_SECRET", "s3cret", raising=False)

    from api import dashboard as dash

    database.ensure_schema()
    who = {"user": OWNER}
    monkeypatch.setattr(dash, "_dashboard_bearer_user", lambda: who["user"])
    # No real git, pip or restarts in tests
    calls = []
    monkeypatch.setattr(ota_update, "current_version", lambda: {"ok": True, "short": "abc1234", "subject": "test"})
    monkeypatch.setattr(ota_update, "check_for_updates", lambda: {"ok": True, "behind": 2, "ahead": 0,
                                                                  "commits": ["b2 two", "b1 one"], "upstream": "origin/master", "error": None})
    monkeypatch.setattr(ota_update, "restart_supported", lambda: True)
    monkeypatch.setattr(ota_update, "request_restart", lambda delay_seconds=0: calls.append(("restart", delay_seconds)) or True)

    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(dash.dashboard, url_prefix="/dashboard")
    c = app.test_client()
    c.who, c.calls = who, calls
    yield c


OWNER_ONLY = [
    ("get", "/dashboard/api/ops/overview"),
    ("post", "/dashboard/api/ops/check-updates"),
    ("post", "/dashboard/api/ops/restart"),
    ("get", "/dashboard/api/runtime-status"),
    ("get", "/dashboard/api/backups"),
    ("get", "/dashboard/api/backups/x.db"),
    ("post", "/dashboard/api/backups"),
    ("post", "/dashboard/api/backups/chobot-20261201-000000000-manual.jsonl.gz/restore"),
    ("get", "/dashboard/api/backups/restore"),
    ("get", "/dashboard/api/bot-log"),
    ("post", "/dashboard/api/database/maintenance"),
    ("post", "/dashboard/api/maintenance-mode"),
    ("post", "/dashboard/api/update"),
]


@pytest.mark.parametrize("method,path", OWNER_ONLY)
def test_other_full_admin_is_refused(client, method, path):
    client.who["user"] = OTHER_ADMIN
    r = getattr(client, method)(path, json={})
    assert r.status_code == 403


@pytest.mark.parametrize("method,path", OWNER_ONLY)
def test_anonymous_is_refused(client, method, path):
    client.who["user"] = None
    assert getattr(client, method)(path, json={}).status_code == 401


def test_secret_only_opens_update(client, monkeypatch):
    client.who["user"] = None
    monkeypatch.setattr(ota_update, "run_update", lambda: {
        "pull": {"ok": True, "updated": False, "returncode": 0, "output": "Already up to date.", "error": None, "commits": []},
        "pip": None, "restart_needed": False, "pip_pending": False})
    auth = {"Authorization": "Bearer s3cret"}
    assert client.post("/dashboard/api/update", headers=auth).status_code == 200   # no JSON needed with the secret
    assert client.get("/dashboard/api/ops/overview", headers=auth).status_code == 401
    assert client.post("/dashboard/api/maintenance-mode", headers=auth, json={}).status_code == 401


@pytest.mark.parametrize("migrations_changed", [False, True])
def test_update_backs_up_only_when_it_brings_a_migration(client, monkeypatch, migrations_changed):
    from api import dashboard as dash
    made = []
    monkeypatch.setattr(dash, "create_backup", lambda reason: made.append(reason) or {"ok": True, "file": "f"})
    monkeypatch.setattr(ota_update, "run_update", lambda: {
        "pull": {"ok": True, "updated": True, "returncode": 0, "output": "1 file changed", "error": None,
                 "commits": ["abc1234 x"], "migrations_changed": migrations_changed},
        "pip": None, "restart_needed": False, "pip_pending": False})
    data = client.post("/dashboard/api/update", json={}).get_json()
    assert made == (["pre_update"] if migrations_changed else [])
    assert data["backup"] == ("f" if migrations_changed else None)


def test_owner_writes_must_be_json(client):
    r = client.post("/dashboard/api/ops/restart", data="x", content_type="text/plain")
    assert r.status_code == 415
    assert client.calls == []


def test_overview(client):
    data = client.get("/dashboard/api/ops/overview").get_json()
    assert data["ok"] is True
    assert data["version"]["short"] == "abc1234"
    assert data["restart_supported"] is True
    assert data["health"]["database"]["status"] == "ok"
    assert "services" in data["health"] and "entries" in data["backups"]


def test_check_updates(client):
    data = client.post("/dashboard/api/ops/check-updates", json={}).get_json()
    assert data["behind"] == 2 and data["commits"] == ["b2 two", "b1 one"]


def test_restart_is_audited_and_shows_in_activity(client):
    r = client.post("/dashboard/api/ops/restart", json={})
    assert r.status_code == 200 and client.calls == [("restart", 1.5)]
    activity = client.get("/dashboard/api/ops/overview").get_json()["activity"]
    assert activity[0]["action"] == "ops_restart" and activity[0]["actor_name"] == "bitress"


def test_maintenance_toggle_is_partial(client):
    ops_status.set_island_notices(["island1"], {"status": "offline", "message": "brb"})
    r = client.post("/dashboard/api/maintenance-mode", json={"disable_ads": True})
    m = r.get_json()["maintenance"]
    assert m["disable_ads"] is True
    assert m["maintenance_mode"] is False
    assert m["islands"]["island1"]["status"] == "offline"   # the notice survived

    m = client.post("/dashboard/api/maintenance-mode", json={"message": "Back soon"}).get_json()["maintenance"]
    assert m["disable_ads"] is True and m["message"] == "Back soon"


class _FakeDM:
    """Just enough of DataManager for cache_health."""

    def __init__(self, age_seconds):
        import threading
        from datetime import datetime, timedelta

        self.lock = threading.Lock()
        self.cache = {"apple": {}, "pear": {}}
        self.last_update = datetime.now() - timedelta(seconds=age_seconds)
        self.cache_refresh_hours = 1
        self.last_refresh_attempt = None
        self.last_refresh_status = "not_started"
        self.last_refresh_error = None


@pytest.mark.parametrize("mode,expected", [("nhl", "ok"), ("sheets", "degraded")])
def test_old_cache_is_only_stale_when_it_refreshes_on_a_timer(monkeypatch, mode, expected):
    monkeypatch.setattr(Config, "ITEM_DATA_SOURCE", mode, raising=False)
    monkeypatch.setattr(Config, "HEALTH_CACHE_MAX_AGE_SECONDS", 7200, raising=False)
    health = ops_status.cache_health(_FakeDM(age_seconds=12087))
    assert health["status"] == expected
    assert health["refresh_mode"] == ("on_map_sync" if mode == "nhl" else "scheduled")
    assert ("item cache is stale" in health["reasons"]) == (expected == "degraded")


def test_empty_cache_is_still_an_error_in_nhl_mode(monkeypatch):
    monkeypatch.setattr(Config, "ITEM_DATA_SOURCE", "nhl", raising=False)
    dm = _FakeDM(age_seconds=10)
    dm.cache = {}
    assert ops_status.cache_health(dm)["status"] == "error"


def test_backup_now_list_download_and_restore(client):
    from utils import settings_store
    from utils.database import connect_db

    with connect_db() as conn:
        settings_store.put(conn, "motd", "before")
    made = client.post("/dashboard/api/backups", json={}).get_json()
    assert made["ok"] and made["file"].endswith(".jsonl.gz") and "R2_BACKUP_BUCKET" in made["upload_error"]
    listed = client.get("/dashboard/api/backups").get_json()["entries"]
    assert [e["file"] for e in listed] == [made["file"]] and listed[0]["local"]
    r = client.get(f"/dashboard/api/backups/{made['file']}")
    assert r.status_code == 200 and r.data[:2] == bytes([0x1F, 0x8B])   # gzip
    assert client.get("/dashboard/api/backups/..%2Fsecret.jsonl.gz").status_code in (400, 404)

    with connect_db() as conn:
        settings_store.put(conn, "motd", "after")
    path = f"/dashboard/api/backups/{made['file']}/restore"
    assert client.post(path, json={}).get_json()["code"] == "confirm_required"
    started = client.post(path, json={"confirm": made["file"]})
    assert started.status_code == 202 and started.get_json()["state"] == "running"
    import time
    for _ in range(200):
        job = client.get("/dashboard/api/backups/restore").get_json()
        if job["state"] != "running":
            break
        time.sleep(0.05)
    assert job["state"] == "done", job
    assert job["result"]["restart_recommended"]
    with connect_db() as conn:
        assert settings_store.get(conn, "motd") == "before"
    actions = [e["action"] for e in client.get("/dashboard/api/ops/overview").get_json()["activity"]]
    assert {"backup_create", "backup_restore"} <= set(actions)


def test_cleanup_is_refused_when_its_backup_fails(client, monkeypatch):
    monkeypatch.setattr(ops_status, "create_backup", lambda reason: {"ok": False, "error": "R2 down"})
    from api import dashboard as dash
    monkeypatch.setattr(dash, "create_backup", lambda reason: {"ok": False, "error": "R2 down"})
    r = client.post("/dashboard/api/database/maintenance", json={})
    assert r.status_code == 503 and "R2 down" in r.get_json()["error"]


# ------------------------------------------------------------------ maintenance end time, notices, public view

def _notices():
    from utils import notifications
    return [(n["audience"], n["title"]) for n in notifications.list_sent()["items"]]


def test_maintenance_with_end_time_tells_members_and_ends_by_itself(client):
    import time
    from utils import settings_store
    from utils.database import connect_db

    ends = int(time.time()) + 3600
    r = client.post("/dashboard/api/maintenance-mode", json={
        "maintenance_mode": True, "disable_commands": True, "disable_ads": True,
        "message": "Updating islands", "ends_at": ends, "auto_end": True, "notify_members": True,
    })
    assert r.status_code == 200, r.get_json()
    m = r.get_json()["maintenance"]
    assert m["ends_at"] == ends and m["auto_end"] is True and m["notice_id"]
    assert _notices() == [("members", "ChoPaeng is under maintenance")]

    # The end time passes
    with connect_db() as conn:
        settings_store.put(conn, "maintenance_ends_at", str(int(time.time()) - 1))
    ops_status.clear_maintenance_cache()
    m = ops_status.get_maintenance_settings()
    assert not any(m[k] for k in ops_status.TIMED_SWITCHES)
    assert m["disable_ads"] is True                      # not a timed switch
    assert m["ends_at"] is None and m["auto_end"] is False and m["notice_id"] is None
    assert _notices() == [("owners", "Maintenance ended on schedule")]   # members' notice taken back


def test_switching_maintenance_off_takes_the_notice_back(client):
    client.post("/dashboard/api/maintenance-mode", json={"maintenance_mode": True, "notify_members": True})
    assert len(_notices()) == 1
    m = client.post("/dashboard/api/maintenance-mode", json={"maintenance_mode": False}).get_json()["maintenance"]
    assert _notices() == [] and m["notice_id"] is None


def test_no_notice_unless_asked(client):
    client.post("/dashboard/api/maintenance-mode", json={"maintenance_mode": True})
    assert _notices() == []


def test_end_time_is_dropped_when_nothing_is_paused(client):
    import time
    client.post("/dashboard/api/maintenance-mode", json={"disable_dodo_reveals": True, "ends_at": int(time.time()) + 600})
    m = client.post("/dashboard/api/maintenance-mode", json={"disable_dodo_reveals": False}).get_json()["maintenance"]
    assert m["ends_at"] is None


@pytest.mark.parametrize("payload,field", [
    ({"maintenance_mode": True, "auto_end": True}, "auto_end"),
    ({"maintenance_mode": True, "ends_at": 1000}, "ends_at"),
    ({"maintenance_mode": True, "ends_at": 4_000_000_000}, "ends_at"),
    ({"maintenance_mode": True, "ends_at": "soon"}, "ends_at"),
])
def test_bad_end_times_are_refused(client, payload, field):
    r = client.post("/dashboard/api/maintenance-mode", json=payload)
    assert r.status_code == 400 and r.get_json()["field"] == field
    assert ops_status.get_maintenance_settings()["maintenance_mode"] is False


def test_public_views_hide_island_internals(client):
    import time
    from api import flask_api

    ops_status.set_island_notices(["island1"], {"status": "offline", "message": "brb", "set_by": "123456789"})
    client.post("/dashboard/api/maintenance-mode", json={"disable_dodo_reveals": True, "message": "Short break",
                                                         "ends_at": int(time.time()) + 600})
    site = flask_api.app.test_client()
    pub = site.get("/api/public/maintenance").get_json()
    assert pub["active"] is True and pub["maintenance_mode"] is False and pub["message"] == "Short break"
    assert pub["paused"] == {"dodo_reveals": True, "queues": False, "refresh": False, "commands": False}
    health = site.get("/api/health").get_json()["maintenance"]
    assert health == pub and "islands" not in health and "123456789" not in str(health)


def test_eta_text():
    import time
    assert ops_status.maintenance_eta_text({"ends_at": None}) == ""
    assert ops_status.maintenance_eta_text({"ends_at": int(time.time()) - 5}) == ""
    ts = int(time.time()) + 600
    assert ops_status.maintenance_eta_text({"ends_at": ts}, discord=True) == f" Back around <t:{ts}:t> (<t:{ts}:R>)."
