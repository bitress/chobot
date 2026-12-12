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


# ─── Pocket builder cards ─────────────────────────────────────────────────────

@pytest.fixture
def pocket(monkeypatch):
    """A fake cog with one member's pocket; catalog lookups are switched off."""
    monkeypatch.setattr(ob, "_line_item", lambda line: None)
    monkeypatch.setattr(ob, "_line_image", lambda line: "")
    cart = ob.OrderCart()
    return SimpleNamespace(cart=lambda uid: cart, save_cart=lambda uid: None, the_cart=cart)


def _texts(view):
    return [c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)]


def test_pocket_card_empty_explains_what_to_do(pocket):
    card = ob.build_pocket_card(pocket.the_cart, "Ily | Celestia", status_line="🟢 Open · no wait")
    assert card.blocks[0] == ("## 🛒 Your order\n-# Ordering as **Ily \\| Celestia** · 🏠 Villager: none"
                              "\n-# Order Bot: 🟢 Open · no wait")
    assert card.blocks[2].startswith("**How to order**") and card.thumbnail is None


def test_pocket_card_lists_items_slots_and_notice(pocket):
    cart = pocket.the_cart
    cart.lines += [ob.OrderLine("gold nugget", 30), ob.OrderLine("Royal crown")]
    cart.villager = ("Raymond", "cat23")
    card = ob.build_pocket_card(cart, "Ily", "✅ Added **Royal crown**.")
    assert "🏠 Villager: Raymond" in card.blocks[0]
    assert card.blocks[1] == ">>> ✅ Added **Royal crown**."
    assert card.blocks[2] == "`01` Gold nugget ×30\n`02` Royal crown"
    assert card.blocks[3].startswith("🎒 **31** / 40 slots") and "⚠️ 9 slots left" not in card.blocks[3]


def test_slots_line_warns_when_nearly_full():
    cart = ob.OrderCart([ob.OrderLine("Fence", 37)])
    assert ob.slots_line(cart).endswith(" · ⚠️ 3 slots left")
    cart.lines[0].qty = 40
    assert ob.slots_line(cart).endswith(" · ⚠️ Pocket full")


def test_review_card_closed_is_amber(pocket):
    pocket.the_cart.lines.append(ob.OrderLine("Royal crown"))
    card = ob.build_review_card(pocket.the_cart, "Ily", PAUSED, {})
    assert card.blocks[0].startswith("## ✈️ Check your order\nThis pocket goes to **Sinta**.")
    assert "🔴 Not taking orders" in card.blocks[2] and card.color == ob.PANEL_EMBED_COLOR_WARN
    assert ob.build_review_card(pocket.the_cart, "Ily", OPEN, QUEUE).color == ob.PANEL_EMBED_COLOR


def test_card_from_embed():
    embed = discord.Embed(title="🔍 Results", description="**3** items\nPick one.\n\n`01` A\n`02` B")
    embed.set_thumbnail(url="https://x/a.png")
    embed.add_field(name="🎒 Pocket", value="**2** / 40 slots", inline=True)
    embed.add_field(name="🌐 Names", value="Japanese", inline=True)
    embed.add_field(name="Hex", value="`0B64`", inline=False)
    embed.add_field(name="ℹ️", value="✅ Added A.", inline=False)
    card = ob._card_from_embed(embed)
    assert card.blocks == (
        "## 🔍 Results\n**3** items\nPick one.",
        ">>> ✅ Added A.",
        "`01` A\n`02` B",
        "**🎒 Pocket** **2** / 40 slots · **🌐 Names** Japanese",
        "**Hex**\n`0B64`",
    )
    assert card.thumbnail == "https://x/a.png"


def test_fit_blocks_shortens_the_longest_block():
    blocks = ob._fit_blocks(["head", "", "\n".join(f"row {i}" for i in range(2000))], limit=500)
    assert len(blocks) == 2 and sum(map(len, blocks)) <= 500 and blocks[1].endswith("\n…")


def test_pocket_menu_is_a_card_with_its_controls(pocket):
    pocket.the_cart.lines.append(ob.OrderLine("Royal crown"))

    def build():
        menu = ob.PocketView(pocket, 42, "Ily")
        return menu, ob._MenuHost(menu, ob.build_pocket_card(pocket.the_cart, "Ily"))

    menu, host = _built(build)
    rows = [c for c in host.walk_children() if isinstance(c, discord.ui.ActionRow)]
    labels = [[getattr(i, "label", None) or i.placeholder for i in row.children] for row in rows]
    assert labels == [
        ["Find items", "Bundles", "Place order"],
        ["Tap an item to change color, quantity, or remove…"],
        ["Type a list", "Villager", "Edit quantities", "More"],
    ]
    assert host.children[0].accent_colour == ob.PANEL_EMBED_COLOR and menu._host is host
    assert all(i.view is host for row in rows for i in row.children)


