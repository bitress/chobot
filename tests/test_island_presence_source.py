"""Island status, Dodo code, visitors and bot presence come from the telemetry cache, not saved copies."""

import pytest
from flask import Flask

from utils import database, sysbot_telemetry
from utils.config import Config
from utils.database import connect_db

KILIG_LIVE = {"is_online": True, "is_refreshing_dodo": False, "is_dodo_valid": True,
              "raw_dodo": "ABCDE", "visitors_count": 3}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(Config, "DASHBOARD_SECRET", "s3cret", raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)
    monkeypatch.setattr(sysbot_telemetry, "_TELEMETRY_CACHE", {
        "kilig": dict(KILIG_LIVE),
        "tala": {"is_online": True, "is_refreshing_dodo": True},
        "bathala": {"is_online": False},
    })

    from api import dashboard as dash
    dash.init_dashboard_db()
    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(dash.dashboard, url_prefix="/dashboard")
    c = app.test_client()
    c.dash = dash
    c.auth = {"Authorization": "Bearer s3cret"}
    yield c
    database.get_engine.cache_clear()


def test_live_fields_from_telemetry(client):
    islands = client.dash._apply_live_status([{"id": i} for i in ("kilig", "tala", "bathala", "dalangin")])
    by_id = {i["id"]: i for i in islands}
    assert by_id["kilig"] | {} == {"id": "kilig", "status": "ONLINE", "dodo_code": "ABCDE",
                                   "visitors": 3, "discord_bot_online": True}
    assert by_id["tala"]["status"] == "REFRESHING"
    assert by_id["bathala"]["status"] == "OFFLINE" and by_id["bathala"]["discord_bot_online"] is False
    # not polled yet → offline, presence unknown
    assert by_id["dalangin"]["status"] == "OFFLINE" and by_id["dalangin"]["discord_bot_online"] is None


def test_saving_an_island_never_stores_live_fields(client):
    r = client.put("/dashboard/api/islands/kilig", headers=client.auth,
                   json={"name": "KILIG", "cat": "public", "status": "OFFLINE", "dodo_code": "ZZZZZ", "visitors": 9})
    assert r.status_code == 200, r.get_json()
    body = client.get("/dashboard/api/islands/kilig", headers=client.auth).get_json()
    assert (body["status"], body["dodo_code"], body["visitors"]) == ("ONLINE", "ABCDE", 3)

    r = client.post("/dashboard/api/islands", headers=client.auth, json={"name": "Tala", "status": "BOGUS"})
    assert r.status_code == 201, r.get_json()

    summary = client.get("/dashboard/api/status-summary", headers=client.auth).get_json()
    statuses = {i["id"]: i["status"] for i in summary["islands"]}
    assert statuses["kilig"] == "ONLINE" and statuses["tala"] == "REFRESHING"


def test_init_drops_the_copied_table_and_columns(client):
    with connect_db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS island_bot_status (island_id TEXT PRIMARY KEY, is_online INTEGER)")
        conn.execute("ALTER TABLE islands ADD COLUMN status TEXT NOT NULL DEFAULT 'OFFLINE'")
        conn.execute("ALTER TABLE islands ADD COLUMN dodo_code TEXT")
        conn.commit()
    client.dash.init_dashboard_db()
    with connect_db() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        columns = {r[1] for r in conn.execute("PRAGMA table_info(islands)").fetchall()}
    assert "island_bot_status" not in tables
    assert not columns & {"status", "visitors", "dodo_code"}
    assert {"id", "name", "map_url"} <= columns


def test_unused_island_metadata_is_retired(client):
    with connect_db() as conn:
        conn.execute("CREATE TABLE island_metadata (name TEXT PRIMARY KEY, notes TEXT)")
        conn.execute("INSERT INTO island_metadata VALUES ('KILIG', 'keep me')")
        conn.commit()
    client.dash.init_dashboard_db()
    with connect_db() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "island_metadata" not in tables and "island_metadata_legacy" in tables
