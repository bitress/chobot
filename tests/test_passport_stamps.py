"""Passport stamps: daily streak rules, grace tickets, milestone stamps and frames."""

from datetime import date, datetime, timedelta, timezone

import pytest

from utils import database, passport_stamps as ps
from utils.config import Config
from utils.database import connect_db

USER = {"user_id": "web_42", "discord_id": "123456789012345678", "username": "resident"}
D = date(2026, 12, 1)


def day(n: int) -> date:
    return D + timedelta(days=n)


# ── Rules ───────────────────────────────────────────────────────────────────

def test_consecutive_days_grow_the_streak():
    s = ps.Streak()
    for n in range(3):
        r = ps.apply_checkin(s, day(n))
        assert r.checked_in
        s = r.streak
    assert (s.current, s.longest, s.total, s.last_day) == (3, 3, 3, day(2))


def test_same_or_earlier_day_changes_nothing():
    s = ps.apply_checkin(ps.Streak(), day(5)).streak
    assert ps.apply_checkin(s, day(5)) == ps.CheckinResult(s, checked_in=False)
    assert ps.apply_checkin(s, day(4)).checked_in is False


def test_one_missed_day_spends_the_grace_ticket():
    s = ps.Streak(current=4, longest=4, total=4, last_day=day(0), grace_tickets=1)
    r = ps.apply_checkin(s, day(2))
    assert r.used_grace and r.grace_day == day(1)
    assert (r.streak.current, r.streak.grace_tickets, r.streak.total) == (5, 0, 5)

    # No ticket left: the next miss restarts it, but the best streak is kept
    r2 = ps.apply_checkin(r.streak, day(4))
    assert not r2.used_grace and r2.streak.current == 1 and r2.streak.longest == 5


def test_two_missed_days_restart_even_with_a_ticket():
    s = ps.Streak(current=9, longest=9, total=9, last_day=day(0), grace_tickets=1)
    r = ps.apply_checkin(s, day(3))
    assert r.streak.current == 1 and r.streak.grace_tickets == 1 and not r.used_grace


def test_ticket_comes_back_every_seventh_day_and_caps_at_one():
    s = ps.Streak(current=6, longest=6, total=6, last_day=day(0), grace_tickets=0)
    r = ps.apply_checkin(s, day(1))
    assert r.earned_ticket and r.streak.grace_tickets == 1
    held = ps.Streak(current=13, longest=13, total=13, last_day=day(0), grace_tickets=1)
    r = ps.apply_checkin(held, day(1))
    assert not r.earned_ticket and r.streak.grace_tickets == 1


@pytest.mark.parametrize("last,tickets,expected", [
    (None, 1, ("new", 0)),
    (day(10), 1, ("checked_in", 3)),
    (day(9), 1, ("pending", 3)),
    (day(8), 1, ("grace", 3)),
    (day(8), 0, ("broken", 0)),
    (day(5), 1, ("broken", 0)),
])
def test_streak_status(last, tickets, expected):
    s = ps.Streak(current=3 if last else 0, longest=3, total=3, last_day=last, grace_tickets=tickets)
    assert ps.streak_status(s, day(10)) == expected


def test_parse_day_accepts_only_a_real_today():
    now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    assert ps.parse_day(None, now=now) == date(2026, 12, 4)
    assert ps.parse_day("2026-12-03", now=now) == date(2026, 12, 3)
    assert ps.parse_day("2026-12-05", now=now) == date(2026, 12, 5)
    assert ps.parse_day("2026-12-06", now=now) is None
    assert ps.parse_day("2026-11-30", now=now) is None
    assert ps.parse_day("12/04/2026", now=now) is None


def test_critter_wings_match_the_website_dataset():
    wings = ps.critter_categories()
    assert {k: len(v) for k, v in wings.items()} == {"fish": 80, "bugs": 80, "sea": 40}
    assert {s.goal for s in ps.STAMPS if s.metric in wings} == {80, 40}
    assert all(s.frame in ps.FRAMES for s in ps.STAMPS if s.frame)


# ── API ─────────────────────────────────────────────────────────────────────

