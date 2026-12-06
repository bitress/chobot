"""A traveler linked by a fallback (Dodo reveal, saved character, earlier authorization) must
have a nickname naming this exact "IGN | Island" on every flight, and a flagged flight must
never count as the authorization that clears the next one."""

import asyncio
import time

import pytest

from utils import database
from utils.config import Config
from utils.database import connect_db

MEMBER_ID = "285361657071403009"
GUILD_ID = 42


@pytest.fixture()
def db(tmp_path, monkeypatch):
    conn = connect_db()
    yield conn
    conn.close()


def _visit(conn, ign, *, review_status, ts, user_id=MEMBER_ID, authorized=1, destination="Likha"):
    cur = conn.execute(
        "INSERT INTO island_visits (ign, origin_island, destination, user_id, guild_id, authorized, "
        "timestamp, island_type, has_island_access, review_status) VALUES (%s, %s, %s, %s, %s, %s, %s, 'sub', 1, %s)",
        (ign, "Alpyra", destination, int(user_id), GUILD_ID, authorized, ts, review_status),
    )
    conn.commit()
    return cur.lastrowid


# --- bot: which earlier visits count as an authorization -------------------------------------

def _bot_prior(ign):
    from bots.flight_logger import FlightLoggerCog
    return asyncio.run(FlightLoggerCog._get_recent_authorized_target(None, ign, guild_id=GUILD_ID))


def test_flagged_flight_is_not_an_authorization(db):
    _visit(db, "Tanguy", review_status="pending", ts=int(time.time()) - 600)
    assert _bot_prior("Tanguy") is None


def test_warned_flight_is_not_an_authorization(db):
    _visit(db, "Tanguy", review_status="actioned", ts=int(time.time()) - 600)
    assert _bot_prior("Tanguy") is None


def test_admitted_flight_still_links_the_member(db):
    vid = _visit(db, "Tanguy", review_status="authorised", ts=int(time.time()) - 600)
    prior = _bot_prior("Tanguy")
    assert prior and prior["id"] == vid and int(prior["user_id"]) == int(MEMBER_ID)


# --- web re-check: same rules ----------------------------------------------------------------

@pytest.fixture()
def web(db, monkeypatch):
    from api import control_panel
    from utils import island_access
    import utils.discord_membership as dm

    nick = {"value": "Tanguy", "is_mod": False}
    monkeypatch.setattr(dm, "fetch_guild_member_snapshot", lambda uid: {
        "roles": [], "nickname": nick["value"], "joined_at": "2020-01-01T00:00:00+00:00", "is_mod": nick["is_mod"],
    })
    monkeypatch.setattr(island_access, "get_guild_role_names", lambda: {})
    monkeypatch.setattr(island_access, "effective_island_required_roles", lambda *a, **k: set())
    monkeypatch.setattr(control_panel, "_search_discord_nickname_matches", lambda ign, origin: [])
    monkeypatch.setattr(control_panel, "saved_character_owners", lambda rows, ign, origin: [])
    return control_panel, nick


def _check(cp, found_via, ign="Tanguy", origin="Alpyra"):
    return cp._role_check_like_logger(MEMBER_ID, "Likha", found_via=found_via, ign=ign, origin=origin)


@pytest.mark.parametrize("found_via", ["dodo_reveal", "saved_character", "recent_authorization"])
def test_bare_nickname_is_flagged_for_every_fallback(web, found_via):
    cp, _ = web
    verdict, detail = _check(cp, found_via)
    assert verdict == "nickname_format"
    assert cp.LOGGER_VERDICT_KIND[verdict] == "flagged"


def test_wrong_nickname_in_the_right_format_is_flagged(web):
    cp, nick = web
    nick["value"] = "Carolyn | Somewhere Else"
    verdict, detail = _check(cp, "recent_authorization", ign="Carolyn")
    assert verdict == "nickname_mismatch"
    assert cp.LOGGER_VERDICT_KIND[verdict] == "flagged"


def test_matching_nickname_passes(web):
    cp, nick = web
    nick["value"] = "Tanguy | Alpyra"
    assert _check(cp, "dodo_reveal") is None


def test_nickname_match_is_not_rechecked_for_nickname_matches(web):
    cp, _ = web
    assert _check(cp, "discord_nickname") is None


def test_staff_are_not_nickname_flagged(web):
    cp, nick = web
    nick["is_mod"] = True
    assert _check(cp, "dodo_reveal") is None


def test_web_prior_ignores_flags_and_never_skips_the_checks(web):
    cp, _ = web
    now = int(time.time())
    flagged = _visit(db_conn := connect_db(), "Tanguy", review_status="pending", ts=now - 900)
    flight_id = _visit(db_conn, "Tanguy", review_status="unchecked", ts=now, user_id=0, authorized=0)
    flight = {"id": flight_id, "ign": "Tanguy", "origin_island": "Alpyra", "destination": "Likha", "timestamp": now}

    verdict, _detail, user_id = cp._match_flight_like_logger(db_conn, flight)
    assert verdict == "unknown_traveler" and user_id is None, "a flagged visit must not link the member"

    db_conn.execute("UPDATE island_visits SET review_status = 'authorised' WHERE id = %s", (flagged,))
    db_conn.commit()
    verdict, detail, user_id = cp._match_flight_like_logger(db_conn, flight)
    # Admitted earlier: linked, but as a fallback match the caller still checks the nickname
    assert (verdict, detail["found_via"], user_id) == ("verified", "recent_authorization", MEMBER_ID)
    db_conn.close()


# --- web re-check: a Patreon / Twitch sub linked on the website opens the island too ---------

@pytest.mark.parametrize("linked, expected", [
    ({"patreon": ["ChoSoup"]}, None),                         # Patreon tier opens it: no flag
    ({"patreon": ["ChoFries"]}, "island_access_mismatch"),    # a tier that doesn't open it
    ({}, "island_access_mismatch"),                           # no linked sub
])
def test_linked_patreon_sub_is_not_an_access_mismatch(web, monkeypatch, linked, expected):
    from utils import island_access, website_identity
    cp, nick = web
    nick["value"] = "Tanguy | Alpyra"
    chosoup = island_access.TIER_NAME_TO_ROLE_ID["ChoSoup"]
    monkeypatch.setattr(island_access, "effective_island_required_roles", lambda *a, **k: [chosoup])
    monkeypatch.setattr(website_identity, "paid_provider_tiers", lambda uid: linked)
    result = _check(cp, "discord_nickname")
    assert (result[0] if result else None) == expected
