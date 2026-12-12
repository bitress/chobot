"""Waves are stored by account id, so renames and look-alike names don't break them. The friends
feature is gone from the site; its stored lists are kept for the data export and account deletion."""

import pytest

from utils import database
from utils.config import Config
from utils.database import connect_db

ALICE = {"user_id": "111111111111111111", "username": "alice", "nickname": "Alice", "avatar": "https://cdn/a.png"}
BOB = {"user_id": "u_patreon_222", "username": "bob", "nickname": "Bob", "avatar": "https://cdn/b.png"}
BOB2 = {"user_id": "333333333333333333", "username": "bob", "nickname": "Other Bob", "avatar": ""}


@pytest.fixture()
def api(tmp_path, monkeypatch):

    from api import flask_api
    monkeypatch.setattr(flask_api, "_friends_table_ready", False)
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


def _sql(sql, params=()):
    conn = connect_db()
    try:
        rows = [tuple(r) for r in conn.execute(sql, params).fetchall()]
        conn.commit()
        return rows
    finally:
        conn.close()


def test_friends_are_no_longer_served(api):
    api.beat(ALICE)
    assert api.as_user(ALICE).get("/api/user/friends").status_code == 404
    assert "friends_online" not in api.as_user(ALICE).get("/api/presence/online").get_json()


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


def test_old_friends_table_is_converted(scratch_db, api):
    for uid, name in ((BOB["user_id"], "Bob"), ("444", "twin"), ("555", "twin")):
        _sql("INSERT INTO unified_accounts (unified_user_id, primary_username, primary_provider, created_at, updated_at) "
             "VALUES (%s, %s, 'discord', 0, 0)", (uid, name))
    # An older database: friends keyed by username (the old waves layout is the migration's job)
    _sql("DROP TABLE user_friends")
    _sql("CREATE TABLE user_friends (user_id VARCHAR(64) NOT NULL, friend_username VARCHAR(255) NOT NULL, "
         "created_at INTEGER NOT NULL, PRIMARY KEY (user_id, friend_username))")
    for name in ("bob", "twin", "ghost"):
        _sql("INSERT INTO user_friends VALUES (%s, %s, 5)", (ALICE["user_id"], name))

    conn = connect_db()
    try:
        assert sorted(api.mod._friend_names(conn, 0, ALICE["user_id"])) == ["bob"]
    finally:
        conn.close()
    # "twin" is two accounts and "ghost" none: both stay behind in the legacy table
    assert _sql("SELECT friend_user_id, created_at FROM user_friends") == [(BOB["user_id"], 5)]
    assert len(_sql("SELECT * FROM user_friends_legacy")) == 3
