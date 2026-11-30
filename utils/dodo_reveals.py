"""Did the traveler reveal the Dodo code themselves?

Every Dodo-code reveal (Discord button or website) is a row in dodo_reveal_messages.
For a flight we look at the destination's reveals shortly before it: one by the
traveler means they got the code from us; none means the code came from somewhere
else, and a reveal by another member whose name matches the IGN points at who shared it.
Shared by the Discord flight logger and the web dashboard's flight check.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from utils.helpers import clean_text

logger = logging.getLogger("DodoReveals")

# A code is usually revealed minutes before the flight; give slow travelers two hours.
REVEAL_WINDOW_SECONDS = 2 * 3600
# Flight logs can land a little before the reveal row is written.
REVEAL_GRACE_SECONDS = 120


def _member_ids(member_id: Any) -> set[str]:
    """The traveler's IDs: Discord ID plus linked website / Patreon / Twitch IDs."""
    if not member_id:
        return set()
    ids = {str(member_id)}
    try:
        from utils.ban_identifiers import account_ids
        ids.update(account_ids(member_id))
    except Exception as exc:
        logger.debug("Linked IDs lookup failed for %s: %s", member_id, exc)
    return {i for i in ids if i}


def reveal_status(
    destination: str,
    flight_ts: int | None = None,
    *,
    member_id: Any = None,
    ign: str | None = None,
    window: int = REVEAL_WINDOW_SECONDS,
) -> dict:
    """{"checked", "by_traveler", "by_others", "island_reveals"} for one flight.

    by_traveler: the traveler's latest reveal of this island (created_at, message_url, source) or None.
    by_others: reveals by other people whose name matches the IGN (likely the one who shared it).
    checked is False when the reveal table couldn't be read: say nothing rather than accuse.
    """
    from utils.database import connect_db
    from utils.flight_matching import ign_matches_dodo_reveal

    island_key = clean_text(destination or "")
    ts = int(flight_ts or time.time())
    out = {"checked": False, "by_traveler": None, "by_others": [], "island_reveals": 0}
    if not island_key:
        return out
    try:
        with connect_db() as conn:
            rows = conn.execute(
                "SELECT user_id, message_url, username, nickname, created_at, source FROM dodo_reveal_messages "
                "WHERE island_clean = ? AND created_at BETWEEN ? AND ? ORDER BY created_at DESC LIMIT 200",
                (island_key, ts - window, ts + REVEAL_GRACE_SECONDS),
            ).fetchall()
    except Exception:
        try:
            with connect_db() as conn:
                rows = [
                    (*r, None) for r in conn.execute(
                        "SELECT user_id, message_url, username, nickname, created_at FROM dodo_reveal_messages "
                        "WHERE island_clean = ? AND created_at BETWEEN ? AND ? ORDER BY created_at DESC LIMIT 200",
                        (island_key, ts - window, ts + REVEAL_GRACE_SECONDS),
                    ).fetchall()
                ]
        except Exception as exc:
            logger.debug("Reveal lookup failed for %s: %s", destination, exc)
            return out

    out["checked"] = True
    out["island_reveals"] = len(rows)
    mine = _member_ids(member_id)
    seen_others: set[str] = set()
    for user_id, message_url, username, nickname, created_at, source in rows:
        uid = str(user_id or "")
        entry = {
            "user_id": uid,
            "name": nickname or username or uid,
            "created_at": int(created_at or 0),
            "message_url": message_url or None,
            "source": source,
        }
        if uid and uid in mine:
            if out["by_traveler"] is None:
                out["by_traveler"] = entry
            continue
        if ign and uid not in seen_others and ign_matches_dodo_reveal(ign, username, nickname):
            seen_others.add(uid)
            out["by_others"].append(entry)
    out["by_others"] = out["by_others"][:3]
    return out


def reveal_line(status: dict, *, traveler_known: bool = True) -> str | None:
    """One line for a flight log / alert: who revealed the Dodo code. None if it couldn't be checked."""
    if not status or not status.get("checked"):
        return None
    mine = status.get("by_traveler")
    if mine:
        where = " on the website" if mine.get("source") == "website" else ""
        link = f" · [view]({mine['message_url']})" if mine.get("message_url") else ""
        return f"✅ Revealed by them{where} <t:{mine['created_at']}:R>{link}"
    others = status.get("by_others") or []
    if others:
        names = ", ".join(
            (f"<@{o['user_id']}>" if o["user_id"].isdigit() else f"`{o['name']}`")
            + (f" ([view]({o['message_url']}))" if o.get("message_url") else "")
            for o in others
        )
        lead = "⚠️ Not revealed by them. " if traveler_known else ""
        return f"{lead}Revealed by {names} (shared?)"
    if traveler_known:
        return "⚠️ Not revealed by them: the code came from somewhere else"
    return "No reveal matches this IGN"
