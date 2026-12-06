"""A Discord member whose subscription is a Patreon / Twitch login linked on the website has no
tier role in Discord. The website lets them reveal the Dodo code, so the flight logger must
count that linked tier too instead of flagging an Island Access Mismatch."""

from utils import website_identity
from utils.island_access import TIER_NAME_TO_ROLE_ID

CHOSOUP = int(TIER_NAME_TO_ROLE_ID["ChoSoup"])
CHOFRIES = int(TIER_NAME_TO_ROLE_ID["ChoFries"])


def _account(monkeypatch, connected):
    monkeypatch.setattr(website_identity, "load_website_account",
                        lambda _id: {"user_id": "u1", "connected_accounts": connected})


def test_linked_patreon_tier_opens_the_island(monkeypatch):
    _account(monkeypatch, {
        "discord": {"roles": [str(CHOFRIES)]},          # saved Discord roles: the bot reads them live
        "patreon": {"roles": ["ChoSoup"], "sub_tier": "ChoSoup"},
        "youtube": {"roles": ["ChoSoup"]},              # not a paid provider
    })
    tiers = website_identity.paid_provider_tiers("1545554002026954772")
    assert tiers == {"patreon": ["ChoSoup"]}
    assert website_identity.paid_tiers_opening(tiers, {CHOSOUP: "ChoSoup"}) == ["ChoSoup (Patreon)"]


def test_linked_tier_for_another_island_does_not(monkeypatch):
    _account(monkeypatch, {"twitch": {"roles": ["ChoFries"]}})
    tiers = website_identity.paid_provider_tiers("1")
    assert website_identity.paid_tiers_opening(tiers, {CHOSOUP: "ChoSoup"}) == []


def test_saved_discord_roles_never_count(monkeypatch):
    _account(monkeypatch, {"discord": {"roles": [str(CHOSOUP), "ChoSoup"]}})
    assert website_identity.paid_provider_tiers("1") == {}


def test_no_website_account(monkeypatch):
    monkeypatch.setattr(website_identity, "load_website_account", lambda _id: None)
    assert website_identity.paid_provider_tiers("1") == {}
