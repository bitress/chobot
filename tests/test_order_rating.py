"""/api/order/rating: thumbs up / down from the website's "How was your order?" chip."""

import time

import pytest
from sqlalchemy import select

USER = {"user_id": "323456789012345678", "discord_id": "323456789012345678", "username": "bitress",
        "is_admin": False}


@pytest.fixture()
def client(monkeypatch):
    from api import flask_api
    who = {"user": USER}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: who["user"])
    c = flask_api.app.test_client()
    c.who = who
    return c


def _order(order_id, status="completed", user_id=USER["user_id"], guest_hash=None):
    from utils.database import connect_db
    from utils.db_core import upsert
    from utils.db_models import OrderBotQueue
    now = int(time.time())
    conn = connect_db()
    try:
        conn.run(upsert(OrderBotQueue, {
            "id": order_id, "user_id": user_id, "command": "Gold nugget 30", "status": status,
            "island_name": "Sinta", "created_at": now, "updated_at": now, "guest_token_hash": guest_hash,
        }, key=["id"]))
        conn.commit()
    finally:
        conn.close()


def _ratings():
    from utils.database import connect_db
    from utils.db_models import OrderRating as R
    conn = connect_db()
    try:
        return [(r["order_id"], r["rating"], r["island_name"])
                for r in conn.run(select(R.order_id, R.rating, R.island_name).order_by(R.order_id)).fetchall()]
    finally:
        conn.close()


def test_rates_and_rerates_a_completed_order(client):
    _order("ord_1")
    r = client.post("/api/order/rating", json={"id": "ord_1", "rating": "down"})
    assert r.status_code == 200 and r.get_json()["rating"] == "down"
    assert client.post("/api/order/rating", json={"id": "ord_1", "rating": "up"}).status_code == 200
    assert _ratings() == [("ord_1", 1, "Sinta")]
    history = client.get("/api/order/user-history")
    assert history.status_code == 200 and history.get_json()["orders"][0]["rating"] == 1


def test_refuses_bad_input_unfinished_and_other_peoples_orders(client):
    _order("ord_open", status="ready")
    _order("ord_theirs", user_id="999")
    assert client.post("/api/order/rating", json={"id": "ord_open", "rating": "meh"}).status_code == 400
    assert client.post("/api/order/rating", json={"id": "ord_open", "rating": "up"}).status_code == 409
    assert client.post("/api/order/rating", json={"id": "ord_theirs", "rating": "up"}).status_code == 404
    assert client.post("/api/order/rating", json={"id": "ord_missing", "rating": "up"}).status_code == 404
    client.who["user"] = None
    _order("ord_2")
    assert client.post("/api/order/rating", json={"id": "ord_2", "rating": "up"}).status_code == 404
    assert _ratings() == []


def test_guest_rates_with_the_order_token(client):
    from api.flask_api import _hash_order_token
    client.who["user"] = None
    _order("ord_guest", user_id="guest_x", guest_hash=_hash_order_token("secret-token"))
    r = client.post("/api/order/rating", json={"id": "ord_guest", "rating": "up"},
                    headers={"X-Order-Token": "secret-token"})
    assert r.status_code == 200
    assert _ratings() == [("ord_guest", 1, "Sinta")]


def test_order_history_without_limit_returns_all_orders(client):
    from utils.database import connect_db
    from utils.db_models import OrderBotQueue
    from sqlalchemy import insert

    now = int(time.time())
    conn = connect_db()
    try:
        conn.run(insert(OrderBotQueue).values([
            {
                "id": f"ord_history_{i}",
                "user_id": USER["user_id"],
                "command": f"item-{i}",
                "status": "completed",
                "queue_position": 1,
                "estimated_minutes": 1,
                "created_at": now + i,
                "updated_at": now + i,
            }
            for i in range(105)
        ]))
        conn.commit()
    finally:
        conn.close()

    all_orders = client.get("/api/order/user-history")
    assert all_orders.status_code == 200
    assert len(all_orders.get_json()["orders"]) == 105

    limited = client.get("/api/order/user-history?limit=7")
    assert len(limited.get_json()["orders"]) == 7
