"""Manage Users: the admin-only Users section of the Mod Console.

Every website account (unified_accounts + user_provider_links), with admin actions: sign out
everywhere, unlink a provider, delete the account, grant console access, and edit saved
characters. Every write leaves a dashboard_audit_events row (action ADMIN_USER_*).

Portable SQL only: production is MySQL, local runs are SQLite.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

from flask import Blueprint, jsonify, request

from api.control_panel import _get_current_user, require_admin_auth
from utils.dashboard_access import (
    ACCESS_LEVELS,
    STAFF_GRANTS_DDL,
    clear_grants_cache,
    higher_access,
    role_access,
)
from utils.database import connect_db

logger = logging.getLogger("AdminUsers")

admin_users_bp = Blueprint("admin_users", __name__, url_prefix="/api/control-panel/users")

SIGN_IN_PROVIDERS = ("discord", "patreon", "twitch")
MAX_CHARACTERS = 3
SORTS = {"created", "last_seen", "name"}


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

def _actor() -> tuple[str, str]:
    user = _get_current_user() or {}
    return str(user.get("user_id") or "system"), str(user.get("username") or user.get("user_id") or "Admin")


def _reason() -> str:
    data = request.get_json(silent=True) or {}
    return " ".join(str(data.get("reason") or "").split())[:300]


def _audit(conn, action: str, uid: str, details: dict) -> None:
    actor_id, actor_name = _actor()
    try:
        conn.execute(
            "INSERT INTO dashboard_audit_events (actor_user_id, actor_name, action, target, details, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (actor_id, actor_name, action, f"user:{uid}", json.dumps(details, default=str), int(time.time())),
        )
    except Exception as exc:
        logger.warning("[AdminUsers] Audit row for %s on %s not written: %s", action, uid, exc)


def _roles(roles_json: Any) -> list[str]:
    try:
        return [str(r) for r in (json.loads(roles_json or "[]") or [])]
    except Exception:
        return []


def _account(conn, uid: str) -> tuple[dict | None, list[dict]]:
    row = conn.execute("SELECT * FROM unified_accounts WHERE unified_user_id = ?", (uid,)).fetchone()
    links = [dict(r) for r in conn.execute(
        "SELECT * FROM user_provider_links WHERE unified_user_id = ?", (uid,),
    ).fetchall()]
    return (dict(row) if row else None), links


def _discord_id(links: list[dict]) -> str | None:
    for link in links:
        if str(link.get("provider") or "").lower() == "discord" and str(link.get("provider_user_id") or "").isdigit():
            return str(link["provider_user_id"])
    return None


def _all_ids(uid: str, links: list[dict]) -> list[str]:
    ids = [uid]
    for link in links:
        pid = str(link.get("provider_user_id") or "").strip()
        if pid:
            ids += [pid, f"{link.get('provider')}_{pid}"]
    return list(dict.fromkeys(i for i in ids if i))


def _grant_for(conn, discord_id: str | None) -> dict | None:
    if not discord_id:
        return None
    conn.execute(STAFF_GRANTS_DDL)
    row = conn.execute(
        "SELECT access, note, granted_by, granted_by_name, created_at FROM dashboard_staff_grants WHERE discord_id = ?",
        (discord_id,),
    ).fetchone()
    if not row:
        return None
    access, note, by, by_name, created = row
    return {"access": access, "note": note, "granted_by": by, "granted_by_name": by_name, "created_at": created}


def _access(links: list[dict], grant: str | None) -> dict:
    roles = [r for l in links if str(l.get("provider") or "").lower() == "discord" for r in _roles(l.get("roles_json"))]
    by_role = role_access({"roles": roles})
    return {"level": higher_access(by_role, grant), "role": by_role, "grant": grant}


# Where each tier is sold: Patreon tiers and the Twitch / YouTube channel memberships all arrive
# as Discord roles; a website-only account gets them from its Patreon / Twitch login instead.
TIER_PLATFORM = {
    "ChoSoup": "patreon", "ChoColate": "patreon", "ChoFries": "patreon",
    "ChoTato Club": "twitch",
    "y ChoSoup": "youtube", "y ChoColate": "youtube", "y ChoTato": "youtube",
}


def _subscription(links: list[dict], live_roles: list[str] | None = None, checked_at: int | None = None) -> dict:
    """What this account pays for, the way the site decides it (utils/unified_auth): Discord tier
    roles, plus a Patreon / Twitch login's tier while it was confirmed recently. Staff aren't
    counted as subscribers here, though they open every island.

    live_roles replaces the stored Discord roles with ones just read from the server."""
    from utils.unified_auth import PAID_PROVIDERS, TIER_PRIORITY, expand_roles, provider_tier_is_current

    sources = []
    for link in links:
        provider = str(link.get("provider") or "").lower()
        if provider == "discord":
            live = live_roles is not None
            roles = expand_roles(live_roles if live else _roles(link.get("roles_json")))
            sources.append({
                "provider": "discord",
                "tiers": [r for r in roles if r in TIER_PRIORITY],
                "booster": "Server Booster" in roles,
                "current": True,
                # Stored roles are re-saved whenever they change while the member uses the site,
                # so without a live check they are "as of their last visit"
                "checked_at": checked_at if live else None,
                "live": live,
            })
        elif provider in PAID_PROVIDERS:
            confirmed = link.get("tier_checked_at")
            sources.append({
                "provider": provider,
                "tiers": [r for r in _roles(link.get("roles_json")) if r in TIER_PRIORITY],
                "booster": False,
                # The site stops counting a Patreon / Twitch tier a day after it was last confirmed
                "current": provider_tier_is_current(confirmed),
                "checked_at": int(confirmed) if confirmed else None,
            })

    active = [t for s in sources if s["current"] for t in s["tiers"]]
    tier = max(active, key=TIER_PRIORITY.get) if active else None
    return {
        "tier": tier,
        "level": TIER_PRIORITY.get(tier, 0) if tier else 0,
        "platform": TIER_PLATFORM.get(tier) if tier else None,
        "booster": any(s["booster"] for s in sources),
        "sources": sources,
    }


def _subscription_brief(links: list[dict]) -> dict:
    sub = _subscription(links)
    return {k: sub[k] for k in ("tier", "level", "platform", "booster")}


def _characters(conn, ids: list[str]) -> list[dict]:
    ph = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT user_id, id, ign, island_name, title, icon, is_default, created_at, updated_at "
        f"FROM user_saved_characters WHERE user_id IN ({ph}) ORDER BY is_default DESC, updated_at DESC",
        ids,
    ).fetchall()
    out, seen = [], set()
    for owner, cid, ign, island, title, icon, is_def, created, updated in rows:
        if cid in seen:
            continue
        seen.add(cid)
        out.append({"id": cid, "owner_id": owner, "ign": ign, "island_name": island, "title": title,
                    "icon": icon, "is_default": bool(is_def), "created_at": created, "updated_at": updated})
    return out


def _load(uid: str):
    """(conn, account, links), or None when there is no such account. The caller closes conn."""
    conn = connect_db()
    account, links = _account(conn, uid)
    if not account and not links:
        conn.close()
        return None
    return conn, account, links


def _not_found():
    return jsonify({"error": "Account not found", "code": "not_found"}), 404


def _is_self(uid: str, links: list[dict]) -> bool:
    me = _get_current_user() or {}
    mine = {str(me.get(k) or "") for k in ("user_id", "discord_id")} - {""}
    return bool(mine & set(_all_ids(uid, links)))


# -----------------------------------------------------------------------------
# List and detail
# -----------------------------------------------------------------------------

@admin_users_bp.route("", methods=["GET"])
@require_admin_auth
def list_users():
    """Every website account. q matches name, account ID, provider ID or email;
    provider=discord|patreon|twitch; staff=1 keeps only accounts with console access."""
    q = (request.args.get("q") or "").strip().lower()
    provider = (request.args.get("provider") or "").strip().lower()
    staff_only = request.args.get("staff") in ("1", "true")
    subs_only = request.args.get("sub") in ("1", "true")
    sort = request.args.get("sort") if request.args.get("sort") in SORTS else "last_seen"
    try:
        limit = max(1, min(int(request.args.get("limit", 50) or 50), 200))
        offset = max(0, int(request.args.get("offset", 0) or 0))
    except ValueError:
        return jsonify({"error": "limit and offset must be numbers", "code": "bad_paging"}), 400

    conn = connect_db()
    try:
        conn.execute(STAFF_GRANTS_DDL)
        accounts = {
            str(r[0]): {"name": r[1], "avatar": r[2], "email": r[3], "created_at": r[4], "updated_at": r[5]}
            for r in conn.execute(
                "SELECT unified_user_id, primary_username, primary_avatar, primary_email, created_at, updated_at "
                "FROM unified_accounts"
            ).fetchall()
        }
        links: dict[str, list[dict]] = {}
        for p, pid, uid, username, avatar, email, roles_json, created, tier_checked in conn.execute(
            "SELECT provider, provider_user_id, unified_user_id, username, avatar, email, roles_json, created_at, "
            "tier_checked_at FROM user_provider_links"
        ).fetchall():
            links.setdefault(str(uid), []).append({
                "provider": str(p or "").lower(), "provider_user_id": str(pid or ""), "username": username,
                "avatar": avatar, "email": email, "roles_json": roles_json, "created_at": created,
                "tier_checked_at": tier_checked,
            })
        char_counts = {str(u): int(n) for u, n in conn.execute(
            "SELECT user_id, COUNT(*) FROM user_saved_characters GROUP BY user_id"
        ).fetchall()}
        grants = {str(d): str(a) for d, a in conn.execute(
            "SELECT discord_id, access FROM dashboard_staff_grants"
        ).fetchall()}
    finally:
        conn.close()

    rows = []
    for uid in set(accounts) | set(links):
        acc = accounts.get(uid, {})
        acc_links = links.get(uid, [])
        providers = [p for p in SIGN_IN_PROVIDERS if any(l["provider"] == p for l in acc_links)]
        if provider and provider not in providers:
            continue
        did = _discord_id(acc_links)
        access = _access(acc_links, grants.get(did) if did else None)
        if staff_only and not access["level"]:
            continue
        subscription = _subscription_brief(acc_links)
        if subs_only and not subscription["tier"]:
            continue
        discord = next((l for l in acc_links if l["provider"] == "discord"), None)
        name = (discord or {}).get("username") or acc.get("name") or next((l["username"] for l in acc_links if l["username"]), None)
        if q:
            hay = " ".join([uid, name or "", acc.get("email") or "",
                            *[f"{l['provider_user_id']} {l['username'] or ''} {l['email'] or ''}" for l in acc_links]]).lower()
            if q not in hay:
                continue
        created = acc.get("created_at") or min((int(l["created_at"] or 0) for l in acc_links), default=0) or None
        rows.append({
            "id": uid,
            "name": name,
            "avatar": (discord or {}).get("avatar") or acc.get("avatar"),
            "discord_id": did,
            "providers": providers,
            "created_at": created,
            "last_seen_at": acc.get("updated_at") or created,
            "character_count": sum(char_counts.get(i, 0) for i in _all_ids(uid, acc_links)),
            "access": access,
            "subscription": subscription,
        })

    if sort == "name":
        rows.sort(key=lambda r: (r["name"] or r["id"]).lower())
    elif sort == "created":
        rows.sort(key=lambda r: -int(r["created_at"] or 0))
    else:
        rows.sort(key=lambda r: -int(r["last_seen_at"] or 0))

    return jsonify({"users": rows[offset:offset + limit], "total": len(rows), "limit": limit, "offset": offset})


@admin_users_bp.route("/<uid>", methods=["GET"])
@require_admin_auth
def get_user(uid: str):
    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, account, links = loaded
    try:
        did = _discord_id(links)
        grant = _grant_for(conn, did)
        audit = [
            {"id": r[0], "actor_name": r[1], "action": r[2], "details": r[3], "created_at": r[4]}
            for r in conn.execute(
                "SELECT id, actor_name, action, details, created_at FROM dashboard_audit_events "
                "WHERE target = ? ORDER BY created_at DESC LIMIT 20",
                (f"user:{uid}",),
            ).fetchall()
        ]
        characters = _characters(conn, _all_ids(uid, links))
    finally:
        conn.close()

    discord = next((l for l in links if str(l.get("provider")).lower() == "discord"), None)
    return jsonify({
        "id": uid,
        "name": (discord or {}).get("username") or (account or {}).get("primary_username"),
        "avatar": (discord or {}).get("avatar") or (account or {}).get("primary_avatar"),
        "email": (account or {}).get("primary_email"),
        "discord_id": did,
        "created_at": (account or {}).get("created_at"),
        "last_seen_at": (account or {}).get("updated_at"),
        "links": [{
            "provider": l.get("provider"), "provider_user_id": l.get("provider_user_id"),
            "username": l.get("username"), "email": l.get("email"),
            "created_at": l.get("created_at"),
        } for l in links],
        "characters": characters,
        "access": _access(links, (grant or {}).get("access")),
        "subscription": _subscription(links),
        "grant": grant,
        "is_self": _is_self(uid, links),
        "audit": audit,
    })


@admin_users_bp.route("/<uid>/subscription", methods=["POST"])
@require_admin_auth
def check_subscription(uid: str):
    """Ask Discord, Patreon and Twitch for this account's subscription now, save what they say
    (as a sign-in would), and return it. Any source that can't be reached keeps its stored value
    and is named in `unavailable`."""
    from utils.discord_membership import DiscordNotGuildMember, fetch_guild_member_snapshot
    from utils.provider_auth import refresh_linked_tiers
    from utils.unified_auth import persist_discord_roles

    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, _account_row, links = loaded
    conn.close()

    now = int(time.time())
    unavailable: list[str] = []
    in_server: bool | None = None
    live_roles: list[str] | None = None
    did = _discord_id(links)
    if did:
        try:
            live_roles = fetch_guild_member_snapshot(did)["roles"]
            in_server = True
            persist_discord_roles(did, live_roles)
        except DiscordNotGuildMember:
            # Left the server: no roles now, so no Discord tier. The stored roles are left alone;
            # their next sign-in handles that, as it always has.
            live_roles, in_server = [], False
        except Exception as exc:
            logger.warning("[AdminUsers] Live Discord roles for %s failed: %s", uid, exc)
            unavailable.append("discord")

    if any(str(l.get("provider") or "").lower() in ("patreon", "twitch") for l in links):
        try:
            unavailable += sorted(refresh_linked_tiers(uid, force=True).failed)
        except Exception as exc:
            logger.warning("[AdminUsers] Patreon/Twitch re-check for %s failed: %s", uid, exc)
            unavailable.append("patreon/twitch")

    loaded = _load(uid)  # re-read: the checks above rewrote the links
    if loaded is None:
        return _not_found()
    conn, _account_row, links = loaded
    conn.close()
    sub = _subscription(links, live_roles=live_roles, checked_at=now)
    return jsonify({**sub, "checked_at": now, "in_server": in_server, "unavailable": unavailable})


FLIGHT_STATUSES = ("pending", "unchecked", "authorised", "actioned", "dismissed")


def _flight_match(uid: str, links: list[dict]) -> tuple[str, list] | None:
    """WHERE clause for this account's island visits: island_visits.user_id is the Discord ID;
    a website traveler without Discord is only named in the logger's verdict (logger_detail).
    IGN alone isn't used: other players can share it."""
    conds, params = [], []
    did = _discord_id(links) or (uid if uid.isdigit() else None)
    if did:
        conds.append("user_id = ?")
        params.append(int(did))
    for wid in _all_ids(uid, links):
        if wid.startswith(("u_", "cp_usr_")):
            conds.append("(user_id IS NULL AND logger_detail LIKE ?)")
            params.append(f'%"id": "{wid}"%')
    if not conds:
        return None
    return f"({' OR '.join(conds)})", params


