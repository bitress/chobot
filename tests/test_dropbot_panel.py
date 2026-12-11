"""Drop Bot island panel (bots/cogs/dropbot): the Components V2 status card and its buttons."""

import asyncio
from types import SimpleNamespace

import discord
import pytest

from bots.cogs.dropbot import status as st
from bots.cogs.dropbot.panel import IslandPanelView, build_island_panel, is_island_panel_message
from bots.cogs.dropbot.status import _format_game_time, _inline_names, _panel_content, _panel_signature

VILLAGERS = ["Mott", "Tex", "Marshal", "Vic", "Erik", "Maple", "Lucky", "Bettina", "Megan", "Chai"]
MAP_URL = "https://x/map.png"


@pytest.fixture(autouse=True)
def _no_db_or_cdn(monkeypatch):
    info = {"description": "Subscriber-only treasure island\nfor pink items.", "type": "Pink Island", "map_url": MAP_URL}

    async def fake_info(_island, ttl=60.0):
        return dict(info)

    monkeypatch.setattr(st, "_get_island_db_info_async", fake_info)
    return info


def _status(**kw):
    base = {"is_running": True, "is_dodo_valid": True, "villagers": VILLAGERS, "visitors": [],
            "game_time": "05:57 (2026-10-05)", "is_nooks_open": True, "visitor_cap": 7}
    return {**base, **kw}


def _content(status):
    return asyncio.run(_panel_content("Adhika", status))


def _view(status):
    async def build():   # LayoutView needs a running loop
        return await build_island_panel("Adhika", status)
    return asyncio.run(build())


def _buttons(view):
    items = (getattr(c, "item", c) for c in view.walk_children())
    return {b.label: b for b in items if isinstance(b, discord.ui.Button)}


def test_online_content():
    c = _content(_status())
    lines = c.header.splitlines()
    assert lines[0] == "## <a:heartspin:766724170788372510> [Adhika](https://www.chopaeng.com/island/adhika)"
    assert lines[1] == "🟢 **Open** · Dodo ready · 🕔 5:57 AM · Mon, Oct 5 · 🛒 Nook's open"
    assert lines[2:] == ["🏝 **Pink Island**", "-# Subscriber-only treasure island for pink items."]
    assert c.people == (
        "**🏡 Villagers (10/10)**\nMott · Tex · Marshal · Vic · Erik · Maple · Lucky · Bettina · Megan · Chai\n"
        "**🧳 Visitors (0/7)**\n7 slots open"
    )
    assert c.footer.startswith("-# Updated <t:") and c.footer.endswith(st.PANEL_FOOTER_TEXT)
    assert c.color == st.PANEL_EMBED_COLOR and c.thumbnail_url == MAP_URL


def test_refreshing_offline_and_no_status():
    refreshing = _content(_status(is_dodo_valid=False))
    assert refreshing.header.splitlines()[1].startswith("🟡 **Online** · Dodo refreshing")
    assert refreshing.color == st.PANEL_EMBED_COLOR_WARN

    offline = _content(_status(is_running=False))
    assert offline.header.splitlines()[1] == "🔴 **Offline**"
    assert offline.people.endswith("**🧳 Visitors (0/7)**\n—")
    assert offline.color == st.PANEL_EMBED_COLOR_ERR

    assert _content(None).header.splitlines()[1] == "🔴 **Offline**"


def test_visitors_listed():
    assert _content(_status(visitors=["Ann", "Bo"])).people.endswith("**🧳 Visitors (2/7)**\nAnn · Bo\n-# 5 slots open")


def test_layout_is_one_container_with_buttons_inside():
    view = _view(_status())
    assert len(view.children) == 1
    container = view.children[0]
    assert isinstance(container, discord.ui.Container) and container.accent_colour == st.PANEL_EMBED_COLOR
    section = container.children[0]
    assert isinstance(section, discord.ui.Section) and section.accessory.media.url == MAP_URL
    rows = [c for c in container.children if isinstance(c, discord.ui.ActionRow)]
    assert [[getattr(i, "item", i).label for i in r.children] for r in rows] == [
        ["Get Dodo", "Drop Items", "Search Catalog", "Inject Villager"],
        ["Guide", "Page", "Map"],
    ]
    assert view.content_length() < 4000


def test_no_map_means_no_section(_no_db_or_cdn, monkeypatch):
    _no_db_or_cdn["map_url"] = "not-a-url"

    async def no_map(_island, ttl=3600):
        return ""

    monkeypatch.setattr(st, "_map_url_async", no_map)
    top = _view(_status()).children[0].children[0]
    assert isinstance(top, discord.ui.TextDisplay)


def test_view_buttons_by_state():
    online = _buttons(_view(_status()))
    assert online["Get Dodo"].style is discord.ButtonStyle.success
    assert online["Drop Items"].style is discord.ButtonStyle.secondary
    assert online["Get Dodo"].custom_id == "dropbot:getdodo:Adhika"

    offline = _buttons(_view(_status(is_running=False)))
    assert offline["Bot Offline"].disabled
    assert offline["Drop Items"].disabled and offline["Inject Villager"].disabled
    assert not offline["Search Catalog"].disabled

    outage = _buttons(_view(_status(is_running=False, monitoring_outage=True)))
    assert not outage["Drop Items"].disabled


def test_signature_ignores_the_updated_time(monkeypatch):
    a = _view(_status())
    monkeypatch.setattr(st.time, "time", lambda: 1)
    b = _view(_status())
    assert _panel_signature(a) == _panel_signature(b)
    assert _panel_signature(a) != _panel_signature(_view(_status(is_dodo_valid=False)))


def _msg(components=(), embeds=()):
    return SimpleNamespace(components=list(components), embeds=list(embeds))


def test_is_island_panel_message():
    btn = SimpleNamespace(custom_id="dropbot:getdodo:Adhika")
    v2 = _msg([SimpleNamespace(custom_id=None, children=[SimpleNamespace(custom_id=None, children=[btn])])])
    assert is_island_panel_message(v2, "Adhika")
    assert not is_island_panel_message(v2, "Other")
    legacy = _msg(embeds=[SimpleNamespace(title="💗 Adhika Map")])
    assert is_island_panel_message(legacy, "adhika")
    assert not is_island_panel_message(_msg(), "Adhika")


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


def test_view_class_is_layout():
    assert issubclass(IslandPanelView, discord.ui.LayoutView)
