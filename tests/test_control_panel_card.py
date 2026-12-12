"""Control panel (bots/cogs/control_panel_cog.py): the persistent panel as a Components V2 card."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import discord

from bots.cogs import control_panel_cog as cp
from bots.cogs.dropbot import ui_base as ub

ISLAND = "Adhika"
STATUS = {"online": True, "dodo": "ABCDE", "visitors": ["Ily"]}


def _built(fn):
    async def build():
        return fn()
    return asyncio.run(build())


def _card():
    return _built(lambda: ub._panel_card(cp.build_control_panel_embed(ISLAND, STATUS), cp.IslandControlPanelView(ISLAND, STATUS)))


def test_panel_card_holds_the_status_and_every_control():
    card = _card()
    card.to_components()   # valid payload
    assert len(card.children) == 1 and isinstance(card.children[0], discord.ui.Container)
    texts = [c.content for c in card.walk_children() if isinstance(c, discord.ui.TextDisplay)]
    assert texts[0].startswith("## 🎛️ Adhika")
    ids = ub._component_custom_ids([card.children[0]])
    view_ids = [getattr(getattr(i, "item", i), "custom_id", None) for i in cp.IslandControlPanelView(ISLAND, STATUS).children]
    assert sorted(ids) == sorted(i for i in view_ids if i) and all(i.startswith("ctrlpanel:") for i in ids)
    assert ids[0] == "ctrlpanel:select:Adhika"   # the island menu is the top row, as on the old panel
    assert sum(1 for _ in card.walk_children()) + 1 <= 40


def test_is_control_panel_message_finds_cards_and_old_embed_panels():
    button = SimpleNamespace(custom_id="ctrlpanel:restart:Adhika", children=None)
    card = SimpleNamespace(components=[SimpleNamespace(custom_id=None, children=[SimpleNamespace(custom_id=None, children=[button])])],
                           embeds=[])
    old = SimpleNamespace(components=[], embeds=[discord.Embed(title="🎛️ Island Remote Control Panel")])
    other = SimpleNamespace(components=[], embeds=[discord.Embed(title="Something else")])
    assert cp.is_control_panel_message(card) and cp.is_control_panel_message(old)
    assert not cp.is_control_panel_message(other)


def test_embed_timestamp_moves_into_the_card_footer():
    embed = discord.Embed(title="t", timestamp=datetime(2026, 12, 12, tzinfo=timezone.utc))
    embed.set_footer(text="Island Control Panel • Updated")
    ts = int(datetime(2026, 12, 12, tzinfo=timezone.utc).timestamp())
    assert ub._card_from_embed(embed).footer == f"Island Control Panel • Updated · <t:{ts}:f>"
    plain = discord.Embed(title="t", timestamp=datetime(2026, 12, 12, tzinfo=timezone.utc))
    assert ub._card_from_embed(plain).footer == f"{ub.PANEL_FOOTER_TEXT} · <t:{ts}:f>"
