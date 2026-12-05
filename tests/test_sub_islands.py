"""Which islands count as sub islands (api.control_panel.get_sub_island_names) when /api/islands
is slow or down: the live feed asks once per flight, so a failure must not be retried each time."""

import pytest
import requests

from api import control_panel as cp
from utils.config import Config


class FakeResponse:
    def __init__(self, names):
        self._names = names

    def raise_for_status(self):
        pass

    def json(self):
        return {"data": [{"name": n.upper(), "status": "SUB ONLY"} for n in self._names]
                + [{"name": "FREEBIE", "status": "ONLINE"}]}


@pytest.fixture()
def api(monkeypatch):
    calls = []
    state = {"up": True, "names": ["hiraya", "lakan"]}

    def get(url, timeout):
        calls.append((url, timeout))
        if not state["up"]:
            raise requests.ConnectionError("refused")
        return FakeResponse(state["names"])

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(Config, "SUB_ISLANDS", ["Configured"], raising=False)
    monkeypatch.setattr(Config, "API_BASE_URL", "http://localhost:8100", raising=False)
    monkeypatch.setattr(cp, "_sub_island_cache", {"names": None, "fetched_at": 0.0, "failed_at": 0.0})
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(cp.time, "time", lambda: clock["now"])
    return calls, state, clock


def test_an_outage_costs_one_attempt_not_one_per_flight(api):
    calls, state, clock = api
    state["up"] = False
    for _ in range(50):   # the live feed checks every flight
        assert cp.get_sub_island_names() == {"configured"}
    assert len(calls) == 1 and calls[0][1] == 3   # one try, with the short local timeout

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
