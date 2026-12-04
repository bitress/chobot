"""The signed-in member's own island visit log (/me "Island visits").

Flights come from island_visits, written by the flight logger whenever a traveler lands on an
island. They are matched like the Mod Console's flight history (api/admin_users._flight_match):
island_visits.user_id is the Discord ID, and a website-only traveler (Patreon / Twitch / YouTube,
not in the server) is only named in the logger's verdict, logger_detail. IGN alone isn't used:
other players can share it. Moderation fields (review status, verdicts, who handled it) stay
staff-only.
"""

from __future__ import annotations

import logging
import time

from flask import Blueprint, jsonify, request

from utils.database import connect_db

logger = logging.getLogger(__name__)

island_visits_bp = Blueprint("island_visits", __name__, url_prefix="/api/user/island-visits")

PAGE_SIZE = 10
MAX_PAGE_SIZE = 50
TOP_ISLANDS = 5
RECENT_WINDOW_DAYS = 30


def _ids_for(user: dict) -> tuple[list[int], list[str]]:
    """(Discord IDs, website account IDs) of this member and every account linked to it."""
    from utils.unified_auth import resolve_all_user_ids

    ids = resolve_all_user_ids(user)
    discord: list[str] = []
    for key in ("discord_id", "user_id"):
        val = str(user.get(key) or "").strip()
        if val.isdigit():  # a Discord login's user_id is the snowflake
            discord.append(val)
    discord += [i[len("discord_"):] for i in ids if i.startswith("discord_") and i[len("discord_"):].isdigit()]
    website = [i for i in ids if i.startswith(("u_", "cp_usr_"))]
    return [int(d) for d in dict.fromkeys(discord)], list(dict.fromkeys(website))


def _matches(discord: list[int], website: list[str]) -> list[tuple[str, list]]:
    """WHERE clauses that pick this member's flights. They never overlap (user_id set vs NULL),
    so each one is queried on its own and the results added up; that keeps the user_id index usable."""
    parts: list[tuple[str, list]] = []
    if discord:
        parts.append((f"user_id IN ({','.join('?' for _ in discord)})", list(discord)))
    if website:
        likes = " OR ".join("logger_detail LIKE ?" for _ in website)
        parts.append((f"user_id IS NULL AND ({likes})", [f'%"id": "{w}"%' for w in website]))
    return parts


def _summary(conn, parts: list[tuple[str, list]], now: int) -> dict:
    since = now - RECENT_WINDOW_DAYS * 86400
    islands: dict[str, dict] = {}
    for where, params in parts:
        rows = conn.execute(
            "SELECT destination, COUNT(*), MIN(timestamp), MAX(timestamp), "
            "SUM(CASE WHEN timestamp >= ? THEN 1 ELSE 0 END) "
            f"FROM island_visits WHERE {where} GROUP BY destination",
            (since, *params),
        ).fetchall()
        for dest, n, first, last, recent in rows:
            name = str(dest or "").strip()
            if not name:
                continue
            cur = islands.setdefault(name, {"name": name, "visits": 0, "firstAt": None, "lastAt": None, "recent": 0})
            cur["visits"] += int(n or 0)
            cur["recent"] += int(recent or 0)
            if first:
                cur["firstAt"] = min(int(first), cur["firstAt"] or int(first))
            if last:
                cur["lastAt"] = max(int(last), cur["lastAt"] or 0)

    firsts = [i["firstAt"] for i in islands.values() if i["firstAt"]]
    lasts = [i["lastAt"] for i in islands.values() if i["lastAt"]]
    top = sorted(islands.values(), key=lambda i: (-i["visits"], -(i["lastAt"] or 0)))[:TOP_ISLANDS]
    return {
        "total": sum(i["visits"] for i in islands.values()),
        "islands": len(islands),
        "recent": sum(i["recent"] for i in islands.values()),
        "recentDays": RECENT_WINDOW_DAYS,
        "firstAt": min(firsts) if firsts else None,
        "lastAt": max(lasts) if lasts else None,
        "topIslands": [{"name": i["name"], "visits": i["visits"], "lastAt": i["lastAt"]} for i in top],
    }


def _page(conn, parts: list[tuple[str, list]], before: int | None, limit: int) -> tuple[list[dict], int | None]:
    rows: list[tuple] = []
    for where, params in parts:
        page_where, page_params = where, list(params)
        if before:
            page_where += " AND id < ?"
            page_params.append(before)
        rows += conn.execute(
            "SELECT id, destination, island_type, ign, origin_island, timestamp "
            f"FROM island_visits WHERE {page_where} ORDER BY id DESC LIMIT ?",
            (*page_params, limit + 1),
        ).fetchall()
    rows.sort(key=lambda r: int(r[0]), reverse=True)
    visits = [{
        "id": int(r[0]),
        "island": r[1] or "",
        "islandType": r[2] or "sub",
        "ign": r[3] or "",
        "origin": r[4] or "",
        "at": int(r[5] or 0),
    } for r in rows[:limit]]
    next_before = visits[-1]["id"] if len(rows) > limit and visits else None
    return visits, next_before


@island_visits_bp.route("", methods=["GET"])
def my_island_visits():
    """This member's flights, newest first. `before` (a visit id) pages back; the first page
    also carries an all-time summary."""
    from api import flask_api  # lazy: flask_api imports this module, and tests patch the auth helper

    user = flask_api._current_auth_user()
    if not user or user.get("_internal_secret_auth"):
        return jsonify({"error": "Authentication required"}), 401

    limit = min(max(request.args.get("limit", PAGE_SIZE, type=int), 1), MAX_PAGE_SIZE)
    before = request.args.get("before", type=int)

    discord, website = _ids_for(user)
    parts = _matches(discord, website)
    if not parts:
        return jsonify({"visits": [], "nextBefore": None, "summary": None if before else _summary(None, [], int(time.time()))})

    conn = connect_db()
    try:
        visits, next_before = _page(conn, parts, before, limit)
        summary = None if before else _summary(conn, parts, int(time.time()))
    except Exception as exc:
        logger.warning("[IslandVisits] Visit log for %s failed: %s", user.get("user_id"), exc)
        return jsonify({"error": "Couldn't load your island visits"}), 500
    finally:
        conn.close()

    resp = jsonify({"visits": visits, "nextBefore": next_before, "summary": summary})
    resp.headers["Cache-Control"] = "private, no-store"
    return resp
