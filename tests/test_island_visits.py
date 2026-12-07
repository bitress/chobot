"""/me island visit log (/api/user/island-visits)."""

import json
import time

import pytest
from flask import Flask

from utils import database
from utils.config import Config

DISCORD = "712983261684432897"
WEB = "cp_usr_abc"
OTHER = "811111111111111111"


@pytest.fixture()
def env(tmp_path, monkeypatch):

    from api import flask_api, island_visits
    from utils import unified_auth as ua

    conn = database.connect_db()
    for col in ("logger_verdict VARCHAR(48)", "logger_detail TEXT"):
        try:
            conn.execute(f"ALTER TABLE island_visits ADD COLUMN {col}")
        except Exception:
            pass  # the schema already has it

    now = int(time.time())

    def visit(dest, ts, user_id=None, ign="Bit", detail=None, kind="sub"):
        cur = conn.execute(
            "INSERT INTO island_visits (ign, origin_island, destination, user_id, authorized, timestamp, island_type, "
            "has_island_access, review_status, logger_detail, logger_verdict) "
            "VALUES (%s, 'Home', %s, %s, 1, %s, %s, 1, 'actioned', %s, 'unknown')",
            (ign, dest, user_id, ts, kind, json.dumps(detail) if detail else None))
        return cur.lastrowid

    old = now - 90 * 86400
    for i in range(4):
        visit("KIWI", old + i, user_id=int(DISCORD))
    visit("MANGO", now - 3600, user_id=int(DISCORD), kind="free")
    visit("KIWI", now - 60, user_id=None)  # same IGN, someone else: must not count
    visit("KIWI", now - 30, user_id=int(OTHER))
    visit("PEACH", now - 120, ign="Webby", detail={"member": {"id": WEB, "name": "Webby"}})
    conn.commit()
    conn.close()

    state = {"user": None, "links": {}}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda: state["user"])
    monkeypatch.setattr(ua, "resolve_all_user_ids", lambda u: state["links"].get(u.get("user_id"), [u.get("user_id")]))

    app = Flask(__name__)
    app.register_blueprint(island_visits.island_visits_bp)
    yield app.test_client(), state, now


def test_requires_sign_in(env):
    c, _, _ = env
    assert c.get("/api/user/island-visits").status_code == 401


def test_discord_member_log_and_summary(env):
    c, state, now = env
    state["user"] = {"user_id": DISCORD}
    data = c.get("/api/user/island-visits").get_json()
    assert [v["island"] for v in data["visits"]] == ["MANGO", "KIWI", "KIWI", "KIWI", "KIWI"]
    assert data["visits"][0]["islandType"] == "free" and data["visits"][0]["ign"] == "Bit"
    # Moderation details never reach the member
    assert not {"review_status", "logger_verdict", "logger_detail", "handled_by"} & set(data["visits"][0])
    s = data["summary"]
    assert (s["total"], s["islands"], s["recent"]) == (5, 2, 1)
    assert s["topIslands"][0]["name"] == "KIWI" and s["topIslands"][0]["visits"] == 4
    assert s["lastAt"] == now - 3600 and s["firstAt"] == now - 90 * 86400


def test_paging(env):
    c, state, _ = env
    state["user"] = {"user_id": DISCORD}
    p1 = c.get("/api/user/island-visits?limit=3").get_json()
    assert len(p1["visits"]) == 3 and p1["nextBefore"] and p1["summary"]
    p2 = c.get(f"/api/user/island-visits?limit=3&before={p1['nextBefore']}").get_json()
    assert len(p2["visits"]) == 2 and p2["nextBefore"] is None and p2["summary"] is None


def test_numbered_pages(env):
    c, state, _ = env
    state["user"] = {"user_id": WEB}
    state["links"][WEB] = [WEB, DISCORD, f"discord_{DISCORD}"]  # both matches: PEACH (website) + 5 Discord flights
    p1 = c.get("/api/user/island-visits?limit=4&page=1").get_json()
    assert (p1["page"], p1["total"], p1["pages"]) == (1, 6, 2) and p1["summary"]
    assert [v["island"] for v in p1["visits"]] == ["PEACH", "MANGO", "KIWI", "KIWI"]
    p2 = c.get("/api/user/island-visits?limit=4&page=2").get_json()
    assert (p2["page"], p2["total"], p2["pages"]) == (2, 6, 2) and p2["summary"] is None
    assert [v["island"] for v in p2["visits"]] == ["KIWI", "KIWI"] and p2["nextBefore"] is None
    # Past the end: an empty page, not an error
    assert c.get("/api/user/island-visits?limit=4&page=9").get_json()["visits"] == []
    state["user"] = {"user_id": "cp_usr_nobody"}
    assert c.get("/api/user/island-visits?page=1").get_json() | {"summary": None} == {
        "visits": [], "nextBefore": None, "summary": None, "page": 1, "total": 0, "pages": 0}


def test_website_account_with_linked_discord(env):
    c, state, _ = env
    state["user"] = {"user_id": WEB}
    state["links"][WEB] = [WEB, "999", "patreon_999", DISCORD, f"discord_{DISCORD}"]
    data = c.get("/api/user/island-visits").get_json()
    assert [v["island"] for v in data["visits"]] == ["PEACH", "MANGO", "KIWI", "KIWI", "KIWI", "KIWI"]
    assert data["summary"]["total"] == 6 and data["summary"]["islands"] == 3


def test_website_only_and_no_flights(env):
    c, state, _ = env
    state["user"] = {"user_id": WEB}
    assert [v["ign"] for v in c.get("/api/user/island-visits").get_json()["visits"]] == ["Webby"]
    state["user"] = {"user_id": "cp_usr_nobody"}
    data = c.get("/api/user/island-visits").get_json()
    assert data["visits"] == [] and data["summary"]["total"] == 0
