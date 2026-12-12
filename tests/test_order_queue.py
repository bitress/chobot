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


BOT_STATUS = {  # Sinta's /api/order/status for an order at position 4 (2026-12-06)
    "created_at": "2026-12-06T16:21:59.1958123Z", "dodo_code": None, "estimated_minutes": 8,
    "estimated_seconds": 480, "eta": "27m:35s", "found": True, "island_name": "Sinta", "item_count": 1,
    "message": "Order is in queue.", "order_id": "web_229785a8", "queue_position": 4, "status": "queued",
    "success": True, "updated_at": "2026-12-06T16:21:59.1958124Z", "user_guid": "712983261684432897",
    "username": "bitress", "villager_name": "bitress",
}


def test_status_estimate_follows_eta(monkeypatch):
    monkeypatch.setattr(flask_api, "_sysbot_get", lambda path, *a, **k: (copy.deepcopy(BOT_STATUS), 200))
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda *a, **k: {"id": "1"})
    monkeypatch.setattr(flask_api, "_order_access_ok", lambda *a, **k: True)
    body = flask_api.app.test_client().get("/api/order/status?id=web_229785a8").get_json()
    assert body["eta"] == "27m:35s"
    assert body["estimated_seconds"] == 27 * 60 + 35   # not the bot's 480
    assert "estimated_minutes" not in body              # eta + seconds already say it
    assert body["queue_position"] == 4 and body["status"] == "queued"


def test_queue_minutes_follow_eta(client, monkeypatch):
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda *a, **k: None)
    orders = client.get("/api/order/queue").get_json()["orders"]
    assert [o["estimated_minutes"] for o in orders] == [8, 15]   # 08m:05s, 14m:35s
    assert all("estimated_seconds" not in o for o in orders)


BOT_STATE = {  # Sinta's /api/status (2026-12-07), trimmed
    "accepting_commands": True, "battery_charge": 100, "console_stage": "Running", "dodo_code": "FX687",
    "echo_arrivals_enabled": True, "echo_dodo_enabled": False, "game_time": "13:55 (2023-08-10)",
    "is_connected": True, "is_dirty": True, "is_drop_mode": False, "is_nooks_open": True, "is_order_mode": True,
    "is_running": True, "island_name": "Sinta", "last_arrival": None, "last_dodo_fetch": "2026-12-07 00:16:35",
    "layer": "No layer set yet.", "mash_b": True, "mode": "OrderMode", "queue_count": 3,
    "recent_events": [{"dodoCode": "ABCDE", "player": "Someone", "networkId": "123", "type": "arrival"}],
    "screen_on": True, "server_time": "2026-12-06T16:23:38.2788600Z", "success": True,
    "visitor_list": ["Names not loaded."], "visitors": "Names not loaded.", "visitors_count": 0,
}


@pytest.mark.parametrize("signed_in", [False, True])
def test_bot_status_sends_only_what_the_site_shows(monkeypatch, signed_in):
    monkeypatch.setattr(flask_api, "_sysbot_get", lambda path, *a, **k: (copy.deepcopy(BOT_STATE), 200))
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda *a, **k: {"id": "1"} if signed_in else None)
    body = flask_api.app.test_client().get("/api/order/bot-status").get_json()
    assert set(body) <= set(flask_api._BOT_STATUS_FIELDS)
    for gone in ("recent_events", "visitors", "is_drop_mode", "is_order_mode", "mash_b", "echo_dodo_enabled"):
        assert gone not in body, gone
    assert body["mode"] == "OrderMode" and body["queue_count"] == 3
    assert body["layer"] is None                        # placeholder text isn't a layer
    assert body["visitor_list"] == [] and body["visitors_count"] == 0   # nor a visitor
    assert ("dodo_code" in body) is signed_in


def test_ready_order_counts_down_the_gate(monkeypatch):
    """A ready order says how long its gate stays open, counted from the first poll that saw the code."""
    ready = {**BOT_STATUS, "status": "ready", "dodo_code": "ABC12", "queue_position": 0, "order_id": "web_gate"}
    clock = [1_000_000.0]
    monkeypatch.setattr(flask_api, "_sysbot_get", lambda path, *a, **k: (copy.deepcopy(ready), 200))
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda *a, **k: {"id": "1"})
    monkeypatch.setattr(flask_api, "_order_access_ok", lambda *a, **k: True)
    monkeypatch.setattr(flask_api.time, "time", lambda: clock[0])
    monkeypatch.setattr(flask_api.Config, "ORDER_GATE_SECONDS", 180, raising=False)
    monkeypatch.setattr(flask_api, "_order_ready_at", {})
    client = flask_api.app.test_client()

    assert client.get("/api/order/status?id=web_gate").get_json()["gate_seconds_left"] == 180
    clock[0] += 50
    assert client.get("/api/order/status?id=web_gate").get_json()["gate_seconds_left"] == 130
    clock[0] += 500
    assert client.get("/api/order/status?id=web_gate").get_json()["gate_seconds_left"] == 0


def test_queued_order_has_no_gate(monkeypatch):
    monkeypatch.setattr(flask_api, "_sysbot_get", lambda path, *a, **k: (copy.deepcopy(BOT_STATUS), 200))
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda *a, **k: {"id": "1"})
    monkeypatch.setattr(flask_api, "_order_access_ok", lambda *a, **k: True)
    body = flask_api.app.test_client().get("/api/order/status?id=web_229785a8").get_json()
    assert "gate_seconds_left" not in body