@admin_users_bp.route("/<uid>/flights", methods=["GET"])
@require_admin_auth
def user_flights(uid: str):
    """This account's island flights, newest first. `before` (a visit id) pages back;
    `status` keeps one review status. The first page also carries an all-time summary."""
    limit = min(max(request.args.get("limit", 25, type=int), 1), 100)
    before = request.args.get("before", type=int)
    status = (request.args.get("status") or "").strip().lower()
    if status and status not in FLIGHT_STATUSES:
        return jsonify({"error": f"status must be one of {', '.join(FLIGHT_STATUSES)}", "code": "bad_status"}), 400

    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, _account_row, links = loaded
    try:
        match = _flight_match(uid, links)
        if match is None:
            return jsonify({"flights": [], "next_before": None, "summary": _empty_flight_summary()})
        where, params = match

        page_where, page_params = where, list(params)
        if status:
            page_where += " AND review_status = ?"
            page_params.append(status)
        if before:
            page_where += " AND id < ?"
            page_params.append(before)
        rows = conn.execute(
            "SELECT id, ign, origin_island, destination, island_type, timestamp, review_status, "
            "handled_by, handled_at, logger_verdict "
            f"FROM island_visits WHERE {page_where} ORDER BY id DESC LIMIT ?",
            (*page_params, limit + 1),
        ).fetchall()
        flights = [{
            "id": r[0], "ign": r[1], "origin_island": r[2], "destination": r[3], "island_type": r[4],
            "timestamp": int(r[5] or 0), "review_status": r[6] or "pending", "handled_by": r[7],
            "handled_at": r[8], "logger_verdict": r[9],
        } for r in rows[:limit]]

        # Sanctions issued on these flights
        if flights:
            ph = ",".join("?" for _ in flights)
            actions: dict[int, list[str]] = {}
            for visit_id, action in conn.execute(
                f"SELECT visit_id, action_type FROM warnings WHERE visit_id IN ({ph})",
                [f["id"] for f in flights],
            ).fetchall():
                actions.setdefault(int(visit_id), []).append(str(action or "WARN").upper())
            for f in flights:
                f["actions"] = actions.get(f["id"], [])

        summary = None
        if not before:
            summary = _flight_summary(conn, where, params)
    except Exception as exc:
        logger.warning("[AdminUsers] Flight history for %s failed: %s", uid, exc)
        return jsonify({"error": "Couldn't load flight history"}), 500
    finally:
        conn.close()

    return jsonify({
        "flights": flights,
        "next_before": flights[-1]["id"] if len(rows) > limit and flights else None,
        "summary": summary,
    })


