"""Mod Console > Users: each account's subscription (list column, detail, live check)."""

import json
import time

import pytest
from flask import Flask

from utils import database
from utils.config import Config

SUB = "712983261684432897"       # Discord, ChoColate role (by role ID)
BOOST = "811111111111111111"     # Discord, Server Booster only
FREE = "822222222222222222"      # Discord, no tier
WEB = "cp_usr_web"               # website-only, Patreon ChoSoup confirmed today
STALE = "cp_usr_stale"           # website-only, Twitch tier last confirmed a week ago
CHOCOLATE_ROLE = "1039516557405081601"
BOOSTER_ROLE = "760256226448638006"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(Config, "DASHBOARD_SECRET", "s3cret", raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    from api import admin_users, control_panel
    from utils import unified_auth
    from utils.unified_auth import _ensure_unified_auth_tables

    # The link columns are added once per process; this test's fresh database needs them again
    monkeypatch.setattr(unified_auth, "_link_columns_ready", False)
    monkeypatch.setattr(unified_auth, "_link_columns_retry_at", 0)

    now = int(time.time())
    conn = database.connect_db()
    _ensure_unified_auth_tables(conn)
    for uid, provider, pid, roles, checked in (
        (SUB, "discord", SUB, [CHOCOLATE_ROLE], None),
        (BOOST, "discord", BOOST, [BOOSTER_ROLE], None),
        (FREE, "discord", FREE, [], None),
        (WEB, "patreon", "p1", ["ChoSoup"], now - 600),
        (STALE, "twitch", "t1", ["ChoTato Club"], now - 7 * 86400),
    ):
        conn.execute("INSERT INTO unified_accounts VALUES (?, 'name', NULL, NULL, ?, 1, 1)", (uid, provider))
        conn.execute(
            "INSERT INTO user_provider_links (provider, provider_user_id, unified_user_id, roles_json, tier_checked_at, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, 1)",
            (provider, pid, uid, json.dumps(roles), checked))
    conn.commit()
    conn.close()

    admin = {"user_id": "1", "is_admin": True}
    monkeypatch.setattr(control_panel, "_get_current_user", lambda: admin)
    monkeypatch.setattr(admin_users, "_get_current_user", lambda: admin)
    app = Flask(__name__)
    app.register_blueprint(admin_users.admin_users_bp)
    yield app.test_client(), now
    database.get_engine.cache_clear()


def test_list_shows_tier_and_filters_subscribers(env):
    c, _ = env
    rows = {u["id"]: u["subscription"] for u in c.get("/api/control-panel/users?limit=50").get_json()["users"]}
    assert rows[SUB] == {"tier": "ChoColate", "level": 2, "platform": "patreon", "booster": False}
    assert rows[BOOST] == {"tier": None, "level": 0, "platform": None, "booster": True}
    assert rows[FREE]["tier"] is None
    assert rows[WEB]["tier"] == "ChoSoup"
    assert rows[STALE]["tier"] is None  # a week-old Twitch tier no longer counts on the site
    subs = c.get("/api/control-panel/users?sub=1").get_json()["users"]
    assert sorted(u["id"] for u in subs) == sorted([SUB, WEB])


def test_detail_lists_sources(env):
    c, now = env
    sub = c.get(f"/api/control-panel/users/{STALE}").get_json()["subscription"]
    assert sub["tier"] is None
    assert sub["sources"] == [{
        "provider": "twitch", "tiers": ["ChoTato Club"], "booster": False, "current": False,
        "checked_at": now - 7 * 86400,
    }]
    d = c.get(f"/api/control-panel/users/{SUB}").get_json()["subscription"]
    assert d["sources"][0]["provider"] == "discord" and d["sources"][0]["live"] is False


def test_live_check_reads_discord_and_saves(env, monkeypatch):
    c, _ = env
    from utils import discord_membership as dm

    # They upgraded to ChoSoup on Discord since their last visit
    monkeypatch.setattr(dm, "fetch_guild_member_snapshot", lambda uid: {"roles": ["1031974843656192080"]})
    data = c.post(f"/api/control-panel/users/{SUB}/subscription").get_json()
    assert data["tier"] == "ChoSoup" and data["in_server"] is True and data["unavailable"] == []
    assert data["sources"][0]["live"] is True and data["sources"][0]["checked_at"] == data["checked_at"]
    # Saved, so the list shows it too
    rows = {u["id"]: u for u in c.get("/api/control-panel/users").get_json()["users"]}
    assert rows[SUB]["subscription"]["tier"] == "ChoSoup"


def test_live_check_left_server_and_discord_down(env, monkeypatch):
    c, _ = env
    from utils import discord_membership as dm

    def gone(uid):
        raise dm.DiscordNotGuildMember("left")

    monkeypatch.setattr(dm, "fetch_guild_member_snapshot", gone)
    data = c.post(f"/api/control-panel/users/{SUB}/subscription").get_json()
    assert data["tier"] is None and data["in_server"] is False

    def down(uid):
        raise dm.DiscordMembershipUnavailable("timeout")

    monkeypatch.setattr(dm, "fetch_guild_member_snapshot", down)
    data = c.post(f"/api/control-panel/users/{SUB}/subscription").get_json()
    # Falls back to the stored roles, which were left alone when they left
    assert data["tier"] == "ChoColate" and data["unavailable"] == ["discord"] and data["in_server"] is None


def test_live_check_rechecks_patreon(env, monkeypatch):
    c, _ = env
    from utils import provider_auth
    from utils.unified_auth import set_link_tiers

    calls = []

    def recheck(uid, force=False):
        calls.append((uid, force))
        set_link_tiers("patreon", "p1", [], checked_at=int(time.time()))  # their pledge ended
        return provider_auth.TierRefresh()

    monkeypatch.setattr(provider_auth, "refresh_linked_tiers", recheck)
    data = c.post(f"/api/control-panel/users/{WEB}/subscription").get_json()
    assert calls == [(WEB, True)]
    assert data["tier"] is None and data["in_server"] is None


def test_unknown_account_404(env):
    c, _ = env
    assert c.post("/api/control-panel/users/nobody/subscription").status_code == 404
