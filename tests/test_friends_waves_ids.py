"""Friends and waves are stored by account id, so renames and look-alike names don't break them."""

import pytest

from utils import database
from utils.config import Config
from utils.database import connect_db

ALICE = {"user_id": "111111111111111111", "username": "alice", "nickname": "Alice", "avatar": "https://cdn/a.png"}
BOB = {"user_id": "u_patreon_222", "username": "bob", "nickname": "Bob", "avatar": "https://cdn/b.png"}
BOB2 = {"user_id": "333333333333333333", "username": "bob", "nickname": "Other Bob", "avatar": ""}


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    from api import flask_api
    monkeypatch.setattr(flask_api, "_friends_table_ready", False)
    monkeypatch.setattr(flask_api, "_waves_table_ready", False)
    monkeypatch.setattr(flask_api, "_PRESENCE_COLUMNS_READY", False)
    who = {"user": ALICE}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: who["user"])
    flask_api._privacy_cache.clear()
    c = flask_api.app.test_client()

    def as_user(user):
        who["user"] = user
        return c

    def beat(user):
        sid = f"usr_{user['user_id']}"
        r = as_user(user).post("/api/presence/heartbeat", json={"sessionId": sid, "path": "/"},
                               headers={"x-session-id": sid})
        assert r.status_code == 200, r.get_json()
        flask_api._invalidate_presence_cache()
        return r.get_json()

    def roster_id(user):
        return flask_api._public_presence_id(f"usr_{user['user_id']}")

    c.as_user, c.beat, c.roster_id, c.mod = as_user, beat, roster_id, flask_api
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


def test_friend_is_kept_by_account_through_a_rename(api):
    api.beat(ALICE)
    api.beat(BOB)
    r = api.as_user(ALICE).post("/api/user/friends", json={"username": "bob", "id": api.roster_id(BOB)})
    assert r.get_json()["friends"] == ["bob"]
    assert _sql("SELECT user_id, friend_user_id FROM user_friends") == [(ALICE["user_id"], BOB["user_id"])]

    api.beat({**BOB, "username": "robert"})   # Bob renames
    assert api.as_user(ALICE).get("/api/user/friends").get_json()["friends"] == ["robert"]
    online = api.as_user(ALICE).get("/api/presence/online").get_json()
    assert [f["username"] for f in online["friends_online"]] == ["robert"]

    r = api.as_user(ALICE).delete("/api/user/friends", json={"username": "robert"})
    assert r.get_json()["friends"] == []


def test_a_shared_name_needs_the_roster_id(api):
    api.beat(ALICE)
    api.beat(BOB)
    api.beat(BOB2)
    r = api.as_user(ALICE).post("/api/user/friends", json={"username": "bob"})
    assert r.status_code == 404   # two "bob"s online: never guess
    r = api.as_user(ALICE).post("/api/user/friends", json={"username": "bob", "id": api.roster_id(BOB2)})
    assert r.status_code == 200
    assert _sql("SELECT friend_user_id FROM user_friends") == [(BOB2["user_id"],)]


def test_cannot_friend_yourself(api):
    api.beat(ALICE)
    r = api.as_user(ALICE).post("/api/user/friends", json={"username": "alice", "id": api.roster_id(ALICE)})
    assert r.status_code == 400


def test_wave_and_wave_back_go_by_account_and_tab(api):
    api.beat(ALICE)
    api.beat(BOB)
    sid_alice = f"usr_{ALICE['user_id']}"
    r = api.as_user(ALICE).post("/api/presence/wave", headers={"x-session-id": sid_alice},
                                json={"toUsername": "bob", "toSessionId": api.roster_id(BOB)})
    assert r.status_code == 200, r.get_json()
    assert _sql("SELECT from_user_id, to_user_id FROM user_waves") == [(ALICE["user_id"], BOB["user_id"])]

    # Bob renames before his next heartbeat, which delivers the wave
    waves = api.beat({**BOB, "username": "robert"})["pending_waves"]
    sid_bob = f"usr_{BOB['user_id']}"
    assert [(w["fromUsername"], w["fromDisplayName"], w["toUsername"]) for w in waves] == [("alice", "Alice", "robert")]
    assert waves[0]["fromSessionId"] == api.roster_id(ALICE)
    assert api.as_user(BOB).get("/api/presence/waves", headers={"x-session-id": sid_bob}).get_json()["waves"] == []

    # Waving back uses the sender's roster id from the wave
    r = api.as_user(BOB).post("/api/presence/wave", headers={"x-session-id": sid_bob},
                              json={"toUsername": waves[0]["fromUsername"], "toSessionId": waves[0]["fromSessionId"]})
    assert r.status_code == 200
    back = api.as_user(ALICE).get("/api/presence/waves", headers={"x-session-id": sid_alice}).get_json()["waves"]
    assert [w["fromUsername"] for w in back] == ["robert"]


def test_wave_at_someone_gone_is_refused(api):
    api.beat(ALICE)
    r = api.as_user(ALICE).post("/api/presence/wave", json={"toUsername": "nobody", "toSessionId": "p_missing"})
    assert r.status_code == 404


def test_old_tables_are_converted(api):
    _sql("CREATE TABLE unified_accounts (unified_user_id VARCHAR(128) PRIMARY KEY, primary_username VARCHAR(255), "
         "primary_avatar VARCHAR(512), primary_email VARCHAR(255), primary_provider VARCHAR(32), "
         "created_at INTEGER, updated_at INTEGER)")
    for uid, name in ((BOB["user_id"], "Bob"), ("444", "twin"), ("555", "twin")):
        _sql("INSERT INTO unified_accounts (unified_user_id, primary_username) VALUES (?, ?)", (uid, name))
    _sql("CREATE TABLE user_friends (user_id VARCHAR(64) NOT NULL, friend_username VARCHAR(255) NOT NULL, "
         "created_at INTEGER NOT NULL, PRIMARY KEY (user_id, friend_username))")
    for name in ("bob", "twin", "ghost"):
        _sql("INSERT INTO user_friends VALUES (?, ?, 5)", (ALICE["user_id"], name))
    _sql("CREATE TABLE user_waves (id VARCHAR(64) PRIMARY KEY, from_username VARCHAR(255) NOT NULL, "
         "from_display_name VARCHAR(255) NOT NULL, from_avatar_url TEXT, to_username VARCHAR(255) NOT NULL, "
         "to_display_name VARCHAR(255), to_session_id VARCHAR(64), status VARCHAR(32), created_at INTEGER NOT NULL, "
         "expires_at INTEGER NOT NULL)")

    assert api.as_user(ALICE).get("/api/user/friends").get_json()["friends"] == ["bob"]
    # "twin" is two accounts and "ghost" none: both stay behind in the legacy table
    assert _sql("SELECT friend_user_id, created_at FROM user_friends") == [(BOB["user_id"], 5)]
    assert len(_sql("SELECT * FROM user_friends_legacy")) == 3

    api.beat(ALICE)
    api.as_user(ALICE).get("/api/presence/waves", headers={"x-session-id": f"usr_{ALICE['user_id']}"})
    cols = [r[1] for r in _sql("PRAGMA table_info(user_waves)")]
    assert "to_user_id" in cols and "from_username" not in cols
