"""Spot members whose Dodo-code reveals keep being followed by strangers.

One unknown traveler after someone's reveal is a guess; the same person's reveals being
followed by several different unknown travelers in a week is a pattern worth a mod's look.
For each flagged flight in the window (unknown traveler, or a member whose nickname didn't
match and who didn't reveal the code), we look at who revealed that island's code in the
half hour before. When only one or two people did, each of them gets the stranger counted.
A revealer with enough distinct strangers is reported once (again only if it grows).
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict

from utils.helpers import clean_text

logger = logging.getLogger("CodeSharing")

WINDOW_DAYS = 7
MIN_STRANGERS = 3          # distinct stranger IGNs before we say anything
LEAD_SECONDS = 30 * 60     # reveal at most this long before the flight
GRACE_SECONDS = 120        # flight log can land just before the reveal row
MAX_REVEALERS = 2          # busier windows can't be pinned on anyone
REALERT_GROWTH = 3         # re-report a revealer once they gain this many more strangers
STRANGER_VERDICTS = ("unknown_traveler", "dodo_not_revealed")

_TABLE_READY = False


def _ensure_table(conn) -> None:
    global _TABLE_READY
    if _TABLE_READY:
        return
    conn.execute(
        "CREATE TABLE IF NOT EXISTS code_sharing_alerts ("
        "revealer_id VARCHAR(64) NOT NULL PRIMARY KEY, "
        "strangers INTEGER NOT NULL DEFAULT 0, "
        "alerted_at BIGINT NOT NULL DEFAULT 0)"
    )
    conn.commit()
    _TABLE_READY = True


def find_suspects(now: int | None = None) -> list[dict]:
    """Revealers whose reveals were followed by >= MIN_STRANGERS distinct strangers in the window.

    Each: {revealer_id, name, strangers: [{visit_id, ign, origin, destination, timestamp}]},
    most strangers first. Blocking."""
    from utils.database import connect_db

    now = int(now or time.time())
    since = now - WINDOW_DAYS * 86400
    ph = ",".join("?" for _ in STRANGER_VERDICTS)
    with connect_db() as conn:
        visits = conn.execute(
            f"SELECT id, ign, origin_island, destination, timestamp, user_id FROM island_visits "
            f"WHERE timestamp >= ? AND logger_verdict IN ({ph})",
            (since, *STRANGER_VERDICTS),
        ).fetchall()
        if not visits:
            return []
        reveals = conn.execute(
            "SELECT user_id, island_clean, created_at, nickname, username FROM dodo_reveal_messages "
            "WHERE created_at >= ?",
            (since - LEAD_SECONDS,),
        ).fetchall()

    by_island: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
    names: dict[str, str] = {}
    for uid, island, created_at, nickname, username in reveals:
        uid = str(uid or "")
        if not uid:
            continue
        by_island[str(island or "")].append((int(created_at or 0), uid, nickname or username or uid))
        names.setdefault(uid, nickname or username or uid)

    hits: dict[str, dict[str, dict]] = defaultdict(dict)  # revealer -> clean IGN -> flight
    for visit_id, ign, origin, destination, ts, traveler in visits:
        ts = int(ts or 0)
        revealers = {
            uid for created_at, uid, _ in by_island.get(clean_text(destination or ""), [])
            if ts - LEAD_SECONDS <= created_at <= ts + GRACE_SECONDS
        }
        revealers.discard(str(traveler or ""))  # their own reveal isn't sharing
        if not revealers or len(revealers) > MAX_REVEALERS:
            continue
        key = clean_text(ign or "")
        for uid in revealers:
            hits[uid].setdefault(key, {
                "visit_id": visit_id, "ign": ign, "origin": origin, "destination": destination, "timestamp": ts,
            })

    suspects = [
        {"revealer_id": uid, "name": names.get(uid, uid),
         "strangers": sorted(flights.values(), key=lambda f: f["timestamp"], reverse=True)}
        for uid, flights in hits.items() if len(flights) >= MIN_STRANGERS
    ]
    suspects.sort(key=lambda s: len(s["strangers"]), reverse=True)
    return suspects


def new_reports(now: int | None = None) -> list[dict]:
    """Suspects not reported yet, or grown by REALERT_GROWTH since; marks them reported. Blocking."""
    from utils.database import connect_db

    now = int(now or time.time())
    suspects = find_suspects(now)
    if not suspects:
        return []
    out = []
    with connect_db() as conn:
        _ensure_table(conn)
        for s in suspects:
            count = len(s["strangers"])
            row = conn.execute(
                "SELECT strangers, alerted_at FROM code_sharing_alerts WHERE revealer_id = ?", (s["revealer_id"],),
            ).fetchone()
            if row:
                prev, alerted_at = int(row[0] or 0), int(row[1] or 0)
                fresh_week = now - alerted_at >= WINDOW_DAYS * 86400
                if count < prev + REALERT_GROWTH and not fresh_week:
                    continue
                conn.execute("UPDATE code_sharing_alerts SET strangers = ?, alerted_at = ? WHERE revealer_id = ?",
                             (count, now, s["revealer_id"]))
            else:
                conn.execute("INSERT INTO code_sharing_alerts (revealer_id, strangers, alerted_at) VALUES (?, ?, ?)",
                             (s["revealer_id"], count, now))
            out.append(s)
        conn.commit()
    return out
