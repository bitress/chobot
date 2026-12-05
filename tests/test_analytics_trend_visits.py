"""/dashboard/api/analytics/trend carries website visits per day (site_visit_daily)."""

from datetime import datetime, timedelta

import pytest
from flask import Flask

from utils import database
from utils.config import Config


@pytest.fixture()
def client(tmp_path, monkeypatch):

    from api import dashboard as dash

    monkeypatch.setattr(dash, "_check_bearer", lambda: True)
    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(dash.dashboard, url_prefix="/dashboard")
    yield app.test_client(), dash


def _today(dash):
    return datetime.now(dash._GMT8).date()


def test_trend_without_visit_table_still_works(client):
    c, _ = client
    data = c.get("/dashboard/api/analytics/trend?days=7").get_json()
    assert data["ok"] is True
    assert len(data["days"]) == 7
    assert all(d["visits"] == 0 for d in data["days"])
    assert data["visits_total"] == 0


def test_trend_includes_daily_visits(client):
    c, dash = client
    today = _today(dash)
    conn = database.connect_db()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS site_visit_daily (day VARCHAR(10) PRIMARY KEY, visits INTEGER NOT NULL DEFAULT 0)")
        for offset, n in ((0, 40), (2, 15), (10, 999)):  # the 10-days-ago row is outside a 7-day range
            conn.execute("INSERT INTO site_visit_daily (day, visits) VALUES (%s, %s)", ((today - timedelta(days=offset)).isoformat(), n))
        conn.commit()
    finally:
        conn.close()

    data = c.get("/dashboard/api/analytics/trend?days=7").get_json()
    by_day = {d["day"]: d["visits"] for d in data["days"]}
    assert by_day[today.isoformat()] == 40
    assert by_day[(today - timedelta(days=2)).isoformat()] == 15
    assert by_day[(today - timedelta(days=1)).isoformat()] == 0
    assert data["visits_total"] == 55

    custom = c.get(f"/dashboard/api/analytics/trend?from={(today - timedelta(days=10)).isoformat()}&to={today.isoformat()}").get_json()
    assert custom["visits_total"] == 40 + 15 + 999