def _empty_flight_summary() -> dict:
    return {"total": 0, "by_status": {}, "first_at": None, "last_at": None, "destinations": [], "igns": []}


def _flight_summary(conn, where: str, params: list) -> dict:
    total, first_at, last_at = conn.execute(
        f"SELECT COUNT(*), MIN(timestamp), MAX(timestamp) FROM island_visits WHERE {where}", params,
    ).fetchone()
    by_status = {
        str(s or "pending"): int(n)
        for s, n in conn.execute(
            f"SELECT review_status, COUNT(*) FROM island_visits WHERE {where} GROUP BY review_status", params,
        ).fetchall()
    }
    destinations = [
        {"destination": d, "count": int(n)}
        for d, n in conn.execute(
            f"SELECT destination, COUNT(*) AS n FROM island_visits WHERE {where} "
            "GROUP BY destination ORDER BY n DESC LIMIT 5", params,
        ).fetchall()
    ]
    igns = [
        {"ign": i, "origin_island": o, "count": int(n), "last_at": int(last or 0)}
        for i, o, n, last in conn.execute(
            f"SELECT ign, origin_island, COUNT(*) AS n, MAX(timestamp) AS last_at FROM island_visits WHERE {where} "
            "GROUP BY ign, origin_island ORDER BY last_at DESC LIMIT 10", params,
        ).fetchall()
    ]
    return {
        "total": int(total or 0),
        "by_status": by_status,
        "first_at": int(first_at) if first_at else None,
        "last_at": int(last_at) if last_at else None,
        "destinations": destinations,
        "igns": igns,
    }


