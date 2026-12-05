"""Passport stamps: the daily check-in streak and milestone achievements.

The website stamps the passport once a day from the Today page (POST /api/user/passport-stamps/check-in)
and shows the streak and stamps on /me. Everything is decided here, on the server, from the database:

    user_checkins            one row per stamped day (unique per member and day)
    user_passport_progress   streak totals, grace tickets and the equipped frame
    user_achievements        stamps earned, kept forever once earned

Streak rules
    * A day is the member's own calendar date, sent by the browser. It must be within a day of the
      server's UTC date (every time zone is), and never earlier than their last check-in.
    * Checking in the day after the last one adds 1. Missing exactly one day spends a grace ticket
      (if they hold one) and the streak carries on; otherwise it restarts at 1.
    * Members start with one ticket, can hold at most one, and earn it back on every 7th day of a streak.

Milestones are re-checked on every read and check-in, so stamps for collections, critters and orders
appear the next time the member opens their passport. A stamp is never taken away.

Portable SQL only: production is MySQL, local runs and tests are SQLite. Dates are computed in Python.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import Any

logger = logging.getLogger("PassportStamps")

MAX_GRACE_TICKETS = 1
STARTING_GRACE_TICKETS = 1
TICKET_EVERY_DAYS = 7
RECENT_DAYS = 14

# Order statuses that mean the delivery happened ("sent" is what older Discord orders were marked).
DELIVERED_ORDER_STATUSES = ("completed", "sent")

_CRITTER_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "critter_categories.json")


# ── Catalog ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Frame:
    id: str
    label: str


@dataclass(frozen=True)
class Stamp:
    id: str
    title: str
    description: str
    icon: str          # Font Awesome solid icon name, without the "fa-" prefix
    color: str         # stamp art colour name the website maps to a palette
    metric: str        # which number this stamp counts
    goal: int
    frame: str | None = None   # passport frame this stamp unlocks


FRAMES: dict[str, Frame] = {f.id: f for f in (
    Frame("dodo", "Dodo Airlines"),
    Frame("leaf", "Leaf"),
    Frame("gold", "Golden"),
    Frame("ocean", "Ocean"),
    Frame("meadow", "Meadow"),
    Frame("coral", "Coral reef"),
    Frame("sunrise", "Sunrise"),
    Frame("starry", "Starry night"),
    Frame("rainbow", "Rainbow"),
)}

STAMPS: tuple[Stamp, ...] = (
    Stamp("first_flight", "First flight", "Complete your first order.", "plane-departure", "sky", "orders", 1),
    Stamp("frequent_flyer", "Frequent flyer", "Complete 10 orders.", "plane", "sky", "orders", 10, "dodo"),
    Stamp("collector_100", "Collector", "Collect 100 items.", "box-open", "leaf", "collection", 100, "leaf"),
    Stamp("collector_1000", "Curator", "Collect 1,000 items.", "crown", "gold", "collection", 1000, "gold"),
    Stamp("museum_fish", "Fish wing", "Catch every fish.", "fish", "sea", "fish", 80, "ocean"),
    Stamp("museum_bugs", "Bug wing", "Catch every bug.", "bug", "leaf", "bugs", 80, "meadow"),
    Stamp("museum_sea", "Deep sea wing", "Catch every sea creature.", "water", "coral", "sea", 40, "coral"),
    Stamp("streak_7", "Week of stamps", "Stamp your passport 7 days in a row.", "fire", "sun", "streak", 7, "sunrise"),
    Stamp("streak_30", "Island regular", "Stamp your passport 30 days in a row.", "fire-flame-curved", "sun", "streak", 30, "starry"),
    Stamp("streak_100", "Resident legend", "Stamp your passport 100 days in a row.", "star", "gold", "streak", 100, "rainbow"),
)
STAMPS_BY_ID = {s.id: s for s in STAMPS}


@lru_cache(maxsize=1)
def critter_categories() -> dict[str, frozenset[str]]:
    """Lower-case critter names per museum wing (data/critter_categories.json, from the website's dataset)."""
    try:
        with open(_CRITTER_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
        return {k: frozenset(str(n).lower() for n in v) for k, v in raw.items()}
    except Exception as exc:
        logger.warning("Could not load critter categories: %s", exc)
        return {"fish": frozenset(), "bugs": frozenset(), "sea": frozenset()}


# ── Streak rules (pure) ─────────────────────────────────────────────────────

@dataclass(frozen=True)
class Streak:
    current: int = 0
    longest: int = 0
    total: int = 0
    last_day: date | None = None
    grace_tickets: int = STARTING_GRACE_TICKETS


@dataclass(frozen=True)
class CheckinResult:
    streak: Streak
    checked_in: bool            # False when this day was already stamped
    used_grace: bool = False
    grace_day: date | None = None   # the missed day the ticket covered
    earned_ticket: bool = False


def apply_checkin(streak: Streak, day: date) -> CheckinResult:
    """The streak after stamping `day`. A day on or before the last stamp changes nothing."""
    if streak.last_day is not None and day <= streak.last_day:
        return CheckinResult(streak, checked_in=False)

    gap = (day - streak.last_day).days if streak.last_day else None
    tickets = streak.grace_tickets
    used_grace = False
    grace_day = None
    if gap == 1:
        current = streak.current + 1
    elif gap == 2 and tickets > 0 and streak.current > 0:
        tickets -= 1
        used_grace = True
        grace_day = day - timedelta(days=1)
        current = streak.current + 1
    else:
        current = 1

    earned_ticket = False
    if current % TICKET_EVERY_DAYS == 0 and tickets < MAX_GRACE_TICKETS:
        tickets += 1
        earned_ticket = True

    return CheckinResult(
        Streak(current=current, longest=max(streak.longest, current), total=streak.total + 1,
               last_day=day, grace_tickets=tickets),
        checked_in=True, used_grace=used_grace, grace_day=grace_day, earned_ticket=earned_ticket,
    )


def streak_status(streak: Streak, today: date) -> tuple[str, int]:
    """(status, streak to show) as seen on `today`.

    checked_in  stamped today
    pending     stamped yesterday: stamp today to keep it going
    grace       missed yesterday, but a grace ticket will cover it if they stamp today
    broken      the streak is over; the next stamp starts again at 1
    new         never stamped
    """
    if streak.last_day is None:
        return "new", 0
    gap = (today - streak.last_day).days
    if gap <= 0:
        return "checked_in", streak.current
    if gap == 1:
        return "pending", streak.current
    if gap == 2 and streak.grace_tickets > 0 and streak.current > 0:
        return "grace", streak.current
    return "broken", 0


def parse_day(value: Any, *, now: datetime | None = None) -> date | None:
    """The member's local date from 'YYYY-MM-DD', or None if missing, malformed, or not a real 'today'.

    Every time zone's date is the UTC date, the day before, or the day after.
    """
    now = now or datetime.now(timezone.utc)
    utc_today = now.date()
    if value in (None, ""):
        return utc_today
    try:
        day = date.fromisoformat(str(value).strip())
    except ValueError:
        return None
    if abs((day - utc_today).days) > 1:
        return None
    return day


# ── Database ────────────────────────────────────────────────────────────────

def _to_day(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def load_streak(conn, user_id: str) -> tuple[Streak, str | None]:
    """(streak, equipped frame id) for a member; defaults when they have never stamped."""
    row = conn.execute(
        "SELECT current_streak, longest_streak, total_checkins, last_checkin_day, grace_tickets, equipped_frame "
        "FROM user_passport_progress WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    if not row:
        return Streak(), None
    return Streak(
        current=int(row["current_streak"] or 0),
        longest=int(row["longest_streak"] or 0),
        total=int(row["total_checkins"] or 0),
        last_day=_to_day(row["last_checkin_day"]),
        grace_tickets=int(row["grace_tickets"] if row["grace_tickets"] is not None else STARTING_GRACE_TICKETS),
    ), row["equipped_frame"]


def _save_streak(conn, user_id: str, streak: Streak) -> None:
    now = int(time.time())
    conn.execute(
        "INSERT OR IGNORE INTO user_passport_progress "
        "(user_id, current_streak, longest_streak, total_checkins, last_checkin_day, grace_tickets, updated_at) "
        "VALUES (?, 0, 0, 0, NULL, ?, ?)",
        (user_id, STARTING_GRACE_TICKETS, now),
    )
    conn.execute(
        "UPDATE user_passport_progress SET current_streak = ?, longest_streak = ?, total_checkins = ?, "
        "last_checkin_day = ?, grace_tickets = ?, updated_at = ? WHERE user_id = ?",
        (streak.current, streak.longest, streak.total,
         streak.last_day.isoformat() if streak.last_day else None, streak.grace_tickets, now, user_id),
    )


def check_in(conn, user_id: str, day: date) -> CheckinResult:
    """Stamp `day`. The unique (user_id, day) row makes a double tap or second tab a no-op. Caller commits."""
    streak, _ = load_streak(conn, user_id)
    if streak.last_day is not None and day <= streak.last_day:
        return CheckinResult(streak, checked_in=False)

    now = int(time.time())
    cur = conn.execute(
        "INSERT OR IGNORE INTO user_checkins (user_id, day, is_grace, created_at) VALUES (?, ?, 0, ?)",
        (user_id, day.isoformat(), now),
    )
    if not cur.rowcount:
        return CheckinResult(streak, checked_in=False)

    result = apply_checkin(streak, day)
    if result.grace_day:
        conn.execute(
            "INSERT OR IGNORE INTO user_checkins (user_id, day, is_grace, created_at) VALUES (?, ?, 1, ?)",
            (user_id, result.grace_day.isoformat(), now),
        )
    _save_streak(conn, user_id, result.streak)
    return result


def recent_days(conn, user_id: str, today: date, days: int = RECENT_DAYS) -> list[dict[str, Any]]:
    """The last `days` days, oldest first: {"day", "stamped", "grace"} for the calendar strip."""
    start = today - timedelta(days=days - 1)
    rows = conn.execute(
        "SELECT day, is_grace FROM user_checkins WHERE user_id = ? AND day >= ? AND day <= ?",
        (user_id, start.isoformat(), today.isoformat()),
    ).fetchall()
    marks = {}
    for r in rows:
        d = _to_day(r["day"])
        if d:
            marks[d] = bool(int(r["is_grace"] or 0))
    out = []
    for i in range(days):
        d = start + timedelta(days=i)
        out.append({"day": d.isoformat(), "stamped": d in marks and not marks[d], "grace": marks.get(d, False)})
    return out


def _count(conn, sql: str, params: tuple) -> int:
    try:
        row = conn.execute(sql, params).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception as exc:
        logger.warning("[PassportStamps] count failed: %s", exc)
        return 0


def _order_ids(user_id: str, order_user_ids: list[str]) -> list[str]:
    return list(dict.fromkeys(i for i in order_user_ids if i)) or [user_id]


def gather_metrics(conn, user_id: str, order_user_ids: list[str], streak: Streak) -> dict[str, int]:
    """The numbers each stamp counts, straight from the database."""
    order_ids = _order_ids(user_id, order_user_ids)
    id_marks = ",".join("?" for _ in order_ids)
    status_marks = ",".join("?" for _ in DELIVERED_ORDER_STATUSES)
    from utils import user_items
    try:
        user_items.ensure(conn)  # the old collection table is moved in before it is counted
    except Exception as exc:
        logger.warning("[PassportStamps] user_items unavailable: %s", exc)
    metrics = {
        "orders": _count(
            conn,
            f"SELECT COUNT(*) FROM order_bot_queue WHERE user_id IN ({id_marks}) AND status IN ({status_marks})",
            tuple(order_ids) + DELIVERED_ORDER_STATUSES,
        ),
        "collection": _count(conn, "SELECT COUNT(*) FROM user_items WHERE user_id = ? AND list_name = 'collection'",
                             (user_id,)),
        "streak": streak.longest,
    }

    # A museum wing counts critters caught in either hemisphere.
    caught: set[str] = set()
    try:
        rows = conn.execute("SELECT critter_name FROM user_caught_critters WHERE user_id = ?", (user_id,)).fetchall()
        caught = {str(r["critter_name"] or "").strip().lower() for r in rows}
    except Exception as exc:
        logger.warning("[PassportStamps] critter read failed: %s", exc)
    for wing, names in critter_categories().items():
        metrics[wing] = len(caught & names)
    return metrics


def earned_stamps(conn, user_id: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT achievement_id, earned_at FROM user_achievements WHERE user_id = ?", (user_id,)
    ).fetchall()
    return {str(r["achievement_id"]): int(r["earned_at"] or 0) for r in rows}


def _epoch(value: Any) -> int | None:
    """Unix seconds from an epoch number, a datetime, or an ISO string (naive values are UTC, as the API writes them)."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        secs = float(value)
        return int(secs / 1000) if secs > 1e11 else int(secs)   # tolerate milliseconds
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.isdigit():
            return _epoch(int(text))
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def milestone_time(conn, stamp: Stamp, user_id: str, order_user_ids: list[str]) -> int | None:
    """When the member actually reached `stamp`'s goal, from the rows that count toward it.

    Orders: when the goal-th delivered order was placed. Collection: when the goal-th item was added.
    Museum wing: when the last critter of the wing was first caught. None when the rows don't say
    (streak stamps are earned at the check-in that reaches them, so "now" is already right).
    """
    nth = int(stamp.goal) - 1
    try:
        if stamp.metric == "orders":
            ids = _order_ids(user_id, order_user_ids)
            id_marks = ",".join("?" for _ in ids)
            status_marks = ",".join("?" for _ in DELIVERED_ORDER_STATUSES)
            row = conn.execute(
                f"SELECT created_at FROM order_bot_queue WHERE user_id IN ({id_marks}) AND status IN ({status_marks}) "
                f"ORDER BY created_at ASC LIMIT 1 OFFSET {nth}",
                tuple(ids) + DELIVERED_ORDER_STATUSES,
            ).fetchone()
            return _epoch(row[0]) if row else None
        if stamp.metric == "collection":
            row = conn.execute(
                f"SELECT created_at FROM user_items WHERE user_id = ? AND list_name = 'collection' "
                f"ORDER BY created_at ASC, id ASC LIMIT 1 OFFSET {nth}",
                (user_id,),
            ).fetchone()
            return _epoch(row[0]) if row else None
        wing = critter_categories().get(stamp.metric)
        if wing:
            rows = conn.execute(
                "SELECT critter_name, caught_at FROM user_caught_critters WHERE user_id = ?", (user_id,)
            ).fetchall()
            first_caught: dict[str, int] = {}
            for r in rows:
                name = str(r["critter_name"] or "").strip().lower()
                ts = _epoch(r["caught_at"])
                if name in wing and ts is not None and (name not in first_caught or ts < first_caught[name]):
                    first_caught[name] = ts
            return max(first_caught.values()) if len(first_caught) == len(wing) else None
    except Exception as exc:
        logger.warning("[PassportStamps] could not date %s for %s: %s", stamp.id, user_id, exc)
    return None


def award_stamps(conn, user_id: str, metrics: dict[str, int], earned: dict[str, int],
                 order_user_ids: list[str] | None = None) -> list[Stamp]:
    """Insert every stamp whose goal is met and that isn't earned yet. Returns the new ones. Caller commits.

    Each stamp is dated when the goal was really reached (milestone_time), so stamps backfilled for
    long-time members show when they placed that order or caught that critter, not today.
    """
    now = int(time.time())
    new: list[Stamp] = []
    for stamp in STAMPS:
        if stamp.id in earned or metrics.get(stamp.metric, 0) < stamp.goal:
            continue
        when = milestone_time(conn, stamp, user_id, order_user_ids or [])
        earned_at = min(when, now) if when else now
        cur = conn.execute(
            "INSERT OR IGNORE INTO user_achievements (user_id, achievement_id, earned_at) VALUES (?, ?, ?)",
            (user_id, stamp.id, earned_at),
        )
        if cur.rowcount:
            earned[stamp.id] = earned_at
            new.append(stamp)
    return new


def unlocked_frames(earned: dict[str, int]) -> list[str]:
    return [s.frame for s in STAMPS if s.frame and s.id in earned]


def set_frame(conn, user_id: str, frame: str | None) -> None:
    """Equip a frame (or None to remove it). Caller has checked the member unlocked it, and commits."""
    now = int(time.time())
    conn.execute(
        "INSERT OR IGNORE INTO user_passport_progress "
        "(user_id, current_streak, longest_streak, total_checkins, last_checkin_day, grace_tickets, updated_at) "
        "VALUES (?, 0, 0, 0, NULL, ?, ?)",
        (user_id, STARTING_GRACE_TICKETS, now),
    )
    conn.execute(
        "UPDATE user_passport_progress SET equipped_frame = ?, updated_at = ? WHERE user_id = ?",
        (frame, now, user_id),
    )


def notify_new_stamps(user_id: str, stamps: list[Stamp]) -> None:
    """One bell notice for the stamps just earned. Call after committing: it opens its own connection."""
    if not stamps:
        return
    try:
        from utils.ban_identifiers import notify_account

        if len(stamps) == 1:
            s = stamps[0]
            title = f"New passport stamp: {s.title}"
            body = s.description + (f" You unlocked the {FRAMES[s.frame].label} passport frame." if s.frame else "")
        else:
            title = f"{len(stamps)} new passport stamps"
            body = ", ".join(s.title for s in stamps) + ". See them on your passport."
        notify_account(user_id, title, body, "info")
    except Exception as exc:
        logger.warning("[PassportStamps] notice failed for %s: %s", user_id, exc)


# ── Response ────────────────────────────────────────────────────────────────

def build_payload(conn, user_id: str, today: date, streak: Streak, frame: str | None,
                  metrics: dict[str, int], earned: dict[str, int]) -> dict[str, Any]:
    status, shown = streak_status(streak, today)
    unlocked = unlocked_frames(earned)
    return {
        "ok": True,
        "today": today.isoformat(),
        "streak": {
            "status": status,
            "current": shown,
            "longest": streak.longest,
            "total": streak.total,
            "lastCheckIn": streak.last_day.isoformat() if streak.last_day else None,
            "graceTickets": streak.grace_tickets,
            "maxGraceTickets": MAX_GRACE_TICKETS,
            "ticketEveryDays": TICKET_EVERY_DAYS,
            "recent": recent_days(conn, user_id, today),
        },
        "stamps": [
            {
                "id": s.id,
                "title": s.title,
                "description": s.description,
                "icon": s.icon,
                "color": s.color,
                "goal": s.goal,
                "progress": min(metrics.get(s.metric, 0), s.goal),
                "earned": s.id in earned,
                "earnedAt": earned.get(s.id),
                "frame": s.frame,
            }
            for s in STAMPS
        ],
        "frames": {
            "available": [{"id": f.id, "label": f.label, "unlocked": f.id in unlocked} for f in FRAMES.values()],
            # A frame whose stamp is somehow gone is not shown.
            "equipped": frame if frame in unlocked else None,
        },
    }


def refresh(conn, user_id: str, order_user_ids: list[str], today: date,
            streak: Streak | None = None, frame: str | None = None) -> tuple[dict[str, Any], list[Stamp]]:
    """Award any stamps now due and build the response. Caller commits, then calls notify_new_stamps."""
    if streak is None:
        streak, frame = load_streak(conn, user_id)
    metrics = gather_metrics(conn, user_id, order_user_ids, streak)
    earned = earned_stamps(conn, user_id)
    new = award_stamps(conn, user_id, metrics, earned, order_user_ids)
    return build_payload(conn, user_id, today, streak, frame, metrics, earned), new
