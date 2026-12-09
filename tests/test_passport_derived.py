"""Passports show the account's avatar, tier and default character live instead of copies saved with them."""


import pytest

from utils import database
from utils.config import Config
from utils.database import connect_db

UID = "111111111111111111"
OWNER = {"user_id": UID, "discord_id": UID, "username": "alice", "roles": []}
CHOCOLATE_ROLE = "1039516557405081601"


@pytest.fixture()
def client(tmp_path, monkeypatch):

    from api import dashboard, flask_api
    from utils import unified_auth
    database.ensure_schema()
    unified_auth.provision_or_link_unified_account(
        provider="discord", provider_user_id=UID, username="Alice", avatar="https://cdn/alice.png",
        roles=[CHOCOLATE_ROLE],
    )
    who = {"user": OWNER}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: who["user"])
    c = flask_api.app.test_client()
    c.who = who
    yield c


def _sql(sql, params=()):
    conn = connect_db()
    try:
        rows = [tuple(r) for r in conn.execute(sql, params).fetchall()]
        conn.commit()
        return rows
    finally:
        conn.close()


def _character(cid, ign, island, default, updated="2026-01-01"):
    _sql("INSERT INTO user_saved_characters (user_id, id, ign, island_name, is_default, created_at, updated_at) "
         "VALUES (%s, %s, %s, %s, %s, %s, %s)", (UID, cid, ign, island, default, updated, updated))


def _save(client, **extra):
    body = {"username": "alicepass", "isPublic": True, "showCharacterAndIsland": True, **extra}
    r = client.post("/api/user/passport", json=body)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["passport"]


def test_saved_copies_are_ignored_and_values_come_from_the_account(client):
    _character("c1", "Tom", "Nook", 1)
    saved = _save(client, avatarUrl="https://old/avatar.png", primaryIgn="Stale", primaryIsland="Gone")
    assert (saved["avatarUrl"], saved["primaryIgn"], saved["primaryIsland"]) == ("https://cdn/alice.png", "Tom", "Nook")
    assert (saved["subTier"], saved["isSubscriber"]) == (2, True)   # ChoColate role on the Discord link

    # Switching the default character shows on the passport without saving it again
    _sql("UPDATE user_saved_characters SET is_default = 0")
    _character("c2", "Ann", "Pier", 1, "2026-02-02")
    public = client.get("/api/public/passport/alicepass").get_json()["passport"]
    assert (public["primaryIgn"], public["primaryIsland"]) == ("Ann", "Pier")


def test_unspecified_profile_facts_stay_blank(client):
    saved = _save(client)
    assert (saved["birthDay"], saved["birthMonth"], saved["nativeFruit"]) == ("", "", "")
    assert (saved["favouriteColour"], saved["favouriteSong"], saved["country"], saved["language"]) == (
        "", "", "", "")
    assert saved["personality"] == ""
    assert saved["favouriteVillagers"] == []


def test_hidden_character_is_hidden_from_others_only(client):
    _character("c1", "Tom", "Nook", 1)
    _save(client, showCharacterAndIsland=False)
    own = client.get("/api/public/passport/alicepass").get_json()["passport"]
    assert own["primaryIgn"] == "Tom"

    client.who["user"] = None
    other = client.get("/api/public/passport/alicepass").get_json()["passport"]
    assert (other["primaryIgn"], other["primaryIsland"]) == ("", "")
    assert other["avatarUrl"] == "https://cdn/alice.png"


def test_field_visibility_is_saved_and_enforced_for_visitors(client):
    visibility = {
        "pronouns": False,
        "birthday": False,
        "nativeFruit": False,
        "favouriteColour": True,
        "favouriteSong": True,
        "country": True,
        "language": True,
        "personality": True,
        "hobbies": True,
        "favouriteShowsFilms": True,
        "aboutYou": False,
        "favouriteVillagers": False,
        "featuredItems": False,
        "showcase": False,
        "favoriteIslands": False,
    }
    saved = _save(
        client,
        pronouns="they/them",
        birthDay="12",
        birthMonth="October",
        nativeFruit="Cherry",
        favouriteSong="K.K. Bossa",
        aboutYou="A private note",
        favouriteVillagers=["Raymond"],
        favouriteShowsFilms="My show [vibe:skin=nook;items=Golden%20wand]",
        profileVisibility=visibility,
    )
    assert saved["profileVisibility"] == visibility

    # A save from an older client must not reset newer privacy settings.
    legacy_client_save = _save(
        client,
        pronouns="they/them",
        birthDay="12",
        birthMonth="October",
        nativeFruit="Cherry",
        favouriteSong="K.K. Bossa",
        aboutYou="A private note",
        favouriteVillagers=["Raymond"],
        favouriteShowsFilms="My show [vibe:skin=nook;items=Golden%20wand]",
    )
    assert legacy_client_save["profileVisibility"] == visibility
    owner_view = client.get("/api/public/passport/alicepass").get_json()["passport"]
    assert (owner_view["pronouns"], owner_view["birthDay"], owner_view["nativeFruit"]) == (
        "they/them", "12", "Cherry")
    assert owner_view["profileVisibility"] == visibility

    client.who["user"] = None
    visitor_view = client.get("/api/public/passport/alicepass").get_json()["passport"]
    assert (visitor_view["pronouns"], visitor_view["birthDay"], visitor_view["birthMonth"]) == ("", "", "")
    assert visitor_view["nativeFruit"] == ""
    assert visitor_view["aboutYou"] == ""
    assert visitor_view["favouriteVillagers"] == []
    assert visitor_view["featuredItems"] == []
    assert "Golden%20wand" not in visitor_view["favouriteShowsFilms"]
    assert visitor_view["favouriteSong"] == "K.K. Bossa"
    assert "profileVisibility" not in visitor_view


