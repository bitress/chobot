"""/api/order/queue: one list (orders) with one position field (queue_position)."""

import copy

import pytest

from api import flask_api

BOT_QUEUE = {  # what Sinta's /api/queue sends
    "success": True, "count": 2, "island_name": "Sinta", "current_active_user": "Ily | Celestia",
    "orders": [
        {"order_id": "web_16f3330a", "position": 1, "status": "queued", "eta": "08m:05s",
         "item_count": 30, "username": "Puffin | Woodloch", "user_guid": "8174142287270671481",
         "villager": "", "created_at": "2026-12-06T15:53:47.8093325Z"},
        {"order_id": "web_ee70fe7f", "position": 2, "status": "next", "eta": "14m:35s",
         "item_count": 1, "username": "Ari | Dream Soul", "user_guid": "1660865017148626121",
         "villager": "Stitches", "created_at": "2026-12-06T15:55:40.0070156Z"},
    ],
}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(flask_api, "_sysbot_get", lambda path, *a, **k: (copy.deepcopy(BOT_QUEUE), 200))
    return flask_api.app.test_client()


@pytest.mark.parametrize("signed_in", [False, True])
def test_queue_has_no_duplicates(client, monkeypatch, signed_in):
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda *a, **k: {"id": "1"} if signed_in else None)
    body = client.get("/api/order/queue").get_json()
    assert "queue" not in body
    first, second = body["orders"]
    assert first["queue_position"] == 1 and "position" not in first
    assert second["queue_position"] == 2 and second["status"] == flask_api._SYSBOT_STATUS_MAP.get("next", "next")
    assert first["eta"] == "08m:05s" and first["estimated_minutes"] == 8
    assert ("user_guid" in first) is signed_in   # guests never see account ids
    assert body["island_name"] == "Sinta" and body["current_active_user"] == "Ily | Celestia"
