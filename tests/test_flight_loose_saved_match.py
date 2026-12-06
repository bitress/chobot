"""A saved character matched by IGN only ("Amy" saved from another island) gives way to the
member who revealed the destination's code and is exactly "Amy | Sakura"."""

import asyncio
from types import SimpleNamespace

from utils import website_identity

SAVED, REVEALER = SimpleNamespace(id=1, display_name="Amy"), SimpleNamespace(id=2, display_name="Amy | Sakura")


def _run(monkeypatch, *, confirmed: set[str], revealer=REVEALER):
    from bots.flight_logger import FlightLoggerCog
    monkeypatch.setattr(website_identity, "saved_island_confirmed", lambda uid, ign, origin: uid in confirmed)

    async def lookup(guild, ign, destination, origin=None):
        return revealer, "https://discord.com/x"
    cog = SimpleNamespace(lookup_dodo_reveal_member=lookup)
    return asyncio.run(FlightLoggerCog._exact_revealer_over_loose_saved(cog, None, SAVED, "Amy", "Sakura", "Giliw"))


def test_exact_revealer_replaces_name_only_saved_match(monkeypatch):
    assert _run(monkeypatch, confirmed=set()) == (REVEALER, "https://discord.com/x")


def test_revealer_with_matching_saved_character_counts(monkeypatch):
    other = SimpleNamespace(id=3, display_name="amy")   # no "IGN | Island" nickname
    assert _run(monkeypatch, confirmed={"3"}, revealer=other)[0] is other


def test_saved_match_on_ign_and_island_stays(monkeypatch):
    assert _run(monkeypatch, confirmed={"1"}) == (None, None)


def test_revealer_who_isnt_exact_does_not_replace(monkeypatch):
    vague = SimpleNamespace(id=4, display_name="Amyy")
    assert _run(monkeypatch, confirmed=set(), revealer=vague) == (None, None)


def test_same_member_revealed(monkeypatch):
    assert _run(monkeypatch, confirmed=set(), revealer=SAVED) == (None, None)
