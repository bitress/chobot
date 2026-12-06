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


def test_views_build():
    async def build():
        items, _ = lc.search("zen cushion", lc.PANEL_RESULTS)
        text = lc.results_text("zen cushion", items)
        view = lc.LookupResultView(items, text)
        select = next(c for c in view.children if isinstance(c, lc.VariantSelect))
        assert len(text) < 2000 and 1 <= len(select.options) <= 25
        panel = lc.LookupPanelView()
        assert panel.is_persistent()
        for item in items:
            assert len(lc.variants_text(item)) <= 2000
    asyncio.run(build())
