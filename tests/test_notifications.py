"""Audience notices in the website bell (utils/notifications.py), the Mod Console endpoints that
send them, and the island-down notices from telemetry."""

import time

import pytest
from flask import Flask

from utils import dashboard_access as da
from utils import database
from utils import notifications as N
from utils.config import Config

SENIOR_ROLE = "222"
OWNER = {"user_id": "712983261684432897", "username": "owner", "is_admin": True}
ADMIN = {"user_id": "660198924946243609", "username": "admin", "is_admin": True}
SENIOR = {"user_id": "555", "username": "senior", "roles": [SENIOR_ROLE]}
MEMBER = {"user_id": "cp_usr_member", "username": "member", "roles": []}
BOT = {"user_id": OWNER["user_id"], "is_admin": True, "_internal_secret_auth": True}


@pytest.fixture(autouse=True)
def _roles(monkeypatch):
    monkeypatch.setattr(Config, "SENIOR_MOD_ROLE_ID", SENIOR_ROLE, raising=False)
    monkeypatch.setattr(Config, "DASHBOARD_SECRET", "s3cret", raising=False)
    monkeypatch.setattr(da, "_load_grants", lambda: {})
    da.clear_grants_cache()
    database.ensure_schema()
    yield
    da.clear_grants_cache()


@pytest.fixture()
def bell(monkeypatch):
    """The site's bell endpoints, signed in as `bell.who["user"]`."""
    from api import flask_api
    from utils import unified_auth

    who = {"user": MEMBER}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: who["user"])
    monkeypatch.setattr(unified_auth, "resolve_all_user_ids", lambda u: [u["user_id"]])
    c = flask_api.app.test_client()
    c.who = who

    def titles(user):
        who["user"] = user
        return [n["title"] for n in c.get("/api/user/notifications").get_json()["notifications"]]

    c.titles = titles
    return c


@pytest.fixture()
def console(monkeypatch):
    """Mod Console endpoints, signed in as `console.who["user"]`."""
    from api import dashboard as dash

    who = {"user": ADMIN}
    monkeypatch.setattr(dash, "_dashboard_bearer_user", lambda: who["user"])
    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(dash.dashboard, url_prefix="/dashboard")
    c = app.test_client()
    c.who = who
    return c


def test_audiences_nest_by_role():
    assert N.audiences_for(None) == []
    assert N.audiences_for(MEMBER) == ["members"]
    assert N.audiences_for(SENIOR) == ["members", "staff"]
    assert N.audiences_for(ADMIN) == ["members", "staff", "admins"]
    assert N.audiences_for(OWNER) == ["members", "staff", "admins", "owners"]
    # The bot secret can name any user: it never reads staff notices
    assert N.audiences_for(BOT) == ["members"]


def test_each_role_sees_its_audiences_in_the_bell(bell):
    for audience in N.AUDIENCES:
        assert N.notify_audience(audience, f"for {audience}", "hi", href="/dashboard")
    assert bell.titles(MEMBER) == ["for members"]
    assert bell.titles(SENIOR) == ["for staff", "for members"]
    assert bell.titles(ADMIN) == ["for admins", "for staff", "for members"]
    assert bell.titles(OWNER) == ["for owners", "for admins", "for staff", "for members"]

    bell.who["user"] = OWNER
    item = bell.get("/api/user/notifications").get_json()["notifications"][0]
    assert item["id"].startswith("b_") and item["href"] == "/dashboard" and item["read"] is False


def test_audience_and_personal_notices_merge_newest_first(bell):
    from utils.ban_identifiers import notify_account

    N.notify_audience("members", "older broadcast")
    time.sleep(1.1)   # broadcasts keep seconds; personal notices milliseconds
    notify_account(MEMBER["user_id"], "personal", "")
    assert bell.titles(MEMBER) == ["personal", "older broadcast"]


def test_read_and_clear_are_per_account(bell):
    N.notify_audience("members", "everyone")
    bell.who["user"] = MEMBER
    assert bell.get("/api/user/notifications").get_json()["unreadCount"] == 1
    assert bell.post("/api/user/notifications/read").status_code == 200
    data = bell.get("/api/user/notifications").get_json()
    assert data["unreadCount"] == 0 and data["notifications"][0]["read"] is True

    assert bell.delete("/api/user/notifications").status_code == 200
    assert bell.titles(MEMBER) == []
    assert bell.titles(ADMIN) == ["everyone"]            # still there for everyone else

    N.notify_audience("members", "newer")
    assert bell.titles(MEMBER) == ["newer"]              # clearing only hides what was there
    bell.who["user"] = MEMBER
    assert bell.get("/api/user/notifications").get_json()["unreadCount"] == 1


def test_expired_notices_drop_out(bell):
    N.notify_audience("members", "gone", expires_at=int(time.time()) - 1)
    N.notify_audience("members", "here", expires_at=int(time.time()) + 3600)
    assert bell.titles(MEMBER) == ["here"]