@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    from api import flask_api
    import utils.unified_auth as ua
    who = {"user": USER}
    monkeypatch.setattr(flask_api, "_current_auth_user", lambda **_: who["user"])
    monkeypatch.setattr(ua, "resolve_all_user_ids", lambda u: [USER["user_id"], USER["discord_id"]])
    c = flask_api.app.test_client()
    c.who = who
    yield c
    database.get_engine.cache_clear()


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _sql(sql, params=()):
    conn = connect_db()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _rows(sql, params=()):
    conn = connect_db()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def test_needs_sign_in(client):
    client.who["user"] = None
    assert client.get("/api/user/passport-stamps").status_code == 401
    assert client.post("/api/user/passport-stamps/check-in", json={}).status_code == 401
    assert client.put("/api/user/passport-stamps/frame", json={"frame": None}).status_code == 401
    client.who["user"] = {"user_id": "bot_system", "_internal_secret_auth": True}
    assert client.get("/api/user/passport-stamps").status_code == 401


def test_new_member_sees_an_empty_passport(client):
    body = client.get(f"/api/user/passport-stamps?date={_today()}").get_json()
    assert body["streak"]["status"] == "new" and body["streak"]["current"] == 0
    assert body["streak"]["graceTickets"] == 1 and len(body["streak"]["recent"]) == ps.RECENT_DAYS
    assert all(not s["earned"] for s in body["stamps"]) and body["frames"]["equipped"] is None
    assert client.get("/api/user/passport-stamps?date=1999-01-01").status_code == 400


def test_check_in_once_a_day(client):
    r = client.post("/api/user/passport-stamps/check-in", json={"date": _today()}).get_json()
    assert r["checkedIn"] is True and r["streak"]["status"] == "checked_in" and r["streak"]["current"] == 1
    assert r["streak"]["recent"][-1] == {"day": _today(), "stamped": True, "grace": False}

    again = client.post("/api/user/passport-stamps/check-in", json={"date": _today()}).get_json()
    assert again["checkedIn"] is False and again["streak"]["total"] == 1
    assert len(_rows("SELECT * FROM user_checkins")) == 1
    assert client.post("/api/user/passport-stamps/check-in", data="x",
                       content_type="text/plain").status_code == 415


def test_grace_day_is_recorded_and_shown(client):
    today = datetime.now(timezone.utc).date()
    conn = connect_db()
    try:
        for n in (5, 4, 3, 2):
            assert ps.check_in(conn, USER["user_id"], today - timedelta(days=n)).checked_in
        conn.commit()
    finally:
        conn.close()
    # Yesterday was missed; today's stamp spends the ticket
    r = client.post("/api/user/passport-stamps/check-in", json={"date": today.isoformat()}).get_json()
    assert r["usedGrace"] is True and r["streak"]["current"] == 5 and r["streak"]["graceTickets"] == 0
    recent = r["streak"]["recent"]
    assert recent[-2] == {"day": (today - timedelta(days=1)).isoformat(), "stamped": False, "grace": True}
    assert r["streak"]["total"] == 5


def test_milestones_come_from_the_database(client):
    uid = USER["user_id"]
    for i in range(100):
        _sql("INSERT INTO user_items (user_id, list_name, item_id, created_at) VALUES (?, 'collection', ?, 'x')", (uid, f"i{i}"))
    for name in ps.critter_categories()["sea"]:
        # Stored in the website's title case, split across hemispheres
        hemi = "south" if len(name) % 2 else "north"
        _sql("INSERT INTO user_caught_critters (user_id, critter_name, hemisphere, caught_at) VALUES (?, ?, ?, 'x')",
             (uid, name.title(), hemi))
    # One delivered order under the linked Discord id, one cancelled
    for oid, status in (("o1", "completed"), ("o2", "cancelled")):
        _sql("INSERT INTO order_bot_queue (id, user_id, command, order_type, status, queue_position, "
             "estimated_minutes, created_at, updated_at) VALUES (?, ?, 'x', 'order', ?, 1, 1, 0, 0)",
             (oid, USER["discord_id"], status))

    body = client.get(f"/api/user/passport-stamps?date={_today()}").get_json()
    earned = {s["id"] for s in body["stamps"] if s["earned"]}
    assert earned == {"first_flight", "collector_100", "museum_sea"}
    assert sorted(body["newStamps"]) == sorted(earned)
    progress = {s["id"]: (s["progress"], s["goal"]) for s in body["stamps"]}
    assert progress["frequent_flyer"] == (1, 10) and progress["museum_fish"] == (0, 80)

    notes = _rows("SELECT title FROM user_in_app_notifications WHERE user_id = ?", (uid,))
    assert [n["title"] for n in notes] == ["3 new passport stamps"]

    # Stamps are kept even after the collection shrinks, and not announced twice
    _sql("DELETE FROM user_items")
    again = client.get(f"/api/user/passport-stamps?date={_today()}").get_json()
    assert {s["id"] for s in again["stamps"] if s["earned"]} == earned and again["newStamps"] == []
    assert len(_rows("SELECT * FROM user_in_app_notifications")) == 1


