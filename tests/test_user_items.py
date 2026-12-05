"""user_items: the collection and wishlist share one table, told apart by list_name."""

import pytest

from utils import database
from utils.config import Config
from utils.database import connect_db

USER = {"user_id": "111111111111111111", "username": "alice"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)
    from api import flask_api
    from utils import user_items
    monkeypatch.setattr(user_items, "_ready", False)
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: USER)
    yield flask_api.app.test_client()
    database.get_engine.cache_clear()


def _sql(sql, params=()):
    conn = connect_db()
    try:
        rows = [tuple(r) for r in conn.execute(sql, params).fetchall()]
        conn.commit()
        return rows
    finally:
        conn.close()


def test_old_tables_move_in_with_their_order(client):
    uid = USER["user_id"]
    for table in ("user_collection_items", "user_wishlist_items"):
        _sql(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id VARCHAR(64) NOT NULL, "
             f"item_id VARCHAR(128) NOT NULL, created_at VARCHAR(64) NOT NULL)")
    for item in ("shell", "acorn", "maple"):
        _sql("INSERT INTO user_collection_items (user_id, item_id, created_at) VALUES (?, ?, '2026-01-01')", (uid, item))
    _sql("INSERT INTO user_wishlist_items (user_id, item_id, created_at) VALUES (?, 'shell', '2026-01-02')", (uid,))

    assert client.get("/api/user/collection").get_json()["collection"] == ["shell", "acorn", "maple"]
    assert client.get("/api/user/wishlist").get_json()["wishlist"] == ["shell"]

    tables = {r[0] for r in _sql("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"user_collection_items_legacy", "user_wishlist_items_legacy"} <= tables
    assert not {"user_collection_items", "user_wishlist_items"} & tables


def test_lists_are_independent(client):
    client.post("/api/user/collection", json={"itemId": "shell", "collected": True})
    client.post("/api/user/wishlist", json={"itemId": "shell", "isFavorite": True})
    client.post("/api/user/wishlist", json={"itemId": "acorn"})

    client.post("/api/user/collection", json={"itemId": "shell", "collected": False})
    assert client.get("/api/user/collection").get_json()["collection"] == []
    assert client.get("/api/user/item-favorites").get_json()["favorites"] == ["shell", "acorn"]

    client.post("/api/user/collection", json={"collection": ["a", "b", "a", ""]})
    assert client.get("/api/user/collection").get_json() == {
        "ok": True, "success": True, "collection": ["a", "b"], "count": 2}

    assert client.delete("/api/user/wishlist").get_json()["wishlist"] == []
    assert client.get("/api/user/wishlist").get_json()["count"] == 0
    assert client.get("/api/user/collection").get_json()["count"] == 2