def test_legacy_profile_rows_keep_existing_public_visibility(client):
    _sql(
        "INSERT INTO user_public_passports "
        "(user_id, username, is_public, show_character_and_island, pronouns, native_fruit, updated_at) "
        "VALUES (%s, %s, 1, 1, %s, %s, %s)",
        ("222222222222222222", "legacy", "she/her", "Pear", "2026-01-01"),
    )
    client.who["user"] = None
    visitor_view = client.get("/api/public/passport/legacy").get_json()["passport"]
    assert (visitor_view["pronouns"], visitor_view["nativeFruit"]) == ("she/her", "Pear")
    assert "showcase" not in visitor_view
    assert "featuredIslands" not in visitor_view


def _island(island_id, *, cat="public", island_type="Furniture Island", visible=1, roles="[]"):
    _sql(
        "INSERT INTO islands "
        "(id, name, type, items, theme, cat, description, seasonal, required_roles, is_visible) "
        "VALUES (%s, %s, %s, '[]', 'teal', %s, '', '', %s, %s)",
        (island_id, island_id.title(), island_type, cat, roles, visible),
    )


def _favorite(island_id):
    _sql(
        "INSERT INTO user_favorite_islands (user_id, island_id, created_at) VALUES (%s, %s, %s)",
        (UID, island_id, "2026-01-01"),
    )


def test_opt_in_profile_showcase_and_favorite_islands(client):
    _sql(
        "INSERT INTO user_items (user_id, list_name, item_id, created_at) VALUES "
        "(%s, 'collection', 'chair', '2026-01-01'), (%s, 'collection', 'table', '2026-01-01')",
        (UID, UID),
    )
    _sql(
        "INSERT INTO user_caught_critters (user_id, critter_name, hemisphere, caught_at) VALUES "
        "(%s, 'Ant', 'north', '2026-01-01'), (%s, 'ant', 'south', '2026-01-02'), "
        "(%s, 'Dorado', 'north', '2026-01-03')",
        (UID, UID, UID),
    )
    _sql(
        "INSERT INTO user_achievements (user_id, achievement_id, earned_at) VALUES "
        "(%s, 'bug-catcher', 1), (%s, 'streak-3', 2)",
        (UID, UID),
    )
    _island("public-a")
    _island("public-b")
    _island("public-c")
    _island("member-island", cat="member", island_type="VIP")
    _island("hidden-island", visible=0)
    _island("restricted-island", roles='["role-x"]')
    for island_id in ("public-a", "public-b", "public-c", "member-island", "hidden-island", "restricted-island"):
        _favorite(island_id)

    saved = _save(
        client,
        profileVisibility={"showcase": True, "favoriteIslands": True},
        featuredIslands=["public-a", "public-b", "public-c", "member-island"],
    )
    assert saved["showcase"] == {"collectionCount": 2, "critterCount": 2, "stampCount": 2}
    assert saved["featuredIslands"] == [
        {"id": "public-a", "name": "Public-A"},
        {"id": "public-b", "name": "Public-B"},
        {"id": "public-c", "name": "Public-C"},
    ]

    filtered = _save(
        client,
        profileVisibility={"showcase": True, "favoriteIslands": True},
        featuredIslands=["public-a", "hidden-island", "restricted-island"],
    )
    assert filtered["featuredIslands"] == [{"id": "public-a", "name": "Public-A"}]

    client.who["user"] = None
    visitor = client.get("/api/public/passport/alicepass").get_json()["passport"]
    assert visitor["showcase"] == {"collectionCount": 2, "critterCount": 2, "stampCount": 2}
    assert visitor["featuredIslands"] == filtered["featuredIslands"]
    assert set(visitor["featuredIslands"][0]) == {"id", "name"}


def test_new_showcase_sections_are_opt_in_by_default(client):
    _island("public-a")
    _favorite("public-a")
    _save(client, featuredIslands=["public-a"])

    client.who["user"] = None
    visitor = client.get("/api/public/passport/alicepass").get_json()["passport"]
    assert "showcase" not in visitor
    assert "featuredIslands" not in visitor


def test_unsaved_owner_gets_aggregate_counts_for_live_preview(client):
    _sql(
        "INSERT INTO user_items (user_id, list_name, item_id, created_at) "
        "VALUES (%s, 'collection', 'chair', '2026-01-01')",
        (UID,),
    )
    response = client.get("/api/user/passport").get_json()
    assert response["passport"] is None
    assert response["showcase"] == {"collectionCount": 1, "critterCount": 0, "stampCount": 0}


def test_old_table_with_copy_columns_still_saves(scratch_db, client):
    for col, ddl in (("primary_ign", "VARCHAR(64)"), ("primary_island", "VARCHAR(64)"),
                     ("avatar_url", "TEXT"), ("sub_tier", "INTEGER DEFAULT 0")):
        _sql(f"ALTER TABLE user_public_passports ADD COLUMN {col} {ddl}")
    saved = _save(client, primaryIgn="Stale")
    assert saved["primaryIgn"] == ""   # no saved character: nothing to show, the sent value isn't kept
    assert _sql("SELECT primary_ign, avatar_url FROM user_public_passports") == [(None, None)]