def _ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp())


def test_stamps_are_dated_when_the_goal_was_reached(client):
    uid = USER["user_id"]
    # Orders: the first delivered one (by when it was placed), not a cancelled earlier one, not today
    for oid, status, placed in (("a", "cancelled", "2025-01-02T10:00:00"), ("b", "completed", "2025-03-14T18:30:00"),
                                ("c", "sent", "2025-06-01T09:00:00")):
        _sql("INSERT INTO order_bot_queue (id, user_id, command, order_type, status, queue_position, "
             "estimated_minutes, created_at, updated_at) VALUES (?, ?, 'x', 'order', ?, 1, 1, ?, ?)",
             (oid, USER["discord_id"], status, _ts(placed), _ts(placed) + 300))
    # Collection: the 100th item added (ISO strings, as the API writes them)
    for i in range(120):
        added = (datetime(2025, 5, 1) + timedelta(days=i)).isoformat()
        _sql("INSERT INTO user_items (user_id, list_name, item_id, created_at) VALUES (?, 'collection', ?, ?)", (uid, f"i{i}", added))
    # Deep sea wing: the day the last one was first caught; a later re-catch in the other hemisphere doesn't count
    sea = sorted(ps.critter_categories()["sea"])
    for i, name in enumerate(sea):
        caught = (datetime(2025, 7, 1) + timedelta(days=i)).isoformat()
        _sql("INSERT INTO user_caught_critters (user_id, critter_name, hemisphere, caught_at) VALUES (?, ?, 'north', ?)",
             (uid, name.title(), caught))
    _sql("INSERT INTO user_caught_critters (user_id, critter_name, hemisphere, caught_at) VALUES (?, ?, 'south', ?)",
         (uid, sea[-1].title(), "2026-01-01T00:00:00"))

    body = client.get(f"/api/user/passport-stamps?date={_today()}").get_json()
    when = {s["id"]: s["earnedAt"] for s in body["stamps"] if s["earned"]}
    assert when == {
        "first_flight": _ts("2025-03-14T18:30:00"),
        "collector_100": _ts((datetime(2025, 5, 1) + timedelta(days=99)).isoformat()),
        "museum_sea": _ts((datetime(2025, 7, 1) + timedelta(days=len(sea) - 1)).isoformat()),
    }

    # A streak stamp is dated at the check-in that reached it
    conn = connect_db()
    try:
        today = datetime.now(timezone.utc).date()
        for n in range(6, 0, -1):
            ps.check_in(conn, uid, today - timedelta(days=n))
        conn.commit()
    finally:
        conn.close()
    before = int(datetime.now(timezone.utc).timestamp())
    r = client.post("/api/user/passport-stamps/check-in", json={"date": _today()}).get_json()
    assert r["newStamps"] == ["streak_7"]
    assert next(s for s in r["stamps"] if s["id"] == "streak_7")["earnedAt"] >= before


def test_epoch_reads_every_stored_format():
    assert ps._epoch(1787369206) == 1787369206
    assert ps._epoch(1787369206415) == 1787369206          # milliseconds
    assert ps._epoch("2025-03-14T18:30:00") == _ts("2025-03-14T18:30:00")
    assert ps._epoch("2025-03-14T18:30:00.123456") == _ts("2025-03-14T18:30:00")
    assert ps._epoch(datetime(2025, 3, 14, 18, 30)) == _ts("2025-03-14T18:30:00")
    assert ps._epoch(None) is None and ps._epoch("soon") is None


def test_frames_must_be_unlocked(client):
    put = lambda f: client.put("/api/user/passport-stamps/frame", json={"frame": f})
    assert put("nope").status_code == 400
    assert put("leaf").status_code == 403

    _sql("INSERT INTO user_achievements (user_id, achievement_id, earned_at) VALUES (?, 'collector_100', 1)",
         (USER["user_id"],))
    assert put("leaf").get_json() == {"ok": True, "equipped": "leaf"}
    body = client.get("/api/user/passport-stamps").get_json()
    assert body["frames"]["equipped"] == "leaf"
    assert {f["id"] for f in body["frames"]["available"] if f["unlocked"]} == {"leaf"}
    assert put(None).get_json() == {"ok": True, "equipped": None}
