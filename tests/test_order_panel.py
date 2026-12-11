"""Order Bot panel (bots/cogs/order_bot_cog.py): the Components V2 card and its buttons."""

import asyncio
from types import SimpleNamespace

import discord
import pytest

from bots.cogs import order_bot_cog as ob

OPEN = {"success": True, "is_running": True, "accepting_commands": True, "island_name": "Sinta"}
PAUSED = {**OPEN, "accepting_commands": False}
OFFLINE = {"success": False}
QUEUE = {"current_active_user": "Ily | Celestia",
         "orders": [{"username": "A", "estimated_minutes": 8}, {"username": "B", "estimated_minutes": 14}]}


@pytest.fixture(autouse=True)
def _island(monkeypatch):
    monkeypatch.setattr(ob, "_order_island", lambda: "Sinta")


def _view(status, queue_data=None, cog=None):
    content = ob.build_panel_content(status, queue_data or {})

    async def build():   # LayoutView needs a running loop
        return ob.OrderPanelView(cog or SimpleNamespace(), ob._bot_accepting(status), content)
    return asyncio.run(build())


def _buttons(view):
    return {b.label: b for b in view.walk_children() if isinstance(b, discord.ui.Button)}


def test_open_empty_queue():
    c = ob.build_panel_content(OPEN, {})
    assert c.header.splitlines()[:2] == ["## 📦 Order Bot — Sinta", "🟢 **Open** · no wait"]
    assert c.body == "" and c.color == ob.PANEL_EMBED_COLOR


def test_open_with_queue_and_now_serving():
    c = ob.build_panel_content(OPEN, QUEUE)
    assert c.header.splitlines()[1] == "🟢 **Open** · quiet · **2** in line · about **16 min** wait"
    assert c.body == "✈️ **Now serving** · Ily \\| Celestia"


@pytest.mark.parametrize("status, line, color", [
    (PAUSED, "🟡 **Paused** · not taking orders right now", ob.PANEL_EMBED_COLOR_WARN),
    (OFFLINE, "🔴 **Offline** · check back soon", ob.PANEL_EMBED_COLOR_ERR),
])
def test_closed_states(status, line, color):
    c = ob.build_panel_content(status, {})
    assert c.header.splitlines()[1] == line and c.color == color


def test_card_layout_open():
    view = _view(OPEN, QUEUE)
    assert len(view.children) == 1
    container = view.children[0]
    assert isinstance(container, discord.ui.Container) and container.accent_colour == ob.PANEL_EMBED_COLOR
    rows = [c for c in container.children if isinstance(c, discord.ui.ActionRow)]
    assert [[b.label for b in r.children] for r in rows] == [
        ["Start Order", "My Order", "Queue", "History"],
        ["Guide", "Web Order Bot"],
    ]
    buttons = _buttons(view)
    assert buttons["Start Order"].style is discord.ButtonStyle.success
    assert buttons["My Order"].style is discord.ButtonStyle.secondary


def test_closed_card_offers_notify():
    buttons = _buttons(_view(PAUSED))
    assert buttons["Notify me when open"].custom_id == "orderbot:notify"


def test_registered_card_is_persistent():
    # The cog_load card: bot.add_view() needs every interactive item to carry a custom_id.
    view = _view(OFFLINE)
    assert view.is_persistent()
    ids = {b.custom_id for b in _buttons(view).values() if b.custom_id}
    assert ids == {"orderbot:start", "orderbot:myorder", "orderbot:queue", "orderbot:history",
                   "orderbot:guide", "orderbot:notify"}


def test_buttons_call_the_cog():
    calls = []

    async def record(interaction):
        calls.append(interaction)

    cog = SimpleNamespace(open_pocket=record, show_my_order=record, show_queue=record,
                          show_history=record, subscribe_open_ping=record)
    view = _view(PAUSED, cog=cog)
    for label in ("Start Order", "My Order", "Queue", "History", "Notify me when open"):
        asyncio.run(_buttons(view)[label].callback("i"))
    assert calls == ["i"] * 5


def test_is_order_panel_message():
    v2 = SimpleNamespace(embeds=[], components=[
        SimpleNamespace(custom_id=None, children=[SimpleNamespace(custom_id="orderbot:start")])])
    assert ob.is_order_panel_message(v2)
    legacy = SimpleNamespace(embeds=[SimpleNamespace(title="📦 Order Bot — Sinta")], components=[object()])
    assert ob.is_order_panel_message(legacy)
    assert not ob.is_order_panel_message(SimpleNamespace(embeds=[], components=[]))


# ── Queue reply ───────────────────────────────────────────────────────────────

def _queue_card(data, viewer=None):
    async def build():
        return ob.build_queue_card(data, viewer, 1700000000)
    return asyncio.run(build())


def _texts(view):
    return [c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)]


def test_queue_card_with_viewer_in_line():
    data = {"current_active_user": "Ily | Celestia", "orders": [
        {"queue_position": 1, "username": "Puffin", "status": "preparing", "estimated_minutes": 8},
        {"queue_position": 2, "username": "Ann", "user_id": "42", "estimated_minutes": 14},
    ]}
    header, rows, footer = _texts(_queue_card(data, SimpleNamespace(id=42, display_name="Ann")))
    assert header.splitlines() == [
        "## 📋 Order Queue",
        "**2** in line · a new order waits about **16 min**",
        "📍 You're **#2** in line",
        "✈️ Now serving · Ily \\| Celestia",
    ]
    assert rows.splitlines() == ["`#1` 🛠️ Puffin · ~8 min", "`#2` ⏳ Ann · ~14 min  ← **you**"]
    assert footer == "-# Only you can see this · updated <t:1700000000:R>"


def test_queue_card_long_line_is_capped():
    data = {"orders": [{"queue_position": i, "username": f"U{i}"} for i in range(1, 31)]}
    rows = _texts(_queue_card(data))[1]
    assert rows.count("`#") == ob.QUEUE_CARD_ROWS and rows.endswith("…and 10 more")


@pytest.mark.parametrize("data, text, color", [
    ({"orders": []}, "The queue is empty", ob.PANEL_EMBED_COLOR),
    ({"success": False, "error": "timeout"}, "isn't reachable", ob.PANEL_EMBED_COLOR_WARN),
])
def test_queue_card_empty_and_unreachable(data, text, color):
    card = _queue_card(data)
    assert text in _texts(card)[0] and card.children[0].accent_colour == color