REVEAL_FLIGHT_WINDOW = 2400  # a reveal "leads to" a flight that lands within 40 minutes


def _in(ids: list[str]) -> str:
    return ",".join("?" for _ in ids)


@admin_users_bp.route("/<uid>/moderation", methods=["GET"])
@require_admin_auth
def user_moderation(uid: str):
    """Sanctions (bans / timeouts with their state, plus warnings) and Dodo reveals for one account,
    across every linked ID. Each reveal says whether they flew into that island afterwards."""
    from utils.helpers import clean_text

    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, _account_row, links = loaded
    ids = _all_ids(uid, links)
    did = _discord_id(links) or (uid if uid.isdigit() else None)
    web_ids = [i for i in ids if not i.isdigit()]
    now = int(time.time())
    try:
        # Bans and timeouts, newest first, active or not
        restrictions = []
        for r in conn.execute(
            f"SELECT * FROM user_moderation_status WHERE user_id IN ({_in(ids)}) "
            f"OR (discord_id IS NOT NULL AND discord_id IN ({_in(ids)})) ORDER BY created_at DESC LIMIT 50",
            (*ids, *ids),
        ).fetchall():
            row = dict(r)
            expires = row.get("expires_at")
            if row.get("reverted_at") or not row.get("is_active"):
                state = "pardoned" if row.get("reverted_at") else "lifted"
            elif expires and int(expires) <= now:
                state = "expired"
            else:
                state = "active"
            restrictions.append({
                "id": row["id"], "action_type": str(row.get("action_type") or "").upper(), "reason": row.get("reason") or "",
                "mod_name": row.get("mod_name") or None, "created_at": int(row.get("created_at") or 0),
                "expires_at": int(expires) if expires else None, "state": state,
                "reverted_at": row.get("reverted_at"), "reverted_by": row.get("reverted_by"),
            })

        # Warnings, notes and other logged actions: Discord rows by ID, website rows by web_user_id
        conds, params = [], []
        if did:
            conds.append("w.user_id = ?")
            params.append(int(did))
        if web_ids:
            conds.append(f"w.web_user_id IN ({_in(web_ids)})")
            params += web_ids
        warnings = []
        if conds:
            # w.* : mod_name is added by a runtime migration, so older tables may not have it
            for r in conn.execute(
                "SELECT w.*, iv.ign AS flight_ign, iv.destination AS flight_destination "
                f"FROM warnings w LEFT JOIN island_visits iv ON w.visit_id = iv.id WHERE {' OR '.join(conds)} "
                "ORDER BY w.id DESC LIMIT 50",
                params,
            ).fetchall():
                w = dict(r)
                warnings.append({
                    "id": w["id"], "reason": w.get("reason") or "", "timestamp": int(w.get("timestamp") or 0),
                    "action_type": str(w.get("action_type") or "WARN").upper(), "mod_name": w.get("mod_name"),
                    "visit_id": w.get("visit_id"),
                    "flight": {"ign": w["flight_ign"], "destination": w.get("flight_destination")} if w.get("flight_ign") else None,
                })

        # Dodo reveals and what happened next
        reveal_total = conn.execute(
            f"SELECT COUNT(*) FROM dodo_reveal_messages WHERE user_id IN ({_in(ids)})", ids,
        ).fetchone()[0]
        reveal_rows = conn.execute(
            f"SELECT id, island_clean, source, message_url, created_at FROM dodo_reveal_messages "
            f"WHERE user_id IN ({_in(ids)}) ORDER BY created_at DESC LIMIT 30",
            ids,
        ).fetchall()
        reveals = []
        match = _flight_match(uid, links)
        if reveal_rows:
            lo = min(int(r[4]) for r in reveal_rows) - 60
            hi = max(int(r[4]) for r in reveal_rows) + REVEAL_FLIGHT_WINDOW
            arrivals = conn.execute(
                "SELECT id, ign, destination, timestamp FROM island_visits WHERE timestamp BETWEEN ? AND ?", (lo, hi),
            ).fetchall()
            mine: set[int] = set()
            if match:
                where, mparams = match
                mine = {int(r[0]) for r in conn.execute(
                    f"SELECT id FROM island_visits WHERE {where} AND timestamp BETWEEN ? AND ?", (*mparams, lo, hi),
                ).fetchall()}
            for rid, island, source, url, created in reveal_rows:
                created = int(created)
                key = clean_text(island or "").lower()
                window = sorted(
                    (a for a in arrivals if clean_text(a[2] or "").lower() == key and created - 60 <= int(a[3]) <= created + REVEAL_FLIGHT_WINDOW),
                    key=lambda a: a[3],
                )
                own = next((a for a in window if int(a[0]) in mine), None)
                reveals.append({
                    "id": rid, "island": island, "source": source, "message_url": url, "created_at": created,
                    "flew": {"visit_id": own[0], "ign": own[1], "timestamp": int(own[3])} if own else None,
                    "others_after": sum(1 for a in window if int(a[0]) not in mine),
                })
    except Exception as exc:
        logger.warning("[AdminUsers] Moderation summary for %s failed: %s", uid, exc)
        return jsonify({"error": "Couldn't load moderation history"}), 500
    finally:
        conn.close()

    active = next((r for r in restrictions if r["state"] == "active"), None)
    return jsonify({
        "active_restriction": active,
        "restrictions": restrictions,
        "warnings": warnings,
        "reveals": reveals,
        "reveal_total": int(reveal_total or 0),
    })