def test_dedupe_keeps_one_copy():
    assert N.notify_audience("admins", "Kilala is offline", dedupe=("island_down:kilala", 1800))
    assert N.notify_audience("admins", "Kilala is offline", dedupe=("island_down:kilala", 1800)) is None
    assert N.notify_audience("admins", "Nook is offline", dedupe=("island_down:nook", 1800))


def test_links_stay_on_the_site():
    assert N.clean_href("/order") == "/order"
    for bad in ("https://evil.example", "//evil.example", "javascript:alert(1)", "/a b", "/x\\y", ""):
        assert N.clean_href(bad) is None


def test_admin_sends_lists_and_retracts(console, bell):
    r = console.post("/dashboard/api/notifications", json={
        "audience": "members", "title": "  Bundles  restocked ", "body": "New bundles are up.",
        "kind": "update", "href": "/bundles", "expires_hours": 24,
    })
    assert r.status_code == 201, r.get_json()
    notice_id = r.get_json()["id"]
    assert bell.titles(MEMBER) == ["Bundles restocked"]

    items = console.get("/dashboard/api/notifications").get_json()["items"]
    assert [(i["id"], i["audience"], i["kind"], i["created_by_name"]) for i in items] == [(notice_id, "members", "update", "admin")]

    assert console.delete(f"/dashboard/api/notifications/{notice_id}").status_code == 200
    assert bell.titles(MEMBER) == []
    assert console.delete(f"/dashboard/api/notifications/{notice_id}").status_code == 404


def test_send_to_one_member(console, bell):
    r = console.post("/dashboard/api/notifications", json={
        "audience": "member", "member": MEMBER["user_id"], "title": "About your order", "kind": "info",
    })
    assert r.status_code == 200, r.get_json()
    assert bell.titles(MEMBER) == ["About your order"]
    assert bell.titles(ADMIN) == []


@pytest.mark.parametrize("payload,field", [
    ({"audience": "members", "title": ""}, "title"),
    ({"audience": "members", "title": "x" * 200}, "title"),
    ({"audience": "everyone", "title": "x"}, "audience"),
    ({"audience": "members", "title": "x", "kind": "spam"}, "kind"),
    ({"audience": "members", "title": "x", "href": "https://evil.example"}, "href"),
    ({"audience": "members", "title": "x", "expires_hours": 0}, "expires_hours"),
    ({"audience": "member", "title": "x"}, "member"),
])
def test_bad_sends_are_refused(console, payload, field):
    r = console.post("/dashboard/api/notifications", json=payload)
    assert r.status_code == 400 and r.get_json()["field"] == field


def test_only_the_owner_sends_to_or_sees_owners(console):
    assert console.post("/dashboard/api/notifications", json={"audience": "owners", "title": "x"}).status_code == 403
    owners_id = N.notify_audience("owners", "restore finished")
    assert console.get("/dashboard/api/notifications").get_json()["items"] == []
    assert console.delete(f"/dashboard/api/notifications/{owners_id}").status_code == 403

    console.who["user"] = OWNER
    assert console.post("/dashboard/api/notifications", json={"audience": "owners", "title": "x"}).status_code == 201
    assert len(console.get("/dashboard/api/notifications").get_json()["items"]) == 2


@pytest.mark.parametrize("user", [SENIOR, MEMBER])
def test_senior_mods_and_members_cannot_send(console, user):
    console.who["user"] = user
    assert console.post("/dashboard/api/notifications", json={"audience": "members", "title": "x"}).status_code == 403
    assert console.get("/dashboard/api/notifications").status_code == 403


def test_island_outage_notices(monkeypatch):
    from utils import sysbot_telemetry as st

    monkeypatch.setattr(st, "_LAST_ONLINE", {})
    monkeypatch.setattr(st, "_DOWN_ALERTED", {})
    monkeypatch.setattr(st, "_island_has_notice", lambda name: False)
    t = 1_000_000.0

    st._track_island_outage("Neverseen", False, t + 9999)       # never online here: not reported
    st._track_island_outage("Kilala", True, t)
    st._track_island_outage("Kilala", False, t + 60)            # a blip
    st._track_island_outage("Kilala", False, t + 301)           # five minutes: reported once
    st._track_island_outage("Kilala", False, t + 400)
    st._track_island_outage("Kilala", True, t + 900)

    titles = [i["title"] for i in N.list_sent()["items"]]
    assert titles == ["Kilala is back online", "Kilala is offline"]
    assert all(i["audience"] == "admins" and i["href"] == "/dashboard/islands" for i in N.list_sent()["items"])


def test_island_under_a_notice_is_not_reported(monkeypatch):
    from utils import sysbot_telemetry as st

    monkeypatch.setattr(st, "_LAST_ONLINE", {})
    monkeypatch.setattr(st, "_DOWN_ALERTED", {})
    monkeypatch.setattr(st, "_island_has_notice", lambda name: True)
    st._track_island_outage("Kilala", True, 0)
    st._track_island_outage("Kilala", False, 400)
    st._track_island_outage("Kilala", True, 900)
    assert N.list_sent()["items"] == []
