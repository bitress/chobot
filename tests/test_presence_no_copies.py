"""The roster reads passport facts live instead of copying them into presence rows, with the same output."""

import pytest

from utils import database
from utils.config import Config
from utils.database import connect_db

CHOCOLATE_ROLE = "1039516557405081601"
ALICE = {"user_id": "111111111111111111", "username": "alice", "nickname": "Alice", "avatar": "https://cdn/a.png",
         "roles": []}
BOB = {"user_id": "222222222222222222", "username": "bob", "nickname": "Bob", "avatar": "https://cdn/b.png",
       "roles": [CHOCOLATE_ROLE]}


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    from api import dashboard, flask_api
    from utils import user_settings
    monkeypatch.setattr(flask_api, "_PRESENCE_COLUMNS_READY", False)
    monkeypatch.setattr(flask_api, "_friends_table_ready", False)
    monkeypatch.setattr(flask_api, "_waves_table_ready", False)
    monkeypatch.setattr(user_settings, "_ready", False)
    dashboard.init_dashboard_db()
    flask_api._privacy_cache.clear()
    who = {"user": ALICE}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: who["user"])
    c = flask_api.app.test_client()

    def beat(user, fruit="Peach"):
        who["user"] = user
        sid = f"usr_{user['user_id']}"
        r = c.post("/api/presence/heartbeat", json={"sessionId": sid, "path": "/", "nativeFruit": fruit},
                   headers={"x-session-id": sid})
        assert r.status_code == 200, r.get_json()
        flask_api._invalidate_presence_cache()

    def roster(user):
        who["user"] = user
        return {r["username"]: r for r in c.get("/api/presence/online").get_json()["residents"]}

    c.beat, c.roster, c.mod = beat, roster, flask_api
    yield c
    flask_api._privacy_cache.clear()
    database.get_engine.cache_clear()


def _passport(uid, handle, public, fruit):
    conn = connect_db()
    conn.execute("INSERT INTO user_public_passports (user_id, username, is_public, show_character_and_island, "
                 "native_fruit, updated_at) VALUES (?, ?, ?, 1, ?, 'x')", (uid, handle, public, fruit))
    conn.commit()
    conn.close()


def test_roster_reads_passport_facts_live(api):
    _passport(ALICE["user_id"], "alicepass", 1, "Cherry")
    _passport(BOB["user_id"], "bobpass", 0, "Pear")   # private: its fruit stays private
    api.beat(ALICE, fruit="Apple")
    api.beat(BOB, fruit="Apple")

    people = api.roster(ALICE)
    assert (people["alice"]["nativeFruit"], people["alice"]["hasPublicPassport"], people["alice"]["passportHandle"]) == (
        "Cherry", True, "alicepass")
    # Bob's browser sends his own (private) fruit; neither it nor the passport's is shown
    assert (people["bob"]["nativeFruit"], people["bob"]["hasPublicPassport"], people["bob"]["passportHandle"]) == (
        "Peach", False, "")
    assert (people["bob"]["subTier"], people["bob"]["isSubscriber"]) == (2, True)

    # A passport change shows at once, without waiting for that member's next heartbeat
    conn = connect_db()
    conn.execute("UPDATE user_public_passports SET native_fruit = 'Orange' WHERE user_id = ?", (ALICE["user_id"],))
    conn.commit()
    conn.close()
    api.mod._invalidate_presence_cache()
    assert api.roster(BOB)["alice"]["nativeFruit"] == "Orange"


def test_subscribers_still_sort_ahead_of_members(api):
    api.beat(ALICE)
    api.beat(BOB)
    order = [r["username"] for r in api.mod.app.test_client().get("/api/presence/online").get_json()["residents"]]
    assert order.index("bob") < order.index("alice")


def test_hidden_member_shows_no_fruit_of_their_own(api):
    _passport(ALICE["user_id"], "alicepass", 1, "Cherry")
    from utils import user_settings
    conn = connect_db()
    user_settings.set_hide_presence(conn, ALICE["user_id"], True)
    conn.commit()
    conn.close()
    api.beat(ALICE, fruit="Cherry")   # her browser sends her own passport's fruit
    hidden = [r for r in api.roster(BOB).values() if r["isGuest"]]
    assert [r["nativeFruit"] for r in hidden] == ["Peach"]   # anonymous: nothing from her passport


def test_guests_keep_the_fruit_their_browser_sends(api):
    signed_in = api.mod._current_auth_user
    api.mod._current_auth_user = lambda **_: None
    r = api.mod.app.test_client().post("/api/presence/heartbeat",
                                       json={"sessionId": "guest-tab-1", "path": "/", "nativeFruit": "Coconut"})
    api.mod._current_auth_user = signed_in
    assert r.status_code == 200, r.get_json()
    api.mod._invalidate_presence_cache()
    guests = [r for r in api.roster(BOB).values() if r["isGuest"]]
    assert [g["nativeFruit"] for g in guests] == ["Coconut"]


def test_no_ip_address_is_stored(api):
    import hashlib

    api.beat(ALICE)
    api.mod._current_auth_user = lambda **_: None
    r = api.mod.app.test_client().post("/api/presence/heartbeat", json={"path": "/"},
                                       environ_base={"REMOTE_ADDR": "203.0.113.7"})
    assert r.status_code == 200, r.get_json()

    conn = connect_db()
    try:
        cols = [c[1] for c in conn.execute("PRAGMA table_info(user_online_presence)").fetchall()]
        rows = [dict(x) for x in conn.execute("SELECT * FROM user_online_presence").fetchall()]
    finally:
        conn.close()
    assert "ip_address" not in cols and "ip_hash" not in cols
    ip_digest = hashlib.sha256(b"203.0.113.7").hexdigest()
    assert len(rows) == 2
    assert not any(ip_digest[:12] in str(v) or "203.0.113.7" in str(v) for row in rows for v in row.values())