def _login_ts(row: dict) -> int:
    """website_login_events time as epoch seconds: an ISO string (created_at) or an int (logged_in_at)."""
    for key in ("logged_in_at", "created_at"):
        value = row.get(key)
        if value in (None, ""):
            continue
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, datetime):
            dt = value
        else:
            try:
                dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            except ValueError:
                continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    return 0


def _device(ua: str) -> str:
    """'Chrome on Windows'-style label from a User-Agent."""
    ua = ua or ""
    browser = next((name for token, name in (
        ("Edg/", "Edge"), ("OPR/", "Opera"), ("SamsungBrowser", "Samsung Internet"), ("Firefox/", "Firefox"),
        ("CriOS", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari"),
    ) if token in ua), "")
    system = next((name for token, name in (
        ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
        ("Mac OS X", "Mac"), ("CrOS", "ChromeOS"), ("Linux", "Linux"),
    ) if token in ua), "")
    if browser and system:
        return f"{browser} on {system}"
    return browser or system or ("Unknown device" if ua else "")


@admin_users_bp.route("/<uid>/sign-ins", methods=["GET"])
@require_admin_auth
def user_sign_ins(uid: str):
    """Website sign-ins for this account, newest first, with which login was used.
    IP addresses only go to the console owner; everyone else gets how many distinct IPs there were."""
    from utils.dashboard_access import can_manage_settings

    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, _account_row, links = loaded
    ids = _all_ids(uid, links)
    try:
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM website_login_events WHERE user_id IN ({_in(ids)}) ORDER BY id DESC LIMIT 50", ids,
        ).fetchall()]
    except Exception as exc:
        logger.warning("[AdminUsers] Sign-in history for %s failed: %s", uid, exc)
        return jsonify({"error": "Couldn't load sign-in history"}), 500
    finally:
        conn.close()

    show_ip = can_manage_settings(_get_current_user())
    sign_ins = []
    for row in rows:
        provider = str(row.get("provider") or "")
        if not provider:
            # Rows from before the provider column: "patreon:<name>" / "twitch:<name>", else Discord
            account_name = str(row.get("account_name") or "")
            provider = account_name.split(":", 1)[0] if ":" in account_name else "discord"
        item = {
            "id": row["id"], "at": _login_ts(row), "provider": provider if provider in SIGN_IN_PROVIDERS else "discord",
            "device": _device(row.get("user_agent") or ""),
        }
        if show_ip:
            item["ip_address"] = row.get("ip_address") or None
        sign_ins.append(item)
    return jsonify({
        "sign_ins": sign_ins,
        "distinct_ips": len({r.get("ip_address") for r in rows if r.get("ip_address")}),
        "distinct_devices": len({s["device"] for s in sign_ins if s["device"]}),
        "shows_ip": show_ip,
    })


