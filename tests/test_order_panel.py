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


# ── Order tracker, DMs and other replies ──────────────────────────────────────

def _built(fn):
    async def build():
        return fn()
    return asyncio.run(build())


def _btns(view):
    return {b.label: b for b in view.walk_children() if isinstance(b, discord.ui.Button)}


def test_order_card_queued():
    data = {"status": "queued", "queue_position": 3, "estimated_minutes": 12, "start_position": 5, "now_serving": "Ily"}
    c = ob.order_card_content(data, "web_1", "2 × Gold Nugget")
    header = c.blocks[0].splitlines()
    assert header[0] == "## ⏳ Order in the queue"
    assert header[1] == "Position **#3** in line · about **12 min**."
    assert "**2** people are ahead of you." in header[2]
    assert header[-1] == "✈️ Now serving · Ily"
    assert c.blocks[1] == "**Queued** → Preparing → Gate open → Picked up"
    assert c.blocks[2] == "**🎒 Pocket**\n2 × Gold Nugget"
    assert c.footer.endswith("Order web_1") and c.thumbnail is None


def test_order_card_ready_has_code_and_dodo_gif():
    c = ob.order_card_content({"status": "ready", "dodo_code": "ABCDE", "gate_closes_at": 1700000000}, "web_1")
    assert "# `ABCDE`" in c.blocks[0] and "<t:1700000000:R>" in c.blocks[0]
    assert c.thumbnail == ob.DODO_GIF
    assert c.blocks[1] == "~~Queued~~ → ~~Preparing~~ → **Gate open** → Picked up"
    card = _built(lambda: ob.build_order_card({"status": "ready", "dodo_code": "ABCDE"}, "web_1"))
    assert isinstance(card.children[0].children[0], discord.ui.Section)


@pytest.mark.parametrize("status, title, color", [
    ("completed", "## ✅ Order complete", ob.PANEL_EMBED_COLOR),
    ("cancelled", "## 🚫 Order cancelled", ob.PANEL_EMBED_COLOR_WARN),
    ("error", "## ⚠️ Order ended", ob.PANEL_EMBED_COLOR_ERR),
])
def test_order_card_ended(status, title, color):
    c = ob.order_card_content({"status": status}, "web_1", extra=("**⚠️ Heads up**\nx",))
    assert c.blocks[0].startswith(title) and c.color == color and c.blocks[-1] == "**⚠️ Heads up**\nx"


def test_order_card_connection_lost():
    c = ob.order_card_content({"status": "queued"}, "web_1", connection_lost=True)
    assert "📡 Can't reach the Order Bot right now. Still trying…" in c.blocks


def test_tracker_view_cancel_needs_two_taps():
    content = ob.order_card_content({"status": "queued"}, "web_1")
    cancelled = []
    cog = SimpleNamespace(cancel_order=lambda i, oid, s: cancelled.append(oid) or asyncio.sleep(0))
    view = _built(lambda: ob.OrderTrackerView(cog, 42, "web_1", "pocket", content))
    assert set(_btns(view)) == {"Refresh", "Cancel order"}

    edits = []

    async def edit_message(view):
        edits.append(view)

    async def defer():
        pass

    interaction = SimpleNamespace(user=SimpleNamespace(id=42),
                                  response=SimpleNamespace(edit_message=edit_message, defer=defer))
    asyncio.run(view.cancel(interaction))
    assert cancelled == [] and view.cancel_button.label == "Tap again to cancel" and edits == [view]
    asyncio.run(view.cancel(interaction))
    assert cancelled == ["web_1"]


def test_tracker_view_is_owner_only():
    content = ob.order_card_content({"status": "queued"}, "web_1")
    view = _built(lambda: ob.OrderTrackerView(SimpleNamespace(), 42, "web_1", "", content))
    sent = []

    async def send_message(text, ephemeral):
        sent.append(text)

    stranger = SimpleNamespace(user=SimpleNamespace(id=7), response=SimpleNamespace(send_message=send_message))
    assert asyncio.run(view.interaction_check(stranger)) is False and sent == ["This order isn't yours."]


def test_reorder_view_button():
    content = ob.order_card_content({"status": "error"}, "web_1")
    view = _built(lambda: ob.ReorderView(SimpleNamespace(), 42, "web_1", content))
    assert _btns(view)["Reorder same pocket"].style is discord.ButtonStyle.success


def test_guide_and_error_cards():
    guide = _built(ob.build_guide_card)
    assert "How the Order Bot works" in [c.content for c in guide.walk_children() if isinstance(c, discord.ui.TextDisplay)][0]
    assert _btns(guide)["Web Order Bot"].url == ob.WEB_ORDER_URL
    err = _built(lambda: ob._err_card("Nope.", hint="Do this.", links=(("Go", "📜", "https://x/y"),)))
    texts = [c.content for c in err.walk_children() if isinstance(c, discord.ui.TextDisplay)]
    assert texts[0] == "## ❌ Something's off\nNope." and texts[1] == "**What to do**\nDo this."
    assert err.children[0].accent_colour == ob.PANEL_EMBED_COLOR_ERR and _btns(err)["Go"].url == "https://x/y"


def test_swap_opens_a_new_message_over_a_card():
    sent = []

    async def followup_send(wait, **kwargs):
        sent.append(kwargs)
        return "new-message"

    interaction = SimpleNamespace(
        message=SimpleNamespace(flags=discord.MessageFlags(components_v2=True)),
        response=SimpleNamespace(is_done=lambda: True),
        followup=SimpleNamespace(send=followup_send),
    )

    async def run():
        menu = ob._OwnedView(42)
        await ob._swap(interaction, None, discord.Embed(title="pocket"), menu)
        return menu

    menu = asyncio.run(run())
    assert sent[0]["ephemeral"] is True and sent[0]["embed"].title == "pocket" and sent[0]["view"] is menu
    assert menu.message == "new-message"


def test_edit_original_card_retries_without_embed():
    calls = []

    async def edit_original_response(**kwargs):
        calls.append(set(kwargs))
        if "embed" in kwargs:
            raise discord.HTTPException(SimpleNamespace(status=400, reason="v2"), "v2")

    interaction = SimpleNamespace(edit_original_response=edit_original_response)
    asyncio.run(ob._edit_original_card(interaction, "card"))
    assert calls == [{"content", "embed", "view"}, {"view"}]
