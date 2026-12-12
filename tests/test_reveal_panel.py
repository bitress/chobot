"""Dodo reveal log panel (bots/dodo_reveal_panel.py): the Components V2 card."""

import asyncio
from types import SimpleNamespace

import discord
import pytest

from bots import dodo_reveal_panel as rp
from bots.cogs.dropbot.ui_base import _component_custom_ids

ISLANDS = [f"Island{i}" for i in range(30)]


@pytest.fixture(autouse=True)
def _islands(monkeypatch):
    monkeypatch.setattr(rp, "panel_islands", lambda: list(ISLANDS))


def _counts():
    return {name: rp.IslandActivity(count=i, last=1700000000 + i) for i, name in enumerate(ISLANDS)}


def _built(fn):
    async def build():
        return fn()
    return asyncio.run(build())


def _texts(view):
    return [c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)]


def _overview():
    counts = _counts()
    return _built(lambda: rp.panel_card(rp.build_overview_embed("24h", counts, 42), rp.build_view(None, "24h", counts=counts)))


def _results(page=1, total=40):
    rows = [rp.RevealRow("123456789012345678", "u", "Ily", "https://discord.com/channels/1/2/3", 1700000000 + i, "discord")
            for i in range(10)]
    data = rp.RevealPage(rows=rows, total=total, unique_members=1, by_source={"discord": total})
    return _built(lambda: rp.panel_card(rp.build_results_embed("Island3", "24h", page, data, 42),
                                        rp.build_view("Island3", "24h", page, total, _counts())))


def test_overview_card_has_the_log_and_its_menus_inside():
    card = _overview()
    assert len(card.children) == 1 and isinstance(card.children[0], discord.ui.Container)
    texts = _texts(card)
    assert texts[0].startswith("-# Overview") and "## " in texts[0]
    assert texts[-1].startswith("-# ") and "Chopaeng Camp™" in texts[-1]
    ids = _component_custom_ids([card.children[0]])
    assert {"dodolog:isl:24h:0", "dodolog:isl:24h:1", "dodolog:win:-"} <= set(ids)
    assert not any(isinstance(c, discord.ui.MediaGallery) for c in card.walk_children())   # no footer-line image


def test_results_card_keeps_state_in_its_buttons():
    card = _results()
    card.to_components()   # valid payload
    ids = _component_custom_ids([card.children[0]])
    assert rp.panel_state_from_components(ids) == ("Island3", "24h", 1)
    assert sum(1 for _ in card.walk_children()) + 1 <= 40 and card.content_length() <= 4000


def test_custom_ids_read_through_the_card():
    # A message's components as discord.py parses them: container > action rows > items.
    button = SimpleNamespace(custom_id="dodolog:ref:Island3:24h:2", children=None)
    row = SimpleNamespace(custom_id=None, children=[button])
    container = SimpleNamespace(custom_id=None, children=[row])
    message = SimpleNamespace(components=[container])
    assert rp.is_panel_message(message)
    assert rp.panel_state_from_components(rp._custom_ids(message)) == ("Island3", "24h", 2)


def test_render_edits_the_panel_as_a_card(monkeypatch):
    edits = []

    async def fake_state(island, window, page, viewer_id=None):
        counts = _counts()
        return rp.build_overview_embed(window, counts, viewer_id), rp.build_view(None, window, counts=counts), 0

    async def defer():
        pass

    async def edit_original_response(**kwargs):
        edits.append(kwargs)

    monkeypatch.setattr(rp, "build_state", fake_state)
    monkeypatch.setattr(rp, "can_use_panel", lambda user: True)
    old_embed_panel = SimpleNamespace(id=9, flags=discord.MessageFlags())
    interaction = SimpleNamespace(user=SimpleNamespace(id=42), message=old_embed_panel,
                                  response=SimpleNamespace(defer=defer), edit_original_response=edit_original_response)
    asyncio.run(rp.render(interaction, None, "24h", 0))
    kw = edits[0]
    assert isinstance(kw["view"], discord.ui.LayoutView) and kw["embed"] is None and kw["content"] is None
    assert kw["allowed_mentions"].users is False   # mentions in the log never ping
