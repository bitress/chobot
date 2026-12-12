"""Components V2 cards: the free-island Dodo board, the Island Status sticky (discord_command_bot) and the nickname panel."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import discord
import pytest

from bots import discord_command_bot as dcb
from bots.cogs.dropbot.status import _panel_signature
from bots.nickname_panel import NicknamePanelView

CHECKED = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
ISLAND = {"name": "hiraya", "dodo_code": "J4K8P", "status": "ONLINE", "visitors": 3,
          "map_url": "https://x/hiraya.png", "description": "Free  island\nfor all.",
          "game_time": "17:12 (2026-08-21)", "is_nooks_open": True}


def _cog():
    cog = object.__new__(dcb.DiscordCommandCog)
    cog.bot = SimpleNamespace(user=SimpleNamespace(id=1))
    return cog


def _built(fn):
    async def build():   # LayoutView needs a running loop
        return fn()
    return asyncio.run(build())


def _card(item, when=CHECKED):
    return _built(lambda: _cog()._build_free_dodo_card(item, when))


def _texts(view):
    return [c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)]


def test_online_card():
    card = _card(ISLAND)
    (container,) = card.children
    assert container.accent_colour == discord.Color.green()
    header = container.children[0]
    assert header.content == "## 🟢 [Hiraya](https://www.chopaeng.com/island/hiraya)\nFree island for all."
    section = container.children[2]   # the Dodo details sit beside the map
    assert isinstance(section, discord.ui.Section) and section.accessory.media.url == "https://x/hiraya.png"
    _, body, footer = _texts(card)
    assert body == "**Dodo Code**\n## `J4K8P`\n👥 **3/7** visitors\n🕒 5:12 PM · 🛒 Nook's open"
    assert footer.endswith(dcb.FREE_DODO_BOARD_CARD_FOOTER)
    labels = [b.label for b in card.walk_children() if isinstance(b, discord.ui.Button)]
    assert labels == ["Island Details", "Map", "All Islands"]


@pytest.mark.parametrize("changes, color, body_start", [
    ({"visitors": "FULL"}, discord.Color.orange(), "**Dodo Code**"),
    ({"dodo_code": "GETTIN'", "status": "ONLINE"}, discord.Color.orange(), "**Dodo Code**\n## ⏳ Coming up…"),
    ({"dodo_code": "", "status": "OFFLINE"}, discord.Color.red(), "💤 **Island is offline**"),
])
def test_card_states(changes, color, body_start):
    card = _card({**ISLAND, **changes})
    assert card.children[0].accent_colour == color
    assert _texts(card)[1].startswith(body_start)


def test_full_and_offline_details():
    assert "🚫 **Full**, try again soon" in _texts(_card({**ISLAND, "visitors": "FULL"}))[1]
    offline_body = _texts(_card({**ISLAND, "dodo_code": "", "status": "OFFLINE"}))[1]
    assert "Nook's" not in offline_body and "🕒" not in offline_body


def test_no_map_means_no_section_or_map_button():
    card = _card({**ISLAND, "map_url": ""})
    assert not any(isinstance(c, discord.ui.Section) for c in card.children[0].children)
    assert [b.label for b in card.walk_children() if isinstance(b, discord.ui.Button)] == ["Island Details", "All Islands"]


def test_fingerprint_ignores_check_time():
    later = datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc)
    assert _panel_signature(_card(ISLAND)) == _panel_signature(_card(ISLAND, later))
    assert _panel_signature(_card(ISLAND)) != _panel_signature(_card({**ISLAND, "dodo_code": "ABCDE"}))


def test_empty_card():
    card = _built(lambda: _cog()._build_free_dodo_empty_card(CHECKED))
    assert "No free island Dodo codes" in _texts(card)[0]
    assert _texts(card)[1].endswith(dcb.FREE_DODO_BOARD_CARD_FOOTER)


def test_board_message_detection():
    cog = _cog()
    v2 = SimpleNamespace(author=SimpleNamespace(id=1), embeds=[], components=[
        SimpleNamespace(children=[SimpleNamespace(content=f"-# Updated <t:1:R> · {dcb.FREE_DODO_BOARD_CARD_FOOTER}")])])
    assert cog._is_free_dodo_board_message(v2)
    legacy = SimpleNamespace(author=SimpleNamespace(id=1), components=[],
                             embeds=[SimpleNamespace(footer=SimpleNamespace(text=dcb.FREE_DODO_BOARD_MARKER))])
    assert cog._is_free_dodo_board_message(legacy)
    assert not cog._is_free_dodo_board_message(SimpleNamespace(author=SimpleNamespace(id=2), embeds=[], components=v2.components))
    other = SimpleNamespace(author=SimpleNamespace(id=1), embeds=[], components=[SimpleNamespace(content="hello")])
    assert not cog._is_free_dodo_board_message(other)


# ── Nickname panel ────────────────────────────────────────────────────────────

def test_nickname_card():
    view = _built(NicknamePanelView)
    assert view.is_persistent()
    (container,) = view.children
    assert container.accent_colour == 0x7DD3C0
    buttons = [b for b in view.walk_children() if isinstance(b, discord.ui.Button)]
    assert [(b.label, b.custom_id) for b in buttons] == [
        ("Set Nickname", "nick_panel_set"), ("Check My Nickname", "nick_panel_check"), ("Rules", "nick_panel_rules")]
    assert buttons[0].style is discord.ButtonStyle.primary
    assert "`Character | Island`" in _texts(view)[1]


def test_nickname_rules_button_replies():
    sent = []

    async def send_message(view, ephemeral):
        sent.append((_texts(view)[0], ephemeral))

    view = _built(NicknamePanelView)
    rules = next(b for b in view.walk_children() if isinstance(b, discord.ui.Button) and b.label == "Rules")
    asyncio.run(rules.callback(SimpleNamespace(message=None, response=SimpleNamespace(send_message=send_message))))
    assert sent and sent[0][1] is True and "Nickname rules" in sent[0][0]   # a card


def test_long_description_is_clipped_at_a_word():
    header = _texts(_card({**ISLAND, "description": "word " * 60}))[0]
    blurb = header.splitlines()[1]
    assert blurb.endswith("word…") and len(blurb) <= 201


# ── Island Status sticky ──────────────────────────────────────────────────────

def _status(sub=(), free=(), order=()):
    def block(rows):
        results = [(name, "✅" if up else "❌", "", cid) for name, up, cid in rows]
        return results, sum(1 for _, up, _ in rows if up), len(rows)
    out = {}
    for key, rows in (("sub", sub), ("free", free), ("order", order)):
        out[f"{key}_results"], out[f"{key}_online"], out[f"{key}_total"] = block(rows)
    return out


def _label(name, cid):
    return f"<#{cid}>" if cid else f"**{name}**"


def _status_card(status):
    return _built(lambda: dcb.build_island_status_card(status, _label, 1700000000))


def test_island_status_all_clear():
    card = _status_card(_status(sub=[("Kilig", True, 1)], free=[("Hiraya", True, 2)], order=[("Sinta", True, 3)]))
    assert card.children[0].accent_colour == discord.Color.green()
    header, attention, by_type, footer = _texts(card)
    assert header == "## 🏝️ Island Status\n▰▰▰▰▰▰▰▰▰▰▰▰▰▰  **3/3** online (100%)"
    assert attention == "✅ **All clear** · every island is active."
    assert "**Sub** 1/1" in by_type and "**Free** 1/1" in by_type and "**Order** 1/1" in by_type
    assert footer == f"-# Updated <t:1700000000:R> · {dcb.ISLAND_STATUS_CARD_FOOTER}"


def test_island_status_lists_what_is_down():
    card = _status_card(_status(sub=[("Kilig", False, 11), ("Lakan", True, 12)], free=[("Hiraya", False, None)]))
    assert card.children[0].accent_colour == discord.Color.orange()
    attention = _texts(card)[1]
    assert attention.splitlines()[1:] == ["🔴 🏝️ <#11>", "🔴 🌴 **Hiraya**"]
    assert "Needs attention (2)" in attention


def test_island_status_long_down_list_is_capped():
    sub = [(f"Island{i}", False, None) for i in range(300)]
    card = _status_card(_status(sub=sub))
    assert card.children[0].accent_colour == discord.Color.red()
    assert _texts(card)[1].endswith("more") and card.content_length() < 4000


def test_island_status_sticky_detection():
    cog = _cog()
    v2 = SimpleNamespace(author=SimpleNamespace(id=1), embeds=[], components=[
        SimpleNamespace(children=[SimpleNamespace(content=f"-# Updated <t:1:R> · {dcb.ISLAND_STATUS_CARD_FOOTER}")])])
    assert cog._is_island_status_sticky(v2)
    legacy = SimpleNamespace(author=SimpleNamespace(id=1), components=[], embeds=[
        SimpleNamespace(title="🏝️ Island Status", footer=SimpleNamespace(text="Chopaeng Camp™"))])
    assert cog._is_island_status_sticky(legacy)
    islands_reply = SimpleNamespace(author=SimpleNamespace(id=1), components=[], embeds=[
        SimpleNamespace(title="🏝️ Island Status", footer=SimpleNamespace(text="Requested by Ann"))])
    assert not cog._is_island_status_sticky(islands_reply)


# ── Nickname panels update themselves ─────────────────────────────────────────

from bots import nickname_panel as np  # noqa: E402
from bots.cogs.dropbot import ui_base  # noqa: E402


@pytest.fixture()
def nick_state(monkeypatch):
    np._known_panel_ids.clear()
    np._clicked_panel_ids.clear()
    edits = []

    async def fake_edit(message, view):
        edits.append((getattr(message, "id", None), type(view).__name__))

    monkeypatch.setattr(ui_base, "_edit_panel", fake_edit)
    yield edits
    np._known_panel_ids.clear()
    np._clicked_panel_ids.clear()


def test_remember_panel_round_trip(nick_state):
    np.remember_panel(10, 100)
    np.remember_panel(10, 100)   # known: no duplicate
    np.remember_panel(11, 101)
    assert np.load_panels() == [{"channel_id": 10, "message_id": 100}, {"channel_id": 11, "message_id": 101}]


def test_upgrade_panels_edits_and_forgets_deleted(nick_state):
    np.save_panels([{"channel_id": 10, "message_id": 100}, {"channel_id": 10, "message_id": 200}])

    class Channel:
        def get_partial_message(self, mid):
            if mid == 200:
                raise discord.NotFound(SimpleNamespace(status=404, reason="gone"), "gone")
            return SimpleNamespace(id=mid)

    bot = SimpleNamespace(get_channel=lambda cid: Channel())
    asyncio.run(np.upgrade_panels(bot))
    assert nick_state == [(100, "NicknamePanelView")]
    assert np.load_panels() == [{"channel_id": 10, "message_id": 100}]


def test_click_on_old_embed_panel_upgrades_and_remembers_it(nick_state):
    calls = []

    async def send_message(ephemeral, **kwargs):
        calls.append(kwargs)

    old_panel = SimpleNamespace(id=300, embeds=[object()], author=SimpleNamespace(id=1),
                                channel=SimpleNamespace(id=30), flags=discord.MessageFlags())
    interaction = SimpleNamespace(message=old_panel, client=SimpleNamespace(user=SimpleNamespace(id=1)),
                                  response=SimpleNamespace(send_message=send_message))

    async def click_twice():
        view = NicknamePanelView()
        rules = next(b for b in view.walk_children() if isinstance(b, discord.ui.Button) and b.label == "Rules")
        await rules.callback(interaction)
        await rules.callback(interaction)   # second click: no second upgrade
        await asyncio.gather(*list(np._upgrade_tasks))

    asyncio.run(click_twice())
    assert len(calls) == 2                        # the button still answered both clicks
    assert nick_state == [(300, "NicknamePanelView")]
    assert np.load_panels() == [{"channel_id": 30, "message_id": 300}]


# ── /islands reply ────────────────────────────────────────────────────────────

def _reply_card(sections, mode="summary", title="🏝️ Island Status"):
    return _built(lambda: dcb.build_islands_reply_card(title, sections, mode, _label, "Ann", 1700000000))


SUB = ("Sub", "🏝️", [("Kilig", "✅", "", 11), ("Lakan", "❌", "", 12)], 1, 2)
FREE = ("Free", "🌴", [("Hiraya", "✅", "", None)], 1, 1)
ORDER = ("Order", "📦", [], 0, 0)


def test_islands_reply_summary():
    card = _reply_card([SUB, FREE, ORDER])
    assert card.children[0].accent_colour == discord.Color.orange()
    header, sub, free, order, footer = _texts(card)
    assert header.splitlines()[1].endswith("**2/3** online")
    assert header.splitlines()[2] == "🏝️ Sub `1/2` · 🌴 Free `1/1` · 📦 Order `0/0`"
    assert sub.splitlines()[1:] == ["🔴 <#12>"] and "Needs attention (1)" in sub
    assert free.endswith("**Free** · all clear, every island is active.")
    assert footer == "-# Requested by Ann · <t:1700000000:R>"


def test_islands_reply_all_one_type():
    card = _reply_card([SUB], mode="all", title="🏝️ Sub Island Status")
    header, sub, _ = _texts(card)
    assert header.startswith("## 🏝️ Sub Island Status\n") and "`" not in header   # no per-type line for one type
    assert sub == "**🏝️ Sub — 1/2**\n🟢 <#11> · 🔴 <#12>"


def test_islands_reply_long_lists_fit_the_card():
    rows = [(f"Island{i}", "❌", "", None) for i in range(200)]
    sections = [("Sub", "🏝️", rows, 0, 200), ("Free", "🌴", rows, 0, 200), ("Order", "📦", rows, 0, 200)]
    for mode in ("summary", "all"):
        card = _reply_card(sections, mode=mode)
        assert card.children[0].accent_colour == discord.Color.red()
        assert card.content_length() < 4000 and _texts(card)[1].endswith("more")


def test_islands_reply_is_not_taken_for_the_sticky():
    cog = _cog()
    texts = _texts(_reply_card([SUB, FREE, ORDER]))
    reply = SimpleNamespace(author=SimpleNamespace(id=1), embeds=[],
                            components=[SimpleNamespace(children=[SimpleNamespace(content=t) for t in texts])])
    assert not cog._is_island_status_sticky(reply)


# ── /island details ───────────────────────────────────────────────────────────

DETAIL = {"name": "kilig", "status": "ONLINE", "dodo_code": "J4K8P", "visitors": 2, "cat": "member",
          "description": "Classic 1.0 treasure island.", "map_url": "https://x/kilig.png"}


def _details(record=DETAIL, items=("Royal Crown", "Gold Nugget"), villagers=("Raymond",)):
    return _built(lambda: _cog()._island_info_card(record, "kilig", list(items), list(villagers), "Ann", 1700000000))


def test_island_details_card():
    card = _details()
    (container,) = card.children
    assert container.accent_colour == discord.Color.green()
    header, loot, residents, footer = _texts(card)
    assert header.splitlines() == [
        "## 🏝️ [Kilig](https://www.chopaeng.com/island/kilig)",
        "🟢 **Online** · 👥 2/7 passengers · 🔒 Subscribers only",
        "Classic 1.0 treasure island.",
    ]
    assert loot == "**🎁 Available Loot (2)**\nRoyal Crown · Gold Nugget"
    assert residents == "**🏠 Current Residents (1)**\nRaymond"
    assert footer == "-# Requested by Ann · <t:1700000000:R> · Chopaeng Camp™"
    gallery = next(c for c in container.children if isinstance(c, discord.ui.MediaGallery))
    assert gallery.items[0].media.url == "https://x/kilig.png"
    assert [b.label for b in card.walk_children() if isinstance(b, discord.ui.Button)] == ["Island Page", "Full Map"]


def test_island_details_empty_and_no_map():
    card = _details({**DETAIL, "map_url": "", "cat": "public", "status": "OFFLINE", "description": ""}, items=(), villagers=())
    header, loot, residents, _ = _texts(card)
    assert "🔓 Public" in header and "No description available" in header
    assert "*No items currently tracked.*" in loot and "*No residents currently tracked.*" in residents
    assert not any(isinstance(c, discord.ui.MediaGallery) for c in card.children[0].children)
    assert card.children[0].accent_colour == discord.Color.red()


def test_island_details_long_lists_fit():
    card = _details(items=[f"Item number {i}" for i in range(500)], villagers=[f"Villager{i}" for i in range(200)])
    assert card.content_length() < 4000
    _, loot, residents, _ = _texts(card)
    assert loot.endswith("more") and residents.endswith("more")


def test_nickname_keep_picker_finds_its_menu_inside_the_card():
    from bots import nickname_panel as npanel
    from bots.cogs.dropbot import ui_base as ub

    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs)

    async def run():
        session = npanel.NickSession(target_id=1, actor_id=42)
        pairs = [("Ily", "Celestia"), ("Mo", "Kilig"), ("Bo", "Adhika")]
        preview = npanel.PreviewView(session, None, pairs, ("Ily", "Celestia", ""), keep_limit=1)
        host = ub._v2(None, embed=discord.Embed(title="Preview"), view=preview)["view"]
        select = next(c for c in preview.children if isinstance(c, npanel.KeepIdentitiesSelect))
        stranger = SimpleNamespace(user=SimpleNamespace(id=7), message=None,
                                   response=SimpleNamespace(send_message=send_message))
        await select.callback(stranger)
        return host, select

    host, select = asyncio.run(run())
    assert select.view is host and host.menu.session.actor_id == 42
    texts = [c.content for c in sent[0]["view"].walk_children() if isinstance(c, discord.ui.TextDisplay)]
    assert texts[0] == "This preview isn't yours." and sent[0]["ephemeral"] is True
