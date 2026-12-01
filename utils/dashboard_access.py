"""Who may use the website Mod Console, and how much of it.

    Islander (ADMIN_ROLE_ID) / Baby Islander / Discord admins  -> "full"
    Senior Mod                                                 -> "limited": Flights, XLog, Bundles
    everyone else (Baby Mods included)                         -> None

Admins can also grant console access from the Users page (dashboard_staff_grants, keyed by
Discord ID). A grant only ever raises what the Discord roles give.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from utils.config import Config

logger = logging.getLogger("DashboardAccess")

FULL = "full"
LIMITED = "limited"
ACCESS_LEVELS = (FULL, LIMITED)
_RANK = {None: 0, LIMITED: 1, FULL: 2}
# Console sections a limited user may open (the frontend hides the rest)
LIMITED_SECTIONS = ("flights", "xlog", "bundles")
# /dashboard/api endpoints a limited user may call (everything under /api/control-panel is
# Flights / XLog and stays open to them)
LIMITED_DASHBOARD_ENDPOINTS = frozenset({"dashboard.api_bundle_stats"})
# Discord IDs allowed into Settings (raw settings-table editor). Separate from the OTA list.
SETTINGS_OWNER_IDS = frozenset({"712983261684432897"})

GRANTS_TTL = 30
_grants_cache: dict[str, str] = {}
_grants_loaded_at = 0.0
_grants_lock = threading.Lock()

STAFF_GRANTS_DDL = """
CREATE TABLE IF NOT EXISTS dashboard_staff_grants (
    discord_id VARCHAR(64) PRIMARY KEY,
    access VARCHAR(16) NOT NULL,
    note TEXT DEFAULT NULL,
    granted_by VARCHAR(64) DEFAULT NULL,
    granted_by_name VARCHAR(255) DEFAULT NULL,
    created_at BIGINT NOT NULL
)
"""


def _role_ids(*values: Any) -> set[str]:
    return {str(v) for v in values if str(v or "").isdigit() and str(v) != "0"}


def role_access(user: Optional[dict]) -> Optional[str]:
    """Access from Discord roles alone."""
    if not user:
        return None
    if user.get("is_admin"):
        return FULL
    roles = {str(r) for r in (user.get("roles") or [])}
    if roles & _role_ids(Config.ADMIN_ROLE_ID, getattr(Config, "BABY_ISLANDER_ROLE_ID", None)):
        return FULL
    if roles & _role_ids(Config.SENIOR_MOD_ROLE_ID):
        return LIMITED
    return None


def user_discord_id(user: Optional[dict]) -> Optional[str]:
    if not user:
        return None
    discord = (user.get("connected_accounts") or {}).get("discord")
    for cand in (user.get("discord_id"), discord.get("id") if isinstance(discord, dict) else None, user.get("user_id")):
        if str(cand or "").strip().isdigit():
            return str(cand).strip()
    return None


def _load_grants() -> dict[str, str]:
    from utils.database import connect_db

    conn = connect_db()
    try:
        conn.execute(STAFF_GRANTS_DDL)
        return {
            str(did): str(access)
            for did, access in conn.execute("SELECT discord_id, access FROM dashboard_staff_grants").fetchall()
            if access in ACCESS_LEVELS
        }
    finally:
        conn.close()


def staff_grants() -> dict[str, str]:
    """{discord_id: access} for every grant, cached for GRANTS_TTL seconds."""
    global _grants_cache, _grants_loaded_at
    with _grants_lock:
        if time.time() - _grants_loaded_at < GRANTS_TTL:
            return _grants_cache
    try:
        grants = _load_grants()
    except Exception as exc:
        # Keep the last good set: a database blip must not drop everyone's granted access.
        # Retry in a few seconds rather than a full TTL.
        logger.warning("Staff grants unavailable: %s", exc)
        with _grants_lock:
            _grants_loaded_at = time.time() - GRANTS_TTL + 5
            return _grants_cache
    with _grants_lock:
        _grants_cache, _grants_loaded_at = grants, time.time()
    return grants


def clear_grants_cache() -> None:
    global _grants_loaded_at
    with _grants_lock:
        _grants_loaded_at = 0.0


def higher_access(a: Optional[str], b: Optional[str]) -> Optional[str]:
    return a if _RANK.get(a, 0) >= _RANK.get(b, 0) else b


def can_manage_settings(user: Optional[dict]) -> bool:
    """Only these Discord accounts may edit the raw `settings` table (Mod Console > Settings).

    Roles, staff grants and the bot secret never count: a bot-relayed user (via_bot) names
    whatever ID the caller sent, so it is refused even when that ID is on the list.
    """
    if not user or user.get("via_bot"):
        return False
    return user_discord_id(user) in SETTINGS_OWNER_IDS


def dashboard_access(user: Optional[dict]) -> Optional[str]:
    """FULL, LIMITED or None for a website user payload (roles are Discord role ids)."""
    if not user:
        return None
    by_role = role_access(user)
    if by_role == FULL:
        return FULL
    did = user_discord_id(user)
    return higher_access(by_role, staff_grants().get(did) if did else None)
