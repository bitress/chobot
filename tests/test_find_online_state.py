"""Find results and the Find Station panel: Sub Island online state and the V2 card (bots/discord_command_bot.py)."""

import pytest

from bots.discord_command_bot import island_online_state


@pytest.mark.parametrize("payload, state", [
    # What /api/islands sends the bot (signed out): Sub Island status is masked, bot_online is not.
    ({"status": "SUB ONLY", "bot_online": True}, True),
    ({"status": "SUB ONLY", "bot_online": False}, False),
    ({"status": "REFRESHING", "bot_online": True}, True),
    ({"status": "OFFLINE", "bot_online": False}, False),
    # Dashboard payloads carry discord_bot_online, which wins when set.
    ({"discord_bot_online": False, "bot_online": True}, False),
    ({"discord_bot_online": None, "bot_online": True}, True),
    # No flag at all: fall back to status.
    ({"status": "ONLINE"}, True),
    ({"status": "REFRESHING"}, True),
    ({"status": "OFFLINE"}, False),
    ({"status": "SUB ONLY"}, None),
    ({}, None),
    (None, None),
])
def test_island_online_state(payload, state):
    assert island_online_state(payload) is state


# ── Find Station card ─────────────────────────────────────────────────────────

import asyncio  # noqa: E402

import discord  # noqa: E402

from bots.discord_command_bot import FIND_PANEL_FALLBACK_ICON, FindPanelView  # noqa: E402

STATS = {"items": 12343, "villagers": 273, "islands_online": 20, "islands_total": 20, "updated_ts": 1700000000}


def _card(**kw):
    async def build():   # LayoutView needs a running loop
        return FindPanelView(**kw)
    return asyncio.run(build())


def test_find_card_layout():
    view = _card(stats=STATS, guild_icon="https://x/icon.png")
    (container,) = view.children
    assert isinstance(container, discord.ui.Container)
    section = container.children[0]
    assert isinstance(section, discord.ui.Section) and section.accessory.media.url == "https://x/icon.png"
    texts = [c.content for c in container.children if isinstance(c, discord.ui.TextDisplay)]
    assert texts[0] == ("📦 **12,343** items · 🐾 **273** villagers · 🏝️ **20/20** islands online\n"
                        "-# Data updated <t:1700000000:R>")
    (row,) = [c for c in container.children if isinstance(c, discord.ui.ActionRow)]
    assert [b.label for b in row.children] == ["Search", "Items", "Villagers", "Random"]


def test_registered_find_card_is_persistent():
    view = _card()   # what setup_hook registers: no stats, fallback icon
    assert view.is_persistent()
    assert view.children[0].children[0].accessory.media.url == FIND_PANEL_FALLBACK_ICON
    ids = {getattr(b, "custom_id", None) for b in view.walk_children() if isinstance(b, discord.ui.Button)}
    assert ids == {"find_panel_btn_search", "find_panel_btn_items", "find_panel_btn_villagers", "find_panel_btn_random"}
