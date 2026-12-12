"""First-sign-in setup: /api/auth/me's needs_ign, and saved characters refusing names the game can't hold."""

import pytest

from utils import database
from utils.database import connect_db

ACCOUNT_ID = "cp_usr_needs_ign"
DISCORD_ID = "223456789012345678"


@pytest.fixture()
def api(monkeypatch):
    from api import flask_api
    from utils import unified_auth

    database.ensure_schema()
    conn = connect_db()
    conn.execute("DELETE FROM user_saved_characters WHERE user_id IN (%s, %s)", (ACCOUNT_ID, DISCORD_ID))
    conn.commit()
    conn.close()

    user = {"user_id": ACCOUNT_ID, "username": "tester"}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda *a, **k: user)
    monkeypatch.setattr(unified_auth, "resolve_all_user_ids", lambda u: [ACCOUNT_ID, DISCORD_ID] if u else [])
    # No Discord nickname sync or banned-IGN checks: not under test
    monkeypatch.setattr(flask_api, "_flag_banned_passport_igns", lambda *a, **k: None)
    monkeypatch.setattr(flask_api, "_record_website_identity_events", lambda *a, **k: None)
    return flask_api, user


def _save_row(user_id: str, ign: str):
    conn = connect_db()
    conn.execute(
        "INSERT INTO user_saved_characters (user_id, id, ign, island_name, is_default, created_at, updated_at) "
        "VALUES (%s, %s, %s, 'Pearl', 1, 'x', 'x')", (user_id, f"c_{ign or 'blank'}", ign))
    conn.commit()
    conn.close()


def test_needs_ign_until_a_character_is_saved(api):
    flask_api, user = api
    assert flask_api._user_needs_ign(user) is True

    r = flask_api.app.test_client().post("/api/profile/characters",
                                         json={"characters": [{"ign": "Tom", "islandName": "Pearl"}]})
    assert r.status_code == 200, r.get_json()
    assert flask_api._user_needs_ign(user) is False


def test_a_character_under_a_linked_id_counts(api):
    flask_api, user = api
    _save_row(DISCORD_ID, "Tom")
    assert flask_api._user_needs_ign(user) is False


def test_a_blank_ign_does_not_count(api):
    flask_api, user = api
    _save_row(ACCOUNT_ID, "")
    assert flask_api._user_needs_ign(user) is True


def test_signed_out_and_lookup_failures_never_gate(api, monkeypatch):
    flask_api, user = api
    assert flask_api._user_needs_ign(None) is False

    def broken():
        raise RuntimeError("db down")
    monkeypatch.setattr(flask_api, "get_db", broken)
    assert flask_api._user_needs_ign(user) is False


@pytest.mark.parametrize("field", ["ign", "islandName"])
def test_names_over_ten_characters_are_refused_not_cut(api, field):
    flask_api, user = api
    _save_row(ACCOUNT_ID, "Tom")
    char = {"ign": "Tom", "islandName": "Pearl", field: "Christopher"}
    r = flask_api.app.test_client().post("/api/profile/characters", json={"characters": [char]})
    assert r.status_code == 400
    assert r.get_json()["error"] == "name_too_long"
    # The saved character is untouched
    conn = connect_db()
    rows = conn.execute("SELECT ign FROM user_saved_characters WHERE user_id = %s", (ACCOUNT_ID,)).fetchall()
    conn.close()
    assert [r[0] for r in rows] == ["Tom"]
