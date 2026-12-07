"""/api/order/submit must not let a caller pick the order id, and Discord sign-in only returns to http(s)."""

import urllib.parse

import pytest
from flask import session

from api import flask_api


def test_submit_ignores_client_order_id(monkeypatch):
    """Order ids are public in the queue; a chosen id would overwrite that order's owner row."""
    sent = {}

    def fake_post(path, payload):
        sent.update(payload)
        return {"success": True, "status": "queued"}, 200   # bot returned no id

    def no_save(*a, **k):
        raise AssertionError("order saved under a caller-chosen id")

    monkeypatch.setattr(flask_api, "_sysbot_post", fake_post)
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda *a, **k: None)
    monkeypatch.setattr(flask_api, "_record_bundle_orders", lambda *a, **k: None)
    monkeypatch.setattr(flask_api, "upsert", no_save)

    resp = flask_api.app.test_client().post("/api/order/submit", json={
        "order": "Gold nugget 1", "order_id": "web_victim01",
        "guest_ign": "Ann", "guest_island": "Isle", "accepted_rules": True,
    })
    assert resp.status_code == 200
    assert "order_id" not in sent


def _discord_return_to(monkeypatch, return_to: str) -> str:
    monkeypatch.setattr(flask_api.Config, "DISCORD_CLIENT_ID", "123", raising=False)
    monkeypatch.setattr(flask_api.Config, "DISCORD_LOGIN_ENABLED", True, raising=False)
    with flask_api.app.test_client() as c:
        resp = c.get("/api/auth/discord?" + urllib.parse.urlencode({"return_to": return_to}))
        assert resp.status_code == 302
        return session["sub_return_to"]


@pytest.mark.parametrize("return_to", [
    "someapp://chopaeng.com/cb", "javascript://www.chopaeng.com/%0aalert(1)", "https://evil.example/cb",
])
def test_discord_login_refuses_other_schemes_and_hosts(monkeypatch, return_to):
    assert _discord_return_to(monkeypatch, return_to) == "https://www.chopaeng.com/auth/callback"


def test_discord_login_keeps_site_return(monkeypatch):
    assert _discord_return_to(monkeypatch, "https://www.chopaeng.com/profile") == "https://www.chopaeng.com/profile"
