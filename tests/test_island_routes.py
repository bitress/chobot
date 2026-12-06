"""/api/islands, /api/islands/<id> and /api/islands/<id>/status share one builder."""

import pytest

from api import flask_api

ISLANDS = [
    {"id": "hiraya", "name": "Hiraya", "canonical_name": "HIRAYA", "status": "SUB ONLY", "dodo_code": None,
     "bot_online": True, "visitors": 2, "items": ["Antique Set"], "description": "Gold", "notice": None},
    {"id": "tala", "name": "Tala", "canonical_name": "TALA", "status": "ONLINE", "dodo_code": "ABCDE",
     "bot_online": True, "visitors": 0, "items": [], "description": "", "notice": None},
]


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(flask_api, "_collect_islands", lambda only=None: [dict(i) for i in ISLANDS])
    return flask_api.app.test_client()


def test_list_and_details_match(client):
    listed = client.get("/api/islands").get_json()
    assert listed["meta"]["total_islands"] == 2
    one = client.get("/api/islands/hiraya").get_json()["data"]
    assert one == listed["data"][0]


@pytest.mark.parametrize("key", ["hiraya", "HIRAYA", "Hiraya"])
def test_details_match_id_or_name_any_case(client, key):
    assert client.get(f"/api/islands/{key}").get_json()["data"]["id"] == "hiraya"


def test_status_has_only_live_fields(client):
    data = client.get("/api/islands/tala/status").get_json()["data"]
    assert set(data) == set(flask_api.ISLAND_STATUS_FIELDS)
    assert data["dodo_code"] == "ABCDE" and data["status"] == "ONLINE"
    assert "items" not in data and "description" not in data


def test_unknown_island_is_404(client):
    assert client.get("/api/islands/nowhere").status_code == 404
    assert client.get("/api/islands/nowhere/status").status_code == 404


def test_static_island_routes_still_win(client):
    # These are their own endpoints and must not be read as an island called "access" / "maps".
    rules = {r.rule: r.endpoint for r in flask_api.app.url_map.iter_rules() if "GET" in r.methods}
    adapter = flask_api.app.url_map.bind("localhost")
    for path in ("/api/islands/access", "/api/islands/maps", "/api/islands/item-counts", "/api/islands/items"):
        endpoint, _ = adapter.match(path, method="GET")
        assert endpoint != "get_island", path
    assert adapter.match("/api/islands/hiraya", method="GET")[0] == "get_island"
    assert rules  # url map built


@pytest.mark.parametrize("alias", ["order", "Orders", "orderbot"])
def test_order_alias_means_the_order_bot_island(client, monkeypatch, alias):
    monkeypatch.setattr(flask_api.Config, "ORDER_BOT_ISLAND", "Tala", raising=False)
    data = client.get(f"/api/islands/{alias}/status").get_json()["data"]
    assert data["id"] == "tala"
