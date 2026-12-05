"""Island bot presence is read from the telemetry cache, not a second island_bot_status table."""

import pytest

from utils import database, sysbot_telemetry
from utils.config import Config
from utils.database import connect_db


@pytest.fixture()
def dashboard(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)
    from api import dashboard as dash
    return dash


def test_presence_comes_from_telemetry_cache(dashboard, monkeypatch):
    monkeypatch.setattr(sysbot_telemetry, "_TELEMETRY_CACHE", {
        "kilig": {"is_online": True},
        "tala": {"is_online": False},
    })
    status = dashboard._load_bot_status_map()
    assert status == {"kilig": True, "tala": False}
    assert status.get("bathala") is None  # not polled yet → unknown


def test_init_drops_the_duplicate_table(dashboard):
    with connect_db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS island_bot_status (island_id TEXT PRIMARY KEY, is_online INTEGER)")
        conn.commit()
    dashboard.init_dashboard_db()
    with connect_db() as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "island_bot_status" not in names
    assert "islands" in names