NOTE_MAX = 2000


def _note_out(row) -> dict:
    r = dict(row)
    return {"id": r["id"], "author_id": r["author_id"], "author_name": r.get("author_name"), "body": r["body"],
            "created_at": int(r["created_at"])}


@admin_users_bp.route("/<uid>/notes", methods=["GET", "POST"])
@require_admin_auth
def user_notes(uid: str):
    """Private moderator notes on this account. POST {body} adds one."""
    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, _account_row, _links = loaded
    try:
        if request.method == "POST":
            body = str((request.get_json(silent=True) or {}).get("body") or "").strip()
            if not body:
                return jsonify({"error": "Write something first", "code": "empty"}), 400
            if len(body) > NOTE_MAX:
                return jsonify({"error": f"Notes are up to {NOTE_MAX} characters", "code": "too_long"}), 400
            actor_id, actor_name = _actor()
            conn.execute(
                "INSERT INTO account_notes (account_id, author_id, author_name, body, created_at) VALUES (?, ?, ?, ?, ?)",
                (uid, actor_id, actor_name, body, int(time.time())),
            )
            _audit(conn, "ADMIN_USER_NOTE_ADD", uid, {"length": len(body)})
            conn.commit()
        rows = conn.execute(
            "SELECT * FROM account_notes WHERE account_id = ? AND deleted_at IS NULL ORDER BY created_at DESC, id DESC LIMIT 100",
            (uid,),
        ).fetchall()
    finally:
        conn.close()
    return jsonify({"notes": [_note_out(r) for r in rows]}), (201 if request.method == "POST" else 200)


@admin_users_bp.route("/<uid>/notes/<int:nid>", methods=["DELETE"])
@require_admin_auth
def delete_user_note(uid: str, nid: int):
    """Remove a note: its author, or the console owner."""
    from utils.dashboard_access import can_manage_settings

    conn = connect_db()
    try:
        row = conn.execute(
            "SELECT * FROM account_notes WHERE id = ? AND account_id = ? AND deleted_at IS NULL", (nid, uid),
        ).fetchone()
        if not row:
            return jsonify({"error": "Note not found", "code": "not_found"}), 404
        actor_id, actor_name = _actor()
        if dict(row)["author_id"] != actor_id and not can_manage_settings(_get_current_user()):
            return jsonify({"error": "Only the note's author can remove it", "code": "forbidden"}), 403
        conn.execute("UPDATE account_notes SET deleted_at = ?, deleted_by = ? WHERE id = ?", (int(time.time()), actor_name, nid))
        _audit(conn, "ADMIN_USER_NOTE_DELETE", uid, {"note_id": nid})
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True})


