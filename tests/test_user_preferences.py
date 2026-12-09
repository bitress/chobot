"""/api/user/preferences: website preferences saved to the member's account."""

import pytest

USER = {"user_id": "123456789012345678", "discord_id": "123456789012345678", "username": "bitress",
        "nickname": "Bitress", "is_admin": False}


@pytest.fixture()
def client(monkeypatch):
    from api import flask_api
    who = {"user": USER}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: who["user"])
    c = flask_api.app.test_client()
    c.who = who
    return c


def test_unset_until_chosen_and_needs_sign_in(client):
    assert client.get("/api/user/preferences").get_json() == {
        "ok": True, "festive_effects": None, "ui_language": None,
    }
    client.who["user"] = None
    assert client.get("/api/user/preferences").status_code == 401
    assert client.put("/api/user/preferences", json={"festive_effects": False}).status_code == 401


def test_saves_off_on_and_clear(client):
    for value in (False, True, None):
        r = client.put("/api/user/preferences", json={"festive_effects": value})
        assert r.status_code == 200 and r.get_json()["festive_effects"] is value
        assert client.get("/api/user/preferences").get_json()["festive_effects"] is value


def test_put_validates_and_ignores_other_keys(client):
    client.put("/api/user/preferences", json={"festive_effects": False})
    assert client.put("/api/user/preferences", data="festive_effects=0",
                      content_type="application/x-www-form-urlencoded").status_code == 415
    assert client.put("/api/user/preferences", json=["festive_effects"]).status_code == 400
    assert client.put("/api/user/preferences", json={"festive_effects": "off"}).status_code == 400
    assert client.put("/api/user/preferences", json={"festive_effects": 0}).status_code == 400
    assert client.put("/api/user/preferences", json={"ui_language": "xx"}).status_code == 400
    assert client.put("/api/user/preferences", json={"ui_language": 1}).status_code == 400
    # A PUT without the key leaves the saved choice alone
    assert client.put("/api/user/preferences", json={}).get_json()["festive_effects"] is False


def test_saves_ui_language_and_preserves_other_preferences(client):
    from utils import user_settings

    response = client.put("/api/user/preferences", json={"ui_language": "jPja"})
    assert response.status_code == 200
    assert response.get_json()["ui_language"] == "jPja"
    assert client.get("/api/user/preferences").get_json()["ui_language"] == "jPja"
    assert user_settings.ui_language(USER["user_id"]) == "jPja"

    assert client.put("/api/user/preferences", json={"festive_effects": False}).get_json()["ui_language"] == "jPja"


def test_shares_the_row_with_other_settings(client):
    from utils import user_settings
    user_settings.set_catalog_language(USER["user_id"], "ja")
    client.put("/api/user/preferences", json={"festive_effects": False})
    assert user_settings.catalog_language(USER["user_id"]) == "ja"
    assert user_settings.festive_effects(USER["user_id"]) is False
