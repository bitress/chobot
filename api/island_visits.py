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

from sqlalchemy import and_, case, func, or_, select

from utils.database import connect_db
from utils.db_models import IslandVisit

V = IslandVisit

logger = logging.getLogger(__name__)

island_visits_bp = Blueprint("island_visits", __name__, url_prefix="/api/user/island-visits")

PAGE_SIZE = 10
MAX_PAGE_SIZE = 50
TOP_ISLANDS = 5
RECENT_WINDOW_DAYS = 30
MAX_PAGE = 500  # ?page= reads offset + limit rows per match; past this, page back with before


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


def _matches(discord: list[int], website: list[str]) -> list:
    """WHERE clauses that pick this member's flights. They never overlap (user_id set vs NULL),
    so each one is queried on its own and the results added up; that keeps the user_id index usable."""
    parts: list = []
    if discord:
        parts.append(V.user_id.in_(discord))
    if website:
        parts.append(and_(V.user_id.is_(None),
                          or_(*(V.logger_detail.contains(f'"id": "{w}"', autoescape=True) for w in website))))
    return parts


def _summary(conn, parts: list, now: int) -> dict:
    since = now - RECENT_WINDOW_DAYS * 86400
    islands: dict[str, dict] = {}
    for where in parts:
        rows = conn.run(
            select(V.destination, func.count(), func.min(V.timestamp), func.max(V.timestamp),
                   func.sum(case((V.timestamp >= since, 1), else_=0)))
            .where(where).group_by(V.destination)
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


def _count(conn, parts: list) -> int:
    """Every flight the log list can show (the summary's total skips flights with no destination)."""
    return sum(int(conn.run(select(func.count()).select_from(V).where(where)).scalar() or 0) for where in parts)


def _page(conn, parts: list, before: int | None, limit: int, offset: int = 0) -> tuple[list[dict], int | None]:
    rows: list[tuple] = []
    for where in parts:
        stmt = select(V.id, V.destination, V.island_type, V.ign, V.origin_island, V.timestamp).where(where)
        if before:
            stmt = stmt.where(V.id < before)
        # The matches never overlap, so the page's rows are within each one's first offset + limit + 1
        rows += conn.run(stmt.order_by(V.id.desc()).limit(offset + limit + 1)).fetchall()
    rows.sort(key=lambda r: int(r[0]), reverse=True)
    rows = rows[offset:]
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
    """This member's flights, newest first. `page` (from 1) picks a numbered page and adds
    `total` / `pages`; `before` (a visit id) pages back from a visit instead. The first page
    also carries an all-time summary."""
    from api import flask_api  # lazy: flask_api imports this module, and tests patch the auth helper

    user = flask_api._current_auth_user()
    if not user or user.get("_internal_secret_auth"):
        return jsonify({"error": "Authentication required"}), 401

    limit = min(max(request.args.get("limit", PAGE_SIZE, type=int), 1), MAX_PAGE_SIZE)
    before = request.args.get("before", type=int)
    page = request.args.get("page", type=int)
    if page is not None:
        page = min(max(page, 1), MAX_PAGE)
        before = None
    first = not before and (page or 1) == 1

    discord, website = _ids_for(user)
    parts = _matches(discord, website)
    if not parts:
        empty = {"visits": [], "nextBefore": None, "summary": _summary(None, [], int(time.time())) if first else None}
        if page is not None:
            empty.update(page=page, total=0, pages=0)
        return jsonify(empty)

    conn = connect_db()
    try:
        visits, next_before = _page(conn, parts, before, limit, ((page or 1) - 1) * limit)
        summary = _summary(conn, parts, int(time.time())) if first else None
        total = _count(conn, parts) if page is not None else None
    except Exception as exc:
        logger.warning("[IslandVisits] Visit log for %s failed: %s", user.get("user_id"), exc)
        return jsonify({"error": "Couldn't load your island visits"}), 500
    finally:
        conn.close()

    body = {"visits": visits, "nextBefore": next_before, "summary": summary}
    if page is not None:
        body.update(page=page, total=total, pages=-(-total // limit))
    resp = jsonify(body)
    resp.headers["Cache-Control"] = "private, no-store"
    return resp