# -----------------------------------------------------------------------------
# Account actions
# -----------------------------------------------------------------------------

def _sign_out_everywhere(uid: str, links: list[dict]) -> int:
    from utils.auth_tokens import revoke_user_auth_tokens

    ids = {uid, *(str(l.get("provider_user_id") or "") for l in links)} - {""}
    return sum(revoke_user_auth_tokens(i) for i in ids)


@admin_users_bp.route("/<uid>/sign-out", methods=["POST"])
@require_admin_auth
def sign_out_user(uid: str):
    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, _account_row, links = loaded
    try:
        revoked = _sign_out_everywhere(uid, links)
        _audit(conn, "ADMIN_USER_SIGN_OUT", uid, {"sessions": revoked, "reason": _reason()})
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True, "sessions": revoked})


@admin_users_bp.route("/<uid>/unlink/<provider>", methods=["POST"])
@require_admin_auth
def unlink_user_provider(uid: str, provider: str):
    from utils.unified_auth import PAID_PROVIDERS, unlink_blocker, unlink_provider_from_unified_account

    provider = provider.lower()
    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, _account_row, links = loaded
    conn.close()
    link = next((l for l in links if str(l.get("provider") or "").lower() == provider), None)
    if not link:
        return jsonify({"error": f"No {provider} login is linked to this account", "code": "not_linked"}), 404
    blocker = unlink_blocker(links, provider)
    if blocker == "discord":
        return jsonify({"error": "Discord is the primary login and can't be unlinked.", "code": blocker}), 409
    if blocker:
        return jsonify({"error": "This is the account's only sign-in method.", "code": blocker}), 409
    if provider in PAID_PROVIDERS:
        from utils.provider_auth import delete_refresh_token
        delete_refresh_token(provider, str(link.get("provider_user_id") or ""))
    unlink_provider_from_unified_account(uid, provider)
    # Sessions carry the old connected accounts: sign them out so the next login re-merges
    revoked = _sign_out_everywhere(uid, links)

    conn = connect_db()
    try:
        _audit(conn, "ADMIN_USER_UNLINK", uid, {
            "provider": provider, "provider_user_id": link.get("provider_user_id"),
            "username": link.get("username"), "sessions": revoked, "reason": _reason(),
        })
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True, "unlinked": provider})


@admin_users_bp.route("/<uid>", methods=["DELETE"])
@require_admin_auth
def delete_user(uid: str):
    """Delete a website account: sessions, refresh tokens, characters, passport, links and the
    account row. Warnings and sanctions stay, so a ban still applies if they sign up again."""
    data = request.get_json(silent=True) or {}
    if str(data.get("confirm") or "").strip() != uid:
        return jsonify({"error": "Type the account ID to confirm", "code": "confirm_required"}), 400
    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, account, links = loaded
    try:
        if _is_self(uid, links):
            return jsonify({"error": "You can't delete your own account here.", "code": "self"}), 409
        ids = _all_ids(uid, links)
        characters = _characters(conn, ids)
        revoked = _sign_out_everywhere(uid, links)

        from utils.provider_auth import delete_refresh_token
        for link in links:
            delete_refresh_token(str(link.get("provider") or ""), str(link.get("provider_user_id") or ""))

        ph = ",".join("?" for _ in ids)
        conn.execute(f"DELETE FROM user_saved_characters WHERE user_id IN ({ph})", ids)
        try:
            conn.execute(f"DELETE FROM user_public_passports WHERE user_id IN ({ph})", ids)
        except Exception as exc:
            logger.debug("[AdminUsers] No passport table: %s", exc)
        did = _discord_id(links)
        if did:
            conn.execute(STAFF_GRANTS_DDL)
            conn.execute("DELETE FROM dashboard_staff_grants WHERE discord_id = ?", (did,))
        conn.execute("DELETE FROM user_provider_links WHERE unified_user_id = ?", (uid,))
        conn.execute("DELETE FROM unified_accounts WHERE unified_user_id = ?", (uid,))
        _audit(conn, "ADMIN_USER_DELETE", uid, {
            "reason": " ".join(str(data.get("reason") or "").split())[:300],
            "account": account,
            "links": [{k: l.get(k) for k in ("provider", "provider_user_id", "username", "email")} for l in links],
            "characters": characters,
            "sessions": revoked,
        })
        conn.commit()
    finally:
        conn.close()
    clear_grants_cache()
    return jsonify({"success": True, "deleted": uid})