def test_menu_host_checks_owner_and_stops_with_the_menu(pocket):
    def build():
        menu = ob.PocketView(pocket, 42, "Ily")
        return menu, ob._MenuHost(menu, ob.build_pocket_card(pocket.the_cart, "Ily"))

    menu, host = _built(build)
    sent = []

    async def send_message(text, ephemeral):
        sent.append(text)

    stranger = SimpleNamespace(user=SimpleNamespace(id=7), response=SimpleNamespace(send_message=send_message))
    assert asyncio.run(host.interaction_check(stranger)) is False and sent == ["This menu isn't yours."]
    menu.stop()
    assert host.is_finished()


def test_menu_host_timeout_disables_and_says_expired(pocket):
    edits = []

    async def edit_original_response(view):
        edits.append(view)

    async def run():
        menu = ob.PocketView(pocket, 42, "Ily")
        menu._orig_interaction = SimpleNamespace(edit_original_response=edit_original_response)
        host = ob._MenuHost(menu, ob.build_pocket_card(pocket.the_cart, "Ily"))
        await host.on_timeout()
        return host

    host = asyncio.run(run())
    assert edits == [host] and all(b.disabled for b in _btns(host).values())
    assert f"-# {ob.PocketView.expired_notice}" in _texts(host)


def _swap_interaction(v2: bool, edits: list):
    async def edit_message(**kwargs):
        edits.append(kwargs)

    return SimpleNamespace(
        message=SimpleNamespace(flags=discord.MessageFlags(components_v2=v2)),
        response=SimpleNamespace(is_done=lambda: False, edit_message=edit_message),
    )


def test_swap_edits_the_card_in_place(pocket):
    edits = []

    async def run():
        old = ob.PocketView(pocket, 42, "Ily")
        old_host = ob._MenuHost(old, ob.MenuCard(("old",)))
        new = ob.MoreView(old)
        await ob._swap(_swap_interaction(True, edits), old, new.embed(), new)
        return old_host, new

    old_host, new = asyncio.run(run())
    assert old_host.is_finished() and set(edits[0]) == {"view"} and edits[0]["view"] is new._host
    assert _texts(new._host)[0] == "## ⚙️ More options"


def test_swap_turns_an_embed_message_into_a_card(pocket):
    edits = []

    async def run():
        menu = ob.PocketView(pocket, 42, "Ily")
        await ob._swap(_swap_interaction(False, edits), None, ob.MenuCard(("hi",)), menu)

    asyncio.run(run())
    assert edits[0]["content"] is None and edits[0]["embed"] is None


def test_clear_needs_two_taps_and_reshows_the_card(pocket):
    pocket.the_cart.lines.append(ob.OrderLine("Royal crown"))
    edits = []

    async def run():
        parent = ob.PocketView(pocket, 42, "Ily")
        more = ob.MoreView(parent)
        first = ob._MenuHost(more, ob._card_from_embed(more.embed()))
        await more.clear.callback(_swap_interaction(True, edits))
        return more, first

    more, first = asyncio.run(run())
    assert more.clear.label == "Tap again to clear everything" and pocket.the_cart.lines
    assert first.is_finished() and edits[0]["view"] is more._host is not first


def test_edit_original_card_retries_without_embed():
    calls = []

    async def edit_original_response(**kwargs):
        calls.append(set(kwargs))
        if "embed" in kwargs:
            raise discord.HTTPException(SimpleNamespace(status=400, reason="v2"), "v2")

    interaction = SimpleNamespace(edit_original_response=edit_original_response)
    asyncio.run(ob._edit_original_card(interaction, "card"))
    assert calls == [{"content", "embed", "view"}, {"view"}]


def test_open_again_dm_card():
    card = _built(lambda: ob.build_open_again_card(55, "https://discord.com/channels/1/55"))
    texts = [c.content for c in card.walk_children() if isinstance(c, discord.ui.TextDisplay)]
    assert texts[0].startswith("## 🟢 The Order Bot is open again!\n**Sinta** is taking orders. Head to <#55>")
    assert _btns(card)["Go to the Order Bot"].url == "https://discord.com/channels/1/55"
    assert texts[-1].endswith("one-time alert with the 🔔 button")
    assert not _btns(_built(lambda: ob.build_open_again_card(55)))
