"""Passports show the account's avatar, tier and default character live instead of copies saved with them."""

import sqlite3

import pytest

from utils import database
from utils.config import Config
from utils.database import connect_db

UID = "111111111111111111"
OWNER = {"user_id": UID, "discord_id": UID, "username": "alice", "roles": []}
CHOCOLATE_ROLE = "1039516557405081601"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    from api import dashboard, flask_api
    from utils import unified_auth
    monkeypatch.setattr(unified_auth, "_link_columns_ready", False)
    monkeypatch.setattr(unified_auth, "_link_columns_retry_at", 0)
    dashboard.init_dashboard_db()
    unified_auth.provision_or_link_unified_account(
        provider="discord", provider_user_id=UID, username="Alice", avatar="https://cdn/alice.png",
        roles=[CHOCOLATE_ROLE],
    )
    who = {"user": OWNER}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: who["user"])
    c = flask_api.app.test_client()
    c.who = who
    yield c
    database.get_engine.cache_clear()


def _sql(sql, params=()):
    conn = connect_db()
    try:
        rows = [tuple(r) for r in conn.execute(sql, params).fetchall()]
        conn.commit()
        return rows
    finally:
        conn.close()


def _character(cid, ign, island, default, updated="2026-01-01"):
    _sql("INSERT INTO user_saved_characters (user_id, id, ign, island_name, is_default, created_at, updated_at) "
         "VALUES (?, ?, ?, ?, ?, ?, ?)", (UID, cid, ign, island, default, updated, updated))


def _save(client, **extra):
    body = {"username": "alicepass", "isPublic": True, "showCharacterAndIsland": True, **extra}
    r = client.post("/api/user/passport", json=body)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["passport"]


def test_saved_copies_are_ignored_and_values_come_from_the_account(client):
    _character("c1", "Tom", "Nook", 1)
    saved = _save(client, avatarUrl="https://old/avatar.png", primaryIgn="Stale", primaryIsland="Gone")
    assert (saved["avatarUrl"], saved["primaryIgn"], saved["primaryIsland"]) == ("https://cdn/alice.png", "Tom", "Nook")
    assert (saved["subTier"], saved["isSubscriber"]) == (2, True)   # ChoColate role on the Discord link

    # Switching the default character shows on the passport without saving it again
    _sql("UPDATE user_saved_characters SET is_default = 0")
    _character("c2", "Ann", "Pier", 1, "2026-02-02")
    public = client.get("/api/public/passport/alicepass").get_json()["passport"]
    assert (public["primaryIgn"], public["primaryIsland"]) == ("Ann", "Pier")


def test_hidden_character_is_hidden_from_others_only(client):
    _character("c1", "Tom", "Nook", 1)
    _save(client, showCharacterAndIsland=False)
    own = client.get("/api/public/passport/alicepass").get_json()["passport"]
    assert own["primaryIgn"] == "Tom"

    client.who["user"] = None
    other = client.get("/api/public/passport/alicepass").get_json()["passport"]
    assert (other["primaryIgn"], other["primaryIsland"]) == ("", "")
    assert other["avatarUrl"] == "https://cdn/alice.png"


def test_old_table_with_copy_columns_still_saves(client, tmp_path):
    con = sqlite3.connect(tmp_path / "t.db")
    for col, ddl in (("primary_ign", "VARCHAR(64)"), ("primary_island", "VARCHAR(64)"),
                     ("avatar_url", "TEXT"), ("sub_tier", "INTEGER DEFAULT 0")):
        con.execute(f"ALTER TABLE user_public_passports ADD COLUMN {col} {ddl}")
    con.commit()
    con.close()
    saved = _save(client, primaryIgn="Stale")
    assert saved["primaryIgn"] == ""   # no saved character: nothing to show, the sent value isn't kept
    assert _sql("SELECT primary_ign, avatar_url FROM user_public_passports") == [(None, None)]
