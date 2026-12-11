"""Drop Bot island panel (bots/cogs/dropbot): the compact status card and its buttons."""

import asyncio

import discord
import pytest

from bots.cogs.dropbot import status as st
from bots.cogs.dropbot.panel import IslandPanelView
from bots.cogs.dropbot.status import _build_panel_embed, _embed_signature, _format_game_time, _inline_names

VILLAGERS = ["Mott", "Tex", "Marshal", "Vic", "Erik", "Maple", "Lucky", "Bettina", "Megan", "Chai"]


@pytest.fixture(autouse=True)
def _no_db_or_cdn(monkeypatch):
    async def info(_island, ttl=60.0):
        return {"description": "Subscriber-only treasure island\nfor pink items.", "type": "Pink Island", "map_url": "https://x/map.png"}

    monkeypatch.setattr(st, "_get_island_db_info_async", info)


def _build(status):
    return asyncio.run(_build_panel_embed("Adhika", status))


def _status(**kw):
    base = {"is_running": True, "is_dodo_valid": True, "villagers": VILLAGERS, "visitors": [],
            "game_time": "05:57 (2026-10-05)", "is_nooks_open": True, "visitor_cap": 7}
    return {**base, **kw}


def test_online_card_is_compact():
    e = _build(_status())
    assert "Map" not in e.title and "Adhika" in e.title
    first = e.description.splitlines()[0]
    assert first == "🟢 **Open** · Dodo ready · 🕔 5:57 AM · Mon, Oct 5 · 🛒 Nook's open"
    assert "-# Subscriber-only treasure island for pink items." in e.description
    assert [f.name for f in e.fields][:2] == ["🏡 Villagers (10/10)", "🧳 Visitors (0/7)"]
    assert e.fields[0].value.startswith("Mott · Tex · Marshal")
    assert e.fields[1].value == "7 slots open"
    assert e.timestamp is None  # the relative "Updated" line is the only time shown
    assert e.footer.text == st.PANEL_FOOTER_TEXT


def test_refreshing_and_offline_states():
    refreshing = _build(_status(is_dodo_valid=False))
    assert refreshing.description.startswith("🟡 **Online** · Dodo refreshing")
    assert refreshing.color.value == st.PANEL_EMBED_COLOR_WARN

    offline = _build(_status(is_running=False))
    assert offline.description.splitlines()[0] == "🔴 **Offline**"
    assert offline.fields[1].value == "—"
    assert offline.color.value == st.PANEL_EMBED_COLOR_ERR


def test_no_status_and_visitors_listed():
    assert _build(None).description.startswith("🔴 **Offline**")
    e = _build(_status(visitors=["Ann", "Bo"]))
    assert e.fields[1].value == "Ann · Bo\n-# 5 slots open"


def test_signature_ignores_the_updated_time():
    a, b = _build(_status()), _build(_status())
    b.set_field_at(2, name=b.fields[2].name, value=b.fields[2].value.replace("<t:", "<t:1"), inline=False)
    assert _embed_signature(a) == _embed_signature(b)


@pytest.mark.parametrize("raw, shown", [
    ("05:57 (2026-10-05)", "5:57 AM · Mon, Oct 5"),
    ("17:12", "5:12 PM"),
    ("00:03 (2026-02-30)", "12:03 AM"),
    ("soon", "soon"),
])
def test_format_game_time(raw, shown):
    assert _format_game_time(raw) == shown


def test_inline_names_caps():
    assert _inline_names([]) == "*None*"
    assert _inline_names(["a", "b", "c"], cap=2) == "a · b *+1 more*"


def _buttons(view):
    items = [getattr(c, "item", c) for c in view.children]
    return {(b.label or ""): b for b in items}


def test_view_buttons_by_state():
    async def build(status):
        return IslandPanelView("Adhika", status)

    online = _buttons(asyncio.run(build(_status())))
    assert online["Get Dodo"].style is discord.ButtonStyle.success
    assert online["Drop Items"].style is discord.ButtonStyle.secondary
    assert {"Page", "Map", "Guide"} <= online.keys()

    offline = _buttons(asyncio.run(build(_status(is_running=False))))
    assert offline["Bot Offline"].disabled
    assert offline["Drop Items"].disabled and offline["Inject Villager"].disabled
    assert not offline["Search Catalog"].disabled

    outage = _buttons(asyncio.run(build(_status(is_running=False, monitoring_outage=True))))
    assert not outage["Drop Items"].disabled
