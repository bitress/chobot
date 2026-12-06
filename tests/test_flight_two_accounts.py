"""Two accounts claiming one character: "bel | sakura" (no sub) and "Bel | sakura island",
who revealed the code. The island word is ignored, and the revealer is the traveler."""

import asyncio
from types import SimpleNamespace

import pytest

from utils.flight_matching import island_key, nickname_matches_flight


@pytest.mark.parametrize("nick", ["bel | sakura", "Bel | sakura island", "Bel | Sakura Isle", "bel|SAKURA  island"])
def test_island_word_is_ignored(nick):
    assert nickname_matches_flight(nick, "bel", "Sakura")


@pytest.mark.parametrize("nick", ["bel | sakuraisland", "bel | island", "bel | sakura islands", "bel | other island"])
def test_other_islands_still_differ(nick):
    assert not nickname_matches_flight(nick, "bel", "Sakura")


def test_an_island_called_island_keeps_its_name():
    assert island_key("island") == "island"
    assert nickname_matches_flight("bel | island", "bel", "Island")


def _revealer(monkeypatch, revealed_by: set[str]):
    from bots.flight_logger import FlightLoggerCog
    import utils.dodo_reveals as dr
    monkeypatch.setattr(dr, "reveal_status", lambda dest, ts, member_id=None, **k: {
        "checked": True, "by_traveler": {"user_id": member_id} if member_id in revealed_by else None})
    members = [SimpleNamespace(id=1), SimpleNamespace(id=2)]
    return asyncio.run(FlightLoggerCog._revealer_among(None, members, "Dakila", 1_700_000_000))


def test_the_account_that_revealed_is_the_traveler(monkeypatch):
    assert _revealer(monkeypatch, {"2"}).id == 2


@pytest.mark.parametrize("revealed_by", [set(), {"1", "2"}])
def test_no_or_several_revealers_stay_ambiguous(monkeypatch, revealed_by):
    assert _revealer(monkeypatch, revealed_by) is None
