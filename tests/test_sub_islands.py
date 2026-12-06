"""Which islands count as sub islands (api.control_panel.get_sub_island_names) when /api/islands
is slow or down: the live feed asks once per flight, so a failure must not be retried each time."""

import pytest

from api import control_panel as cp
from utils.config import Config


def _islands(names):
    return ([{"name": n.upper(), "status": "SUB ONLY"} for n in names]
            + [{"name": "FREEBIE", "status": "ONLINE"}])


@pytest.fixture()
def api(monkeypatch):
    from api import flask_api

    calls = []
    state = {"up": True, "names": ["hiraya", "lakan"]}

    def collect(only=None, anonymous=False):
        calls.append(anonymous)
        if not state["up"]:
            raise RuntimeError("island data unavailable")
        return _islands(state["names"])

    monkeypatch.setattr(flask_api, "_collect_islands", collect)
    monkeypatch.setattr(Config, "SUB_ISLANDS", ["Configured"], raising=False)
    monkeypatch.setattr(cp, "_sub_island_cache", {"names": None, "fetched_at": 0.0, "failed_at": 0.0})
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(cp.time, "time", lambda: clock["now"])
    return calls, state, clock


def test_an_outage_costs_one_attempt_not_one_per_flight(api):
    calls, state, clock = api
    state["up"] = False
    for _ in range(50):   # the live feed checks every flight
        assert cp.get_sub_island_names() == {"configured"}
    assert calls == [True]   # one try, built as a signed-out visitor sees it

    clock["now"] += cp.SUB_ISLAND_RETRY_SECONDS + 1   # tried again after the back-off
    state["up"] = True
    assert cp.get_sub_island_names() == {"hiraya", "lakan"}
    assert len(calls) == 2


def test_a_failure_keeps_the_last_good_list(api):
    calls, state, clock = api
    assert cp.get_sub_island_names() == {"hiraya", "lakan"}
    clock["now"] += cp.SUB_ISLAND_CACHE_SECONDS + 1
    state["up"] = False
    assert cp.get_sub_island_names() == {"hiraya", "lakan"}
    assert cp.get_sub_island_names() == {"hiraya", "lakan"}
    assert len(calls) == 2   # the expired list was refetched once, then left alone


def test_an_empty_answer_keeps_the_previous_list(api):
    calls, state, clock = api
    cp.get_sub_island_names()
    clock["now"] += cp.SUB_ISLAND_CACHE_SECONDS + 1
    state["names"] = []
    assert cp.get_sub_island_names() == {"hiraya", "lakan"}
