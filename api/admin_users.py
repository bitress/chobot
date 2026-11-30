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
from datetime import datetime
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
    sort = request.args.get("sort") if request.args.get("sort") in SORTS else "last_seen"
    limit = max(1, min(int(request.args.get("limit", 50) or 50), 200))
    offset = max(0, int(request.args.get("offset", 0) or 0))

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
        for p, pid, uid, username, avatar, email, roles_json, created in conn.execute(
            "SELECT provider, provider_user_id, unified_user_id, username, avatar, email, roles_json, created_at "
            "FROM user_provider_links"
        ).fetchall():
            links.setdefault(str(uid), []).append({
                "provider": str(p or "").lower(), "provider_user_id": str(pid or ""), "username": username,
                "avatar": avatar, "email": email, "roles_json": roles_json, "created_at": created,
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
            "username": l.get("username"), "email": l.get("email"), "sub_tier": l.get("sub_tier"),
            "created_at": l.get("created_at"),
        } for l in links],
        "characters": characters,
        "access": _access(links, (grant or {}).get("access")),
        "grant": grant,
        "is_self": _is_self(uid, links),
        "audit": audit,
    })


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
    clear_grants_cache()
    # Lowered access takes effect now, not when their cached session next refreshes
    before, after = _access(links, previous)["level"], _access(links, access)["level"]
    if higher_access(before, after) == before and before != after:
        _sign_out_everywhere(uid, links)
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


def _char_audit(uid: str, action: str, details: dict) -> None:
    conn = connect_db()
    try:
        _audit(conn, action, uid, details)
        conn.commit()
    finally:
        conn.close()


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
