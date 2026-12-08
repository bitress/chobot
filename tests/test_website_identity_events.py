"""Saved-character edits on the website are logged to member_identity_events for flight-log triage."""

import pytest
from sqlalchemy import select

from utils.identity_events import (
    WEBSITE_DEFAULT_CHANGED, WEBSITE_IGN_ADDED, WEBSITE_IGN_CHANGED, WEBSITE_IGN_REMOVED,
    diff_saved_characters,
)

DISCORD_ID = "223456789012345678"
USER = {"user_id": DISCORD_ID, "discord_id": DISCORD_ID, "username": "bitress", "is_admin": False}


def char(cid, ign, island, default=False):
    return {"id": cid, "ign": ign, "island": island, "is_default": default}


def test_diff_add_rename_remove_and_default():
    old = [char("a", "Bit", "Choco", True), char("b", "Ress", "Paeng")]
    assert diff_saved_characters(old, old) == []
    assert diff_saved_characters(old, old + [char("c", "Cy", "Anne")]) == [(WEBSITE_IGN_ADDED, None, "Cy | Anne")]
    assert diff_saved_characters(old, old[:1]) == [(WEBSITE_IGN_REMOVED, "Ress | Paeng", None)]
    assert diff_saved_characters(old, [old[0], char("b", "Ress", "Mango")]) == [
        (WEBSITE_IGN_CHANGED, "Ress | Paeng", "Ress | Mango")]
    switched = [char("a", "Bit", "Choco"), char("b", "Ress", "Paeng", True)]
    assert diff_saved_characters(old, switched) == [(WEBSITE_DEFAULT_CHANGED, "Bit | Choco", "Ress | Paeng")]


def test_diff_ignores_new_ids_and_case_and_renamed_default():
    old = [char("a", "Bit", "Choco", True)]
    # "Sync from Discord" rebuilds the list with fresh ids: same characters, no events
    assert diff_saved_characters(old, [char("x", "bit", "choco", True)]) == []
    # Renaming the default is one rename, not also a default switch
    assert diff_saved_characters(old, [char("a", "Bitty", "Choco", True)]) == [
        (WEBSITE_IGN_CHANGED, "Bit | Choco", "Bitty | Choco")]
    # A character without an island is labelled by IGN alone
    assert diff_saved_characters([], [char("a", "Bit", "")]) == [(WEBSITE_IGN_ADDED, None, "Bit")]


@pytest.fixture()
def client(monkeypatch):
    from api import flask_api
    who = {"user": USER}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: who["user"])
    monkeypatch.setattr(flask_api, "_sync_user_discord_nickname_from_characters", lambda *a: (False, "skipped"))
    monkeypatch.setattr(flask_api, "_flag_banned_passport_igns", lambda *a: None)
    c = flask_api.app.test_client()
    c.who = who
    return c


def _events():
    from utils.database import connect_db
    from utils.db_models import MemberIdentityEvent as E
    conn = connect_db()
    try:
        return [(r["event_type"], r["old_display_name"], r["new_display_name"])
                for r in conn.run(select(E.event_type, E.old_display_name, E.new_display_name)
                                  .where(E.user_id == int(DISCORD_ID)).order_by(E.id)).fetchall()]
    finally:
        conn.close()


def _save(client, chars):
    r = client.post("/api/user/characters", json={"characters": chars})
    assert r.status_code == 200, r.get_json()


def test_saving_characters_logs_events(client):
    a = {"id": "char_a", "ign": "Bit", "islandName": "Choco", "isDefault": True}
    b = {"id": "char_b", "ign": "Ress", "islandName": "Paeng", "isDefault": False}
    _save(client, [a])
    _save(client, [a])  # unchanged save: nothing new
    _save(client, [a, b])
    _save(client, [{**a, "isDefault": False}, {**b, "isDefault": True}])
    _save(client, [{**b, "isDefault": True}])
    assert _events() == [
        (WEBSITE_IGN_ADDED, None, "Bit | Choco"),
        (WEBSITE_IGN_ADDED, None, "Ress | Paeng"),
        (WEBSITE_DEFAULT_CHANGED, "Bit | Choco", "Ress | Paeng"),
        (WEBSITE_IGN_REMOVED, "Bit | Choco", None),
    ]


def test_accounts_without_discord_are_not_logged(client):
    client.who["user"] = {"user_id": "acct_abc", "discord_id": None, "username": "x", "is_admin": False}
    _save(client, [{"id": "c1", "ign": "Bit", "islandName": "Choco", "isDefault": True}])
    from utils.database import connect_db
    from utils.db_models import MemberIdentityEvent as E
    conn = connect_db()
    try:
        assert conn.run(select(E.id)).fetchall() == []
    finally:
        conn.close()
