"""ChoBait honeypot (bots/cogs/chobait_cog.py): config storage, templates, exemptions."""

from datetime import datetime, timezone
from types import SimpleNamespace

import discord
import pytest

from bots.cogs import chobait_cog as cb
from utils import database
from utils.config import Config
from utils.database import connect_db


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from utils import settings_store
    with connect_db() as conn:
        settings_store.put(conn, "autoreply_enabled", "1")
    yield


def test_config_roundtrip_and_update(db):
    cfg = cb._default_config()
    cfg.update(channels=[111], log_channel=222, action="ban", options=["no_dm", "bogus"])
    cb.save_config(42, cfg)
    cfg["count"] = 3
    cb.save_config(42, cfg)

    loaded = cb.load_all_configs()
    assert list(loaded) == [42]          # other settings rows are ignored
    got = loaded[42]
    assert got["channels"] == [111] and got["log_channel"] == 222
    assert got["action"] == "ban" and got["count"] == 3
    assert got["options"] == ["no_dm"]   # unknown options dropped


def test_default_action_is_ban():
    assert cb._default_config()["action"] == "ban"
    assert cb._normalize(None)["action"] == "ban"


def test_prune_deleted_channel():
    cfg = cb._normalize({"channels": [1, 2], "log_channel": 3, "warning_messages": {"1": 10, "2": 20}})
    assert cb.prune_channel(cfg, 1)
    assert cfg["channels"] == [2] and cfg["warning_messages"] == {"2": 20}
    assert cb.prune_channel(cfg, 3) and cfg["log_channel"] is None
    assert not cb.prune_channel(cfg, 99)


def test_normalize_repairs_bad_values():
    cfg = cb._normalize({"action": "nuke", "channels": ["1", "2", "3", "4"], "messages": {"dm": "hi"}})
    assert cfg["action"] == "ban"   # unknown actions fall back to ban (82cf312)
    assert cfg["channels"] == [1, 2, 3]
    assert cfg["messages"] == {"warning": "", "dm": "hi", "log": ""}


def test_render_and_defaults():
    cfg = cb._normalize({"action": "kick"})
    assert cb.message_text(cfg, "log") == cb.DEFAULT_LOG
    out = cb.render(cb.DEFAULT_WARNING, {"action:text": "kicked"})
    assert "**kicked**" in out and "{{" not in out


def test_placeholder_values_cover_default_templates():
    guild = SimpleNamespace(id=1, name="ChoPaeng")
    user = SimpleNamespace(id=9, mention="<@9>", name="spam", global_name=None,
                           created_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    channel = SimpleNamespace(mention="<#5>", jump_url="https://discord.com/channels/1/5")
    values = cb.placeholder_values(cb._default_config(), guild, user, channel)
    for kind in ("warning", "dm", "log"):
        assert "{{" not in cb.render(cb.message_text(cb._default_config(), kind), values), kind


def test_validate_message():
    assert cb.validate_message("dm", "") is None
    assert "characters" in cb.validate_message("dm", "too short")
    assert "must include" in cb.validate_message("log", "x" * 40)
    assert cb.validate_message("log", "{{user:id}} got caught in the honeypot") is None


def _member(**perms):
    guild = SimpleNamespace(owner_id=1)
    return SimpleNamespace(id=2, bot=False, guild=guild, roles=[SimpleNamespace(id=77)],
                           guild_permissions=discord.Permissions(**perms))


def test_exemptions():
    cfg = cb._default_config()
    assert cb.is_exempt(_member(), cfg) is None
    assert cb.is_exempt(_member(administrator=True), cfg) == "administrator"
    assert cb.is_exempt(_member(manage_messages=True), cfg) == "moderator"
    cfg["exempt_roles"] = [77]
    assert cb.is_exempt(_member(), cfg) == "exempt role"
    owner = _member()
    owner.id = 1
    assert cb.is_exempt(owner, cb._default_config()) == "server owner"


@pytest.mark.asyncio
async def test_modals_build():
    guild = SimpleNamespace(get_channel=lambda _id: None, get_role=lambda _id: None)
    setup = cb.SetupModal(None, guild, cb._default_config())
    assert len(setup.children) == 5
    msgs = cb.MessagesModal(None, cb._default_config())
    assert len(msgs.children) == 3


@pytest.mark.asyncio
async def test_counter_view_label():
    cfg = cb._normalize({"action": "softban", "count": 1234})
    (button,) = cb.counter_view(cfg).children
    assert button.label == "Kicks: 1,234" and button.disabled


def test_load_config_reads_db(db):
    assert cb.load_config(77) == cb._default_config()       # no row yet
    cb.save_config(77, cb._normalize({"channels": [5], "action": "kick"}))
    assert cb.load_config(77)["channels"] == [5]


@pytest.mark.asyncio
async def test_cog_follows_db_changes(db):
    cog = cb.ChoBaitCog(SimpleNamespace(intents=SimpleNamespace(message_content=False)))
    cb.save_config(88, cb._normalize({"channels": [5], "action": "kick"}))
    await cog.reload()
    assert cog.configs[88]["channels"] == [5]

    # Someone edits the row directly in the DB: the cog sees it on the next read.
    cb.save_config(88, cb._normalize({"channels": [6], "action": "ban", "count": 4}))
    assert (await cog.config(88))["channels"] == [6]
    assert (await cog.bump_count(88))["count"] == 5
    assert cb.load_config(88)["count"] == 5

    # A modal saving an older copy keeps the DB's count.
    stale = cb._normalize({"channels": [6], "count": 0})
    await cog.store(88, stale, keep_count=True)
    assert cb.load_config(88)["count"] == 5
