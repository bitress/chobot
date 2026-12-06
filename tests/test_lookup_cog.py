"""Item ID lookup (bots/cogs/lookup_cog.py): the same IDs ChoBot Orders' !lookup gave."""

import asyncio

import pytest

from bots.cogs import lookup_cog as lc


@pytest.mark.parametrize("query, expected", [
    ("cherry-blossom bonsai", "178E cherry-blossom bonsai"),
    ("cherry-blossom branches", "178F cherry-blossom branches"),
    ("zen cushion", "1B87 zen cushion"),
    ("Zen Cushion", "1B87 zen cushion"),          # any case
])
def test_same_ids_as_chobot_orders(query, expected):
    items, exact = lc.search(query, lc.REPLY_RESULTS)
    assert exact
    assert f"{lc.item_id(items[0])} {lc.item_label(items[0])}" == expected


def test_close_match_is_not_exact():
    items, exact = lc.search("zen cushon", lc.REPLY_RESULTS)
    assert items and not exact
    assert any(i.name == "zen cushion" for i in items)


def test_furniture_variations_encode_the_pattern():
    item = next(i for i in lc.search("zen cushion", 3)[0] if i.name == "zen cushion")
    rows = lc.variant_rows(item)
    assert rows[0] == ("0000000000001B87", "Deep blue")
    assert ("0000002000001B87", "Indigo") in rows


def test_clothing_colors_have_their_own_ids():
    item = next(i for i in lc.search("tee dress", 3)[0] if i.name == "tee dress")
    rows = lc.variant_rows(item)
    assert len(rows) > 1 and all(len(hx) == 4 for hx, _ in rows)
    assert len({hx for hx, _ in rows}) == len(rows)


def test_recipe_shows_its_full_id():
    items, _ = lc.search("cherry-blossom bonsai", 5)
    recipe = next(i for i in items if i.category == "Recipes")
    assert lc.item_label(recipe) == "cherry-blossom bonsai (DIY Recipe)"
    assert lc.item_id(recipe) == "00000177000016A2"


def test_nothing_found():
    items, exact = lc.search("qqqqzzzzxxxx", 5)
    assert items == [] and not exact
    assert "No item found" in lc.results_text("qqqqzzzzxxxx", items)


def _fits(embed) -> bool:
    """Within Discord's embed limits."""
    return len(embed.description or "") <= 4096 and len(embed.title or "") <= 256 and len(embed) <= 6000


def test_views_and_cards_build():
    async def build():
        items, _ = lc.search("zen cushion", lc.PANEL_RESULTS)
        embed = lc.results_embed("zen cushion", items)
        assert _fits(embed) and "1B87" in embed.description and embed.thumbnail.url
        view = lc.LookupResultView(items, embed)
        select = next(c for c in view.children if isinstance(c, lc.VariantSelect))
        assert 1 <= len(select.options) <= 25
        assert {getattr(c, "label", None) for c in view.children} >= {"New search", "Surprise me"}
        for item in items:
            assert _fits(lc.variants_embed(item)) and _fits(lc.item_card(item))

        panel = lc.LookupPanelView()
        assert panel.is_persistent() and len(panel.children) == 2
        card = lc.panel_embed(None)
        assert _fits(card) and card.fields[0].name == "✨ Featured item" and card.thumbnail.url

        item = lc.random_item()
        labels = {getattr(c, "label", None) for c in lc.RandomItemView(item).children}
        assert ("Colors & patterns" in labels) == bool(lc.variant_rows(item))
    asyncio.run(build())


def test_nothing_found_card():
    embed = lc.results_embed("qqqqzzzzxxxx", [])
    assert "Nothing found" in embed.title