@admin_users_bp.route("/<uid>/access", methods=["PUT"])
@require_admin_auth
def set_user_access(uid: str):
    data = request.get_json(silent=True) or {}
    access = data.get("access") or None
    if access is not None and access not in ACCESS_LEVELS:
        return jsonify({"error": "access must be full, limited or null", "code": "bad_access"}), 400
    note = " ".join(str(data.get("note") or "").split())[:300] or None
    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, _account_row, links = loaded
    try:
        if _is_self(uid, links):
            return jsonify({"error": "You can't change your own console access.", "code": "self"}), 409
        did = _discord_id(links)
        if not did:
            return jsonify({"error": "Console access needs a linked Discord account.", "code": "no_discord"}), 409
        previous = (_grant_for(conn, did) or {}).get("access")
        conn.execute("DELETE FROM dashboard_staff_grants WHERE discord_id = ?", (did,))
        if access:
            actor_id, actor_name = _actor()
            conn.execute(
                "INSERT INTO dashboard_staff_grants (discord_id, access, note, granted_by, granted_by_name, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (did, access, note, actor_id, actor_name, int(time.time())),
            )
        _audit(conn, "ADMIN_USER_ACCESS", uid, {"discord_id": did, "from": previous, "to": access, "note": note})
        conn.commit()
    finally:
        conn.close()
    # Access is checked on every request, so a change applies within GRANTS_TTL without signing them out
    clear_grants_cache()
    return jsonify({"success": True, "access": _access(links, access)})


# -----------------------------------------------------------------------------
# Saved characters
# -----------------------------------------------------------------------------

def _clean_char(data: dict, current: dict | None = None) -> tuple[dict | None, str | None]:
    current = current or {}
    ign = str(data.get("ign", current.get("ign")) or "").strip()[:10]
    if not ign:
        return None, "IGN is required"
    return {
        "ign": ign,
        "island_name": str(data.get("island_name", current.get("island_name")) or "").strip()[:10],
        "title": str(data.get("title", current.get("title")) or "Island Resident").strip()[:40],
        "icon": str(data.get("icon", current.get("icon")) or "fa-leaf").strip()[:32],
    }, None


@admin_users_bp.route("/<uid>/characters", methods=["POST"])
@require_admin_auth
def add_user_character(uid: str):
    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, _account_row, links = loaded
    try:
        ids = _all_ids(uid, links)
        existing = _characters(conn, ids)
        if len(existing) >= MAX_CHARACTERS:
            return jsonify({"error": f"An account can save up to {MAX_CHARACTERS} characters.", "code": "limit"}), 409
        char, err = _clean_char(request.get_json(silent=True) or {})
        if err:
            return jsonify({"error": err, "code": "invalid"}), 400
        # Store under the ID their other characters use, so their own reads and writes find it
        owner = existing[0]["owner_id"] if existing else (_discord_id(links) or uid)
        now = datetime.utcnow().isoformat()
        cid = f"char_{int(time.time() * 1000)}_admin"
        conn.execute(
            "INSERT INTO user_saved_characters (user_id, id, ign, island_name, title, icon, is_default, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (owner, cid, char["ign"], char["island_name"], char["title"], char["icon"], 0 if existing else 1, now, now),
        )
        _audit(conn, "ADMIN_USER_CHARACTER_ADD", uid, {"id": cid, **char})
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True, "id": cid})


@admin_users_bp.route("/<uid>/characters/<cid>", methods=["PATCH", "DELETE"])
@require_admin_auth
def edit_user_character(uid: str, cid: str):
    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, _account_row, links = loaded
    try:
        ids = _all_ids(uid, links)
        chars = _characters(conn, ids)
        current = next((c for c in chars if c["id"] == cid), None)
        if not current:
            return jsonify({"error": "Character not found", "code": "not_found"}), 404
        ph = ",".join("?" for _ in ids)
        if request.method == "DELETE":
            conn.execute(f"DELETE FROM user_saved_characters WHERE id = ? AND user_id IN ({ph})", [cid, *ids])
            rest = [c for c in chars if c["id"] != cid]
            if current["is_default"] and rest:
                conn.execute("UPDATE user_saved_characters SET is_default = 1 WHERE id = ? AND user_id = ?",
                             (rest[0]["id"], rest[0]["owner_id"]))
            _audit(conn, "ADMIN_USER_CHARACTER_DELETE", uid, current)
        else:
            char, err = _clean_char(request.get_json(silent=True) or {}, current)
            if err:
                return jsonify({"error": err, "code": "invalid"}), 400
            conn.execute(
                f"UPDATE user_saved_characters SET ign = ?, island_name = ?, title = ?, icon = ?, updated_at = ? "
                f"WHERE id = ? AND user_id IN ({ph})",
                [char["ign"], char["island_name"], char["title"], char["icon"], datetime.utcnow().isoformat(), cid, *ids],
            )
            _audit(conn, "ADMIN_USER_CHARACTER_EDIT", uid, {"id": cid, "before": current, "after": char})
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True})


@admin_users_bp.route("/<uid>/characters/<cid>/default", methods=["POST"])
@require_admin_auth
def set_default_character(uid: str, cid: str):
    loaded = _load(uid)
    if loaded is None:
        return _not_found()
    conn, _account_row, links = loaded
    try:
        ids = _all_ids(uid, links)
        if not any(c["id"] == cid for c in _characters(conn, ids)):
            return jsonify({"error": "Character not found", "code": "not_found"}), 404
        ph = ",".join("?" for _ in ids)
        conn.execute(
            f"UPDATE user_saved_characters SET is_default = CASE WHEN id = ? THEN 1 ELSE 0 END WHERE user_id IN ({ph})",
            [cid, *ids],
        )
        _audit(conn, "ADMIN_USER_CHARACTER_DEFAULT", uid, {"id": cid})
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True})
