"""dodo_rev: a fingerprint of an island's Dodo code that changes on restart without giving the code away."""

import pytest

from api import flask_api
from utils import sysbot_telemetry


def test_fingerprint_is_stable_and_ignores_case_and_spaces():
    a = flask_api._dodo_fingerprint("HIRAYA", "AB1CD")
    assert a == flask_api._dodo_fingerprint("hiraya", " ab1cd ")
    assert len(a) == 12 and "AB1CD" not in a.upper()


def test_fingerprint_changes_with_the_code_and_the_island():
    a = flask_api._dodo_fingerprint("HIRAYA", "AB1CD")
    assert a != flask_api._dodo_fingerprint("HIRAYA", "XY9ZW")
    assert a != flask_api._dodo_fingerprint("TALA", "AB1CD")


@pytest.mark.parametrize("code", [None, "", "00000", "-----", "GETTIN'", "None", "null"])
def test_no_fingerprint_without_a_live_code(code):
    assert flask_api._dodo_fingerprint("HIRAYA", code) is None


def _sub_island(monkeypatch, telemetry, has_access):
    monkeypatch.setattr(sysbot_telemetry, "get_cached_island_telemetry", lambda name, mask_sub_dodo=True: telemetry)
    monkeypatch.setattr(flask_api, "_has_island_access", lambda *a, **k: has_access)
    return flask_api._build_island_response(
        "HIRAYA", "Sub", db_island={"id": "hiraya", "cat": "member", "required_roles": ["1"]}, viewer_roles=["1"],
    )


LIVE = {"is_online": True, "is_dodo_valid": True, "raw_dodo": "AB1CD", "visitors_count": 1, "visitor_list": []}


def test_sub_island_sends_the_fingerprint_but_never_the_code(monkeypatch):
    island = _sub_island(monkeypatch, LIVE, has_access=True)
    assert island["dodo_code"] is None
    assert island["dodo_rev"] == flask_api._dodo_fingerprint("HIRAYA", "AB1CD")


def test_no_fingerprint_for_viewers_without_access_or_a_stale_code(monkeypatch):
    assert _sub_island(monkeypatch, LIVE, has_access=False)["dodo_rev"] is None
    stale = {**LIVE, "is_dodo_valid": False}
    assert _sub_island(monkeypatch, stale, has_access=True)["dodo_rev"] is None
    assert _sub_island(monkeypatch, None, has_access=True)["dodo_rev"] is None
