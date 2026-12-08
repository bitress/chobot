"""
ChoBot Web Dashboard
Mod-only web interface for island management, XLog reports, and analytics.
Access is protected by a secret key (DASHBOARD_SECRET env var).
"""

import json
import os
import re
import csv
import contextlib
import io
import secrets
import logging
import mimetypes
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from functools import wraps

from botocore.exceptions import ClientError, NoCredentialsError

from flask import (
    Blueprint, request, redirect,
    url_for, session, jsonify, abort, g, Response, send_from_directory,
)

from utils.config import Config
from utils.auth_tokens import get_auth_user, revoke_auth_token, update_auth_user
from utils.database import connect_db, get_backend
from sqlalchemy import and_, case, delete, distinct, func, insert, or_, select, update

from utils.db_core import (
    days_ago, insert_ignore, local_datetime, local_day, local_hour, local_weekday, manila_day_start, upsert,
)
from utils.db_models import (
    CommandSearchEvent, ControlPanelAudit, DashboardAuditEvent, DodoQueueEntry, DodoRevealMessage, IncidentWorkflow, Island,
    IslandVisit, MemberIdentityEvent, SearchAlias, Warning, WebsiteLoginEvent,
)

V = IslandVisit.__table__
W = Warning.__table__
RV = DodoRevealMessage.__table__
MIE = MemberIdentityEvent.__table__
DQ = DodoQueueEntry.__table__
IW = IncidentWorkflow.__table__
AE = DashboardAuditEvent.__table__


def _count(db, table, *where) -> int:
    return db.run(select(func.count()).select_from(table).where(*where)).fetchone()[0]


def _distinct_count(db, column, *where) -> int:
    return db.run(select(func.count(distinct(column))).where(*where)).fetchone()[0]


def _new_travelers(db, since: int, it: list) -> int:
    """Travelers (IGNs) whose first flight, of this island type, came after `since`."""
    firsts = (select(V.c.ign, func.min(V.c.timestamp).label("first_visit")).where(*it)
              .group_by(V.c.ign).subquery("firsts"))
    return db.run(select(func.count(distinct(firsts.c.ign))).where(firsts.c.first_visit > since)).fetchone()[0]


def _island_type_filter(island_type: str) -> list:
    """island_visits condition for island_type free / sub (by destination); none otherwise."""
    from api.control_panel import sub_destination_clause
    if island_type == "sub":
        return [sub_destination_clause()]
    if island_type == "free":
        return [~sub_destination_clause()]
    return []


def _new_island_row(island_id: str, map_url: str | None, updated_at) -> dict:
    """A minimal islands row, for a map uploaded before the island was set up."""
    return {"id": island_id, "name": island_id.upper(), "map_url": map_url, "updated_at": updated_at,
            "type": "", "items": "[]", "theme": "teal", "cat": "public", "description": "", "seasonal": "",
            "required_roles": "[]"}


def _visits_per_day(*where):
    """Flights per Manila day, oldest first, as {"day": "YYYY-MM-DD", "count": n} rows."""
    day = local_day(V.c.timestamp).label("day")
    return select(day, func.count().label("count")).where(*where).group_by(day).order_by(day)
from utils.discord_http import request as discord_request
from utils.identity_events import drop_first_setup
from utils.discord_membership import (
    DiscordMembershipUnavailable,
    DiscordNotGuildMember,
    REFRESH_SECONDS,
    STALE_GRACE_SECONDS,
    is_beyond_stale_grace,
    refresh_user_payload,
    should_refresh,
)
from utils.ops_status import (
    build_health_payload,
    create_backup,
    get_active_data_manager,
    ISLAND_NOTICE_STATUSES,
    get_maintenance_settings,
    island_notice,
    list_backups,
    set_island_notices,
    update_maintenance_settings,
)
from utils.helpers import clean_text
from utils import island_access, ota_update
from utils.dashboard_access import can_manage_settings

logger = logging.getLogger("Dashboard")

# ---------------------------------------------------------------------------
# Blueprint setup
# ---------------------------------------------------------------------------
dashboard = Blueprint(
    "dashboard",
    __name__,
)


@dashboard.app_template_filter("intcomma")
def _intcomma(value):
    """Format a number with thousands comma separators (e.g. 2000 → 2,000)."""
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return value

# Absolute path to the shared SQLite database
_DB_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "chobot.db",
)

ALLOWED_CATEGORIES = ("public", "member", "order")
ALLOWED_THEMES     = ("pink", "teal", "purple", "gold")
# What an island edit overwrites; required_roles is left to the bot's role sync
_ISLAND_EDIT_COLUMNS = ["name", "display_name", "is_visible", "type", "items", "theme", "cat",
                        "description", "seasonal", "updated_at"]

# Display status keys (derived from live SysBot telemetry)
STATUS_ONLINE     = "ONLINE"
STATUS_REFRESHING = "REFRESHING"
STATUS_OFFLINE    = "OFFLINE"

# Senior Mod role ID used during Discord OAuth login
ADMIN_ROLE_ID = Config.ADMIN_ROLE_ID

# Day-of-week label order (SQLite strftime('%w'): 0=Sunday … 6=Saturday)
_DOW_LABELS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]

# Max map upload size: 5 MB
MAX_MAP_SIZE      = 5 * 1024 * 1024
ALLOWED_MAP_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}



# ---------------------------------------------------------------------------
# Discord user resolution
# ---------------------------------------------------------------------------
# Cache: maps user_id → (display_name, cache_time)
_discord_user_cache: dict[str, tuple[str, float]] = {}
_discord_user_cache_lock = threading.Lock()
_DISCORD_CACHE_TTL = 3600  # seconds — refresh names after 1 hour

# User-Agent sent with every Discord API request.
# Discord (via Cloudflare) blocks requests that use the default Python-urllib
# User-Agent (error 1010).  The DiscordBot format is the accepted convention.
_DISCORD_USER_AGENT = "DiscordBot (https://github.com/bitress/chobot, 1.0)"

# Discord permission bit for the built-in Administrator privilege.
# Guild members with this bit set bypass role-ID checks and always get
# full admin access to the dashboard.
_ADMINISTRATOR_PERM = 0x8


def _resolve_discord_username(user_id) -> str:
    """Return the display name for a Discord user ID.

    Calls GET /api/v10/users/{id} using the Bot token and caches results for
    up to one hour.  Falls back to the raw ID string on any failure or when
    the token is not configured.
    """
    if not user_id:
        return "—"
    uid = str(user_id)
    with _discord_user_cache_lock:
        cached = _discord_user_cache.get(uid)
        if cached and (time.monotonic() - cached[1]) < _DISCORD_CACHE_TTL:
            return cached[0]
    token = Config.DISCORD_TOKEN
    if not token:
        return uid
    try:
        resp = discord_request(
            f"https://discord.com/api/v10/users/{uid}",
            headers={
                "Authorization": f"Bot {token}",
                "User-Agent":    _DISCORD_USER_AGENT,
            },
            timeout=5,
        )
        data = json.loads(resp.body)
        name = data.get("global_name") or data.get("username") or uid
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            logger.debug("Discord user lookup HTTP 403 for %s (user inaccessible)", uid)
        else:
            logger.warning("Discord user lookup HTTP %s for %s", exc.code, uid)
        name = uid
    except Exception as exc:
        logger.debug("Discord user lookup failed for %s: %s", uid, exc)
        name = uid
    with _discord_user_cache_lock:
        _discord_user_cache[uid] = (name, time.monotonic())
    return name


def _resolve_discord_usernames(user_ids) -> dict[str, str]:
    """Resolve a collection of Discord user IDs to display names in one pass.

    Deduplicates the input so each distinct ID is fetched at most once per
    call.  Returns a mapping of id → display name.
    """
    result: dict[str, str] = {}
    for uid in dict.fromkeys(str(i) for i in user_ids if i):
        result[uid] = _resolve_discord_username(uid)
    return result


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------
def get_db():
    """Return a synchronous configured database connection."""
    return connect_db()


# ---------------------------------------------------------------------------
# R2 / S3 helpers
# ---------------------------------------------------------------------------
def _get_r2_client():
    """Return a boto3 S3 client pointed at Cloudflare R2, or None if unconfigured."""
    from utils.r2 import get_r2_client
    return get_r2_client()


def _upload_map_to_r2(file_bytes: bytes, content_type: str, island_id: str) -> str:
    """Upload map image bytes to R2 and return the public URL."""
    client = _get_r2_client()
    if client is None:
        raise RuntimeError(
            "R2 is not configured — set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, "
            "R2_SECRET_ACCESS_KEY, R2_BUCKET_NAME, and R2_PUBLIC_URL in .env"
        )
    ext = mimetypes.guess_extension(content_type) or ".png"
    ext = {".jpe": ".jpg", ".jfif": ".jpg"}.get(ext, ext)
    key = f"maps/{island_id}{ext}"

    # Delete any pre-existing map files for this island (different extension)
    existing = client.list_objects_v2(
        Bucket=Config.R2_BUCKET_NAME,
        Prefix=f"maps/{island_id}",
    )
    for obj in existing.get("Contents", []):
        if obj["Key"] != key and "/" not in obj["Key"][len("maps/"):]:
            client.delete_object(Bucket=Config.R2_BUCKET_NAME, Key=obj["Key"])

    client.put_object(
        Bucket=Config.R2_BUCKET_NAME,
        Key=key,
        Body=file_bytes,
        ContentType=content_type,
        CacheControl=MAP_CACHE_CONTROL,
    )
    _upload_map_thumbnail(client, file_bytes, island_id)
    base = Config.R2_PUBLIC_URL.rstrip("/")
    return f"{base}/{key}"


# Map originals are 1-2.5 MB; every list/card view only needs a small preview.
# The site derives the thumbnail URL from map_url (maps/<id>.<ext> -> maps/thumbs/<id>.webp)
# and falls back to the original when the thumbnail is missing.
MAP_THUMB_WIDTH = 640
MAP_THUMB_QUALITY = 80
MAP_CACHE_CONTROL = "public, max-age=3600, stale-while-revalidate=86400"


def make_map_thumbnail(file_bytes: bytes, width: int = MAP_THUMB_WIDTH) -> bytes | None:
    """Return a WebP preview of a map image, or None if Pillow is missing or the image can't be read."""
    try:
        from PIL import Image
    except ImportError:
        logger.warning("Pillow not installed; skipping map thumbnail")
        return None
    try:
        with Image.open(io.BytesIO(file_bytes)) as im:
            im.load()
            im = im.convert("RGBA" if "A" in im.getbands() or im.mode == "P" else "RGB")
            im.thumbnail((width, width * 4), Image.LANCZOS)
            out = io.BytesIO()
            im.save(out, "WEBP", quality=MAP_THUMB_QUALITY, method=6)
            return out.getvalue()
    except Exception as exc:  # noqa: BLE001 - a bad thumbnail must never fail the upload
        logger.warning("Map thumbnail generation failed: %s", exc)
        return None


def _upload_map_thumbnail(client, file_bytes: bytes, island_id: str) -> None:
    thumb = make_map_thumbnail(file_bytes)
    if thumb is None:
        return
    try:
        client.put_object(
            Bucket=Config.R2_BUCKET_NAME,
            Key=f"maps/thumbs/{island_id}.webp",
            Body=thumb,
            ContentType="image/webp",
            CacheControl=MAP_CACHE_CONTROL,
        )
    except (ClientError, NoCredentialsError) as exc:
        logger.warning("Map thumbnail upload failed for %s: %s", island_id, exc)


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------
# The legacy dashboard login (secret key or /dashboard/oauth2) lives in Flask's signed cookie,
# which the server can't revoke: logging out only clears this browser's copy. So it ends a fixed
# time after login, whatever the cookie's own expiry says; that also bounds how long a session
# from before a DASHBOARD_SECRET rotation keeps working.
LEGACY_SESSION_MAX_AGE = 12 * 3600


def _check_session():
    if not session.get("mod_logged_in"):
        return False
    logged_in_at = int(session.get("mod_logged_in_at") or 0)
    if time.time() - logged_in_at > LEGACY_SESSION_MAX_AGE:
        _clear_dashboard_session()
        return False
    user_id = session.get("discord_user_id")
    if not user_id:
        return True
    checked_at = int(session.get("discord_checked_at") or 0)
    if time.time() - checked_at < REFRESH_SECONDS:
        return True
    try:
        refreshed = refresh_user_payload({
            "user_id": user_id,
            "username": session.get("discord_username", ""),
            "avatar": session.get("discord_avatar_url", ""),
            "discord_checked_at": checked_at,
        })
    except DiscordNotGuildMember:
        logger.info("Clearing dashboard OAuth session for user_id=%s: no longer in guild", user_id)
        _clear_dashboard_session()
        return False
    except DiscordMembershipUnavailable as exc:
        logger.warning("Could not refresh dashboard OAuth session for %s: %s", user_id, exc)
        if not checked_at or time.time() - checked_at >= STALE_GRACE_SECONDS:
            _clear_dashboard_session()
            return False
        return True

    if not refreshed.get("is_admin"):
        logger.info("Clearing dashboard OAuth session for user_id=%s: admin access removed", user_id)
        _clear_dashboard_session()
        return False

    session["mod_logged_in"] = True
    session["mod_role"] = "admin"
    session["discord_username"] = refreshed.get("username", "")
    session["discord_avatar_url"] = refreshed.get("avatar", "")
    session["discord_checked_at"] = refreshed.get("discord_checked_at", int(time.time()))
    return True


def _get_session_role():
    """Return the current session role (always 'admin' for authenticated sessions)."""
    return session.get("mod_role", "admin")


def _check_bearer():
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer ") and Config.DASHBOARD_SECRET:
        return secrets.compare_digest(auth[len("Bearer "):], Config.DASHBOARD_SECRET)
    return False


def _dashboard_bearer_user() -> dict | None:
    """The signed-in website user: Bearer token, or the HttpOnly session cookie."""
    from utils.auth_session import request_auth_token
    token = request_auth_token()
    if not token:
        return None
    user = get_auth_user(token)
    if not user:
        return None
    if not should_refresh(user):
        return user
    try:
        refreshed = refresh_user_payload(user)
        update_auth_user(token, refreshed)
        return refreshed
    except DiscordNotGuildMember:
        logger.info("Revoking dashboard bearer token for user_id=%s: no longer in guild", user.get("user_id"))
        revoke_auth_token(token)
        return None
    except DiscordMembershipUnavailable as exc:
        logger.warning("Could not refresh dashboard bearer user %s: %s", user.get("user_id"), exc)
        if is_beyond_stale_grace(user):
            revoke_auth_token(token)
            return None
        return user


def _is_dashboard_mod_user(user: dict | None) -> bool:
    if not user:
        return False
    if user.get("is_admin") or user.get("is_mod"):
        return True
    roles = {str(role) for role in user.get("roles", [])}
    mod_role_ids = {
        str(Config.ADMIN_ROLE_ID or ""),
        str(Config.SENIOR_MOD_ROLE_ID or ""),
        str(Config.BABY_MOD_ROLE_ID or ""),
    } - {"", "0", "None"}
    return bool(roles & mod_role_ids)


def login_required(f):
    """Decorator for web routes — redirects to /dashboard/login if not authenticated."""
    @wraps(f)
    def _decorated(*args, **kwargs):
        if not _check_session():
            return redirect(url_for("dashboard.login"))
        return f(*args, **kwargs)
    return _decorated


def admin_required(f):
    """Decorator for admin-only web routes — redirects to login if not authenticated,
    or returns 403 Forbidden if authenticated but lacking admin privileges."""
    @wraps(f)
    def _decorated(*args, **kwargs):
        if not _check_session():
            return redirect(url_for("dashboard.login"))
        if _get_session_role() != "admin":
            abort(403)
        return f(*args, **kwargs)
    return _decorated


def api_auth_required(f):
    """Decorator for JSON API routes; accepts dashboard secret, session, or mod bearer token."""
    @wraps(f)
    def _decorated(*args, **kwargs):
        if _check_bearer() or _check_session():
            return f(*args, **kwargs)

        user = _dashboard_bearer_user()
        if not user:
            return jsonify({"error": "Unauthorized"}), 401
        from utils.dashboard_access import LIMITED, LIMITED_DASHBOARD_ENDPOINTS, dashboard_access
        access = dashboard_access(user)
        if not access:
            return jsonify({"error": "Forbidden"}), 403
        # Senior Mods get Flights / XLog / Bundles only
        if access == LIMITED and request.endpoint not in LIMITED_DASHBOARD_ENDPOINTS:
            return jsonify({"error": "Forbidden: Islander role required", "code": "forbidden"}), 403
        return f(*args, **kwargs)
    return _decorated


def ops_owner_required(allow_secret: bool = False):
    """Ops endpoints (deploy, restart, backups, DB cleanup, maintenance switches): the settings
    owner's website login only (utils.dashboard_access.SETTINGS_OWNER_IDS).

    Roles, staff grants and the legacy Flask session don't count. `allow_secret` also accepts
    the bare DASHBOARD_SECRET (kept for /api/update, which always took it). Writes must be
    JSON: a cross-site form can't send that without a CORS preflight, which the API refuses.
    """
    def wrap(f):
        @wraps(f)
        def _decorated(*args, **kwargs):
            if not (allow_secret and _check_bearer()):
                user = _dashboard_bearer_user()
                if not user:
                    return jsonify({"ok": False, "error": "Unauthorized"}), 401
                if not can_manage_settings(user):
                    logger.warning("Ops access refused for user_id=%s on %s", user.get("user_id"), request.endpoint)
                    return jsonify({"ok": False, "error": "Forbidden", "code": "forbidden"}), 403
                # A login can ride on the session cookie; the secret is a header a form can't send
                if request.method not in ("GET", "HEAD") and not request.is_json:
                    return jsonify({"ok": False, "error": "Send a JSON body", "code": "json_required"}), 415
            return f(*args, **kwargs)
        return _decorated
    return wrap


def _csrf_token() -> str:
    """Return the current CSRF token, creating one for this browser session."""
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def _csrf_is_valid() -> bool:
    expected = session.get("csrf_token", "")
    provided = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
    return bool(expected and provided and secrets.compare_digest(expected, provided))


# ---------------------------------------------------------------------------
# Template context processor — injects current_role into every page
# ---------------------------------------------------------------------------
@dashboard.context_processor
def _inject_user():
    return {
        "current_role":       session.get("mod_role", "admin"),
        "discord_username":   session.get("discord_username", ""),
        "discord_user_id":    session.get("discord_user_id", ""),
        "discord_avatar_url": session.get("discord_avatar_url", ""),
        "oauth_configured":   bool(Config.DISCORD_CLIENT_ID),
        "csrf_token":         _csrf_token(),
    }


# ---------------------------------------------------------------------------
# Filesystem helpers
# ---------------------------------------------------------------------------
def _read_file(folder_path, filename):
    if filename in ("Dodo.txt", "Visitors.txt", "Villagers.txt"):
        if filename == "Villagers.txt":
            return None
        isl_name = os.path.basename(str(folder_path or "").rstrip(r"\/"))
        try:
            from utils.sysbot_telemetry import get_cached_island_telemetry
            telem = get_cached_island_telemetry(isl_name, mask_sub_dodo=False)
            if telem and telem.get("is_online"):
                if filename == "Dodo.txt":
                    return telem.get("raw_dodo")
                elif filename == "Visitors.txt":
                    v_cnt = telem.get("visitors_count", 0)
                    v_list = telem.get("visitor_list") or []
                    return f"{v_cnt}\n" + "\n".join(v_list) if v_list else str(v_cnt)
        except Exception:
            pass
        return None
    try:
        with open(os.path.join(folder_path, filename), "r", encoding="utf-8-sig") as fh:
            return fh.read().strip()
    except (FileNotFoundError, IOError, UnicodeDecodeError):
        return None


def _write_file(folder_path, filename, content):
    with open(os.path.join(folder_path, filename), "w", encoding="utf-8") as fh:
        fh.write(content)


def _parse_visitor_value(raw):
    """Normalize the content of Visitors.txt.

    The C# SysBot may write the file as a plain number ("3") or with a label
    ("Visitors: 3").  This strips any leading label so callers always receive
    the bare value ("3", "FULL", etc.).
    """
    if not raw:
        return raw
    cleaned = re.sub(r'(?i)^\s*visitors\s*:\s*', '', str(raw)).strip()
    return cleaned if cleaned else None


def _parse_visitor_list(raw):
    """Parse Visitors.txt content into a (count, names) tuple.

    Handles the multi-line format produced by the C# SysBot::

        The following visitors are on {TownName}:
        #1: PlayerName
        #2: Available slot
        ...

    Also handles the legacy single-value format ("3", "Visitors: 3", "FULL").

    Returns:
        (visitor_count: int, visitor_names: list[str])
    """
    if not raw:
        return 0, []

    if isinstance(raw, list):
        lines = [str(l).strip() for l in raw if str(l).strip()]
    elif isinstance(raw, str):
        lines = [l.strip() for l in raw.strip().splitlines() if l.strip()]
    else:
        return 0, []

    # New multi-line format from C# bot
    if lines and lines[0].lower().startswith("the following visitors are on"):
        names = []
        for line in lines[1:]:
            m = re.match(r'^#\d+:\s*(.+)$', line)
            if m:
                name = m.group(1).strip()
                if name.lower() != "available slot":
                    names.append(name)
        return len(names), names

    # Legacy single-value format
    cleaned = _parse_visitor_value(raw if isinstance(raw, str) else "")
    if not cleaned:
        return 0, []
    if cleaned.isdigit():
        return int(cleaned), []
    if cleaned.upper() == "FULL":
        return 7, []
    return 0, []


def _collect_fs_islands():
    """Return a dict keyed by uppercase island name with live SysBot telemetry."""
    result = {}
    try:
        from utils.sysbot_telemetry import get_all_cached_telemetry
        all_telem = get_all_cached_telemetry(mask_sub_dodo=False)
        order_isl = (getattr(Config, "ORDER_BOT_ISLAND", "SINTA") or "SINTA").upper()
        for isl_name, telem in all_telem.items():
            uname = isl_name.upper()
            result[uname] = {
                "name":        uname,
                "fs_path":     None,
                "fs_type":     "Order" if uname == order_isl else "Live",
                "fs_dodo":     telem.get("raw_dodo") if telem.get("is_online") else None,
                "fs_visitors": telem.get("visitors_count", 0) if telem.get("is_online") else 0,
            }
    except Exception:
        pass
    return result


def _ts_to_str(ts):
    """Convert a Unix timestamp int to a human-readable UTC string."""
    if ts is None:
        return "\u2014"
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (ValueError, OverflowError, OSError):
        return str(ts)


def _row_value(row, key):
    """row[key], or None when the query didn't select that column."""
    return row[key] if key in row.keys() else None


def _optional_rows(db, stmt) -> list:
    """Rows of a query; every table exists now (migrations), so this is a plain read."""
    return db.run(stmt).fetchall()


def row_to_island_dict(row: dict) -> dict:
    """Decode JSON columns and return a plain dict."""
    try:
        row["items"] = json.loads(row.get("items") or "[]")
    except (ValueError, TypeError):
        row["items"] = []
    try:
        row["required_roles"] = json.loads(row.get("required_roles") or "[]")
    except (ValueError, TypeError):
        row["required_roles"] = []
    row["is_visible"] = bool(row.get("is_visible", 1))
    return row


def _live_island_fields(live: dict | None) -> dict:
    """Status, Dodo code, visitors and bot presence for one island from its telemetry entry.

    `live` is a raw SysBot telemetry entry (unmasked). None means the worker has not polled the
    island yet: it reads as OFFLINE with discord_bot_online None (unknown).
    """
    live = live or {}
    online = bool(live.get("is_online"))
    refreshing = online and bool(live.get("is_refreshing_dodo"))
    return {
        "status": STATUS_REFRESHING if refreshing else (STATUS_ONLINE if online else STATUS_OFFLINE),
        "dodo_code": live.get("raw_dodo") if online and live.get("is_dodo_valid") else None,
        "visitors": int(live.get("visitors_count") or 0) if online else 0,
        "discord_bot_online": online if live else None,
    }


def _live_telemetry() -> dict[str, dict]:
    """The SysBot telemetry cache by lowercase island name (= islands.id), unmasked."""
    try:
        from utils.sysbot_telemetry import get_all_cached_telemetry
        return {k.lower(): v for k, v in get_all_cached_telemetry(mask_sub_dodo=False).items()}
    except Exception:
        return {}


def _apply_live_status(islands: list[dict]) -> list[dict]:
    """Overlay live status / dodo_code / visitors / discord_bot_online onto island dicts in place."""
    telemetry = _live_telemetry()
    for isl in islands:
        isl.update(_live_island_fields(telemetry.get(str(isl.get("id") or "").lower())))
    return islands


# Backward-compatible alias for internal callers
_row_to_island_dict = row_to_island_dict

# Canonical fields exposed by the public API (in consistent order)
_API_ISLAND_FIELDS = (
    "cat", "description", "discord_bot_online", "dodo_code", "id", "items",
    "map_url", "name", "display_name", "is_visible", "required_roles", "seasonal", "status", "theme",
    "type", "updated_at", "visitors", "channel_id", "access_source",
)


def _island_api_dict(isl: dict) -> dict:
    """Return a clean API-facing dict containing only canonical island fields."""
    return {field: isl.get(field) for field in _API_ISLAND_FIELDS}


def _json_bool(data: dict, key: str, fallback: bool = True) -> bool:
    """Read a JSON boolean-ish value without treating omitted fields as false."""
    if key not in data:
        return fallback
    value = data.get(key)
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off", ""}
    return bool(value)


def _island_access_status(isl: dict, *, force_refresh: bool = False) -> dict:
    """Return dashboard-facing access status for one island."""
    info = island_access.resolved_island_required_roles(
        isl.get("name"),
        isl.get("cat"),
        isl.get("required_roles") or [],
        isl.get("type"),
        isl.get("channel_id"),
        force_refresh=force_refresh,
    )
    role_names = island_access.get_guild_role_names()
    is_member = island_access.is_member_island(isl.get("cat"), isl.get("type"))
    warnings = []
    if is_member and not info.channel_id:
        warnings.append("missing_channel_id")
    if is_member and info.role_count == 0:
        warnings.append("no_view_roles")
    if is_member and info.access_source != "discord_channel":
        warnings.append("using_database_fallback")
    return {
        "id": isl.get("id"),
        "name": isl.get("name"),
        "cat": isl.get("cat"),
        "type": isl.get("type"),
        "is_member": is_member,
        "channel_id": info.channel_id,
        "access_source": info.access_source,
        "required_roles": [island_access.role_payload(role_id, role_names) for role_id in info.required_roles],
        "required_role_ids": info.required_roles,
        "role_count": info.role_count,
        "warnings": warnings,
        "ok": not warnings,
    }


def _event_severity(kind: str) -> str:
    if kind in {"ban", "repeat_offender"}:
        return "critical"
    if kind in {"unknown_traveler", "no_island_access", "recent_nickname_change", "dodo_without_flight"}:
        return "warning"
    if kind in {"active_warning", "investigation"}:
        return "attention"
    return "info"


def _incident_source_id(kind: str, payload: dict) -> str:
    """Build a stable workflow key for a derived incident signal."""
    for key in ("id", "visit_id"):
        value = payload.get(key)
        if value not in (None, ""):
            return str(value)
    user_id = payload.get("user_id") or "unknown"
    timestamp = payload.get("timestamp") or payload.get("created_at") or payload.get("last_warning_at") or ""
    return f"{user_id}:{timestamp}"


def _load_incident_workflow_map(db, source_pairs: list[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    if not source_pairs:
        return {}
    result = {}
    try:
        for kind, source_id in source_pairs:
            row = db.run(select(IW).where(IW.c.source_kind == kind, IW.c.source_id == source_id)).fetchone()
            if row:
                result[(kind, source_id)] = dict(row)
    except Exception:
        return {}
    return result


def _incident_event(kind: str, title: str, timestamp, user_id, payload: dict) -> dict:
    payload = dict(payload)
    source_id = _incident_source_id(kind, payload)
    return {
        "kind": kind,
        "source_id": source_id,
        "severity": _event_severity(kind),
        "title": title,
        "timestamp": _ts_to_str(timestamp),
        "timestamp_raw": timestamp,
        "user_id": user_id,
        "trust_profile_url": url_for("dashboard.trust", user_id=user_id) if user_id else None,
        "payload": payload,
    }


def _latest_authorization_after_identity_event(db, user_id, guild_id, created_at):
    if user_id is None or created_at is None:
        return None
    stmt = select(func.max(V.c.timestamp).label("authorized_at")).where(
        V.c.user_id == user_id, V.c.authorized == 1, V.c.user_id.is_not(None), V.c.timestamp >= int(created_at))
    if guild_id is not None:
        stmt = stmt.where(V.c.guild_id == guild_id)
    row = db.run(stmt).fetchone()
    if not row:
        return None
    return row["authorized_at"]


def _identity_event_cleared_by_authorization(db, row) -> tuple[bool, int | None]:
    authorized_at = _latest_authorization_after_identity_event(
        db,
        row["user_id"],
        row["guild_id"] if "guild_id" in row.keys() else None,
        row["created_at"],
    )
    return authorized_at is not None, authorized_at


def _recent_incident_payload(limit: int = 25) -> dict:
    """Collect moderation signals for the incident center."""
    now = int(time.time())
    db = get_db()
    try:
        unknown = db.run(
            select(V.c.id, V.c.ign, V.c.destination, V.c.user_id, V.c.timestamp, V.c.island_type,
                   V.c.has_island_access)
            .where(V.c.authorized == 0).order_by(V.c.timestamp.desc()).limit(limit)
        ).fetchall()
        warnings = db.run(
            select(W, V.c.ign, V.c.destination).select_from(W.outerjoin(V, W.c.visit_id == V.c.id))
            .where(W.c.timestamp.is_not(None), W.c.timestamp >= now - 3 * 86400)
            .order_by(W.c.timestamp.desc()).limit(limit)
        ).fetchall()
        dodo_reveals = _optional_rows(db, select(RV).order_by(RV.c.created_at.desc()).limit(limit))
        identity_events = _optional_rows(db, select(MIE).order_by(MIE.c.created_at.desc()).limit(limit))
        queue = db.run(
            select(DQ).where(DQ.c.status.in_(("waiting", "called", "investigating")))
            .order_by(DQ.c.created_at.asc()).limit(limit)
        ).fetchall()
        warning_count = func.count().label("warning_count")
        last_warning = func.max(W.c.timestamp).label("last_warning_at")
        repeat_offenders = db.run(
            select(W.c.user_id, warning_count, last_warning)
            .where(W.c.user_id.is_not(None), W.c.timestamp >= now - 30 * 86400)
            .group_by(W.c.user_id).having(func.count() >= 2)
            .order_by(warning_count.desc(), last_warning.desc()).limit(limit)
        ).fetchall()
        workflow_rows = db.run(
            select(IW).where(IW.c.status.in_(("open", "investigating", "watching")))
            .order_by(IW.c.updated_at.desc()).limit(limit)
        ).fetchall()

        events = []
        for row in unknown:
            kind = "no_island_access" if row["has_island_access"] == 0 else "unknown_traveler"
            events.append(_incident_event(
                kind,
                f"{row['ign']} visited {row['destination']}",
                row["timestamp"],
                row["user_id"],
                dict(row),
            ))
        for row in warnings:
            action = (row["action_type"] or "WARN").lower()
            kind = "investigation" if action == "note" else "active_warning"
            events.append(_incident_event(
                kind,
                f"{row['action_type']} for {row['ign'] or row['user_id'] or 'unknown user'}",
                row["timestamp"],
                row["user_id"],
                dict(row),
            ))
        for row in dodo_reveals:
            events.append(_incident_event(
                "dodo_reveal",
                f"Dodo revealed for {row['island_clean']}",
                row["created_at"],
                row["user_id"],
                dict(row),
            ))
        for row in queue:
            events.append(_incident_event(
                "dodo_queue",
                f"{row['username'] or row['user_id']} is queued for {row['island_name']}",
                row["created_at"],
                row["user_id"],
                dict(row),
            ))
        actionable_identity_events = []
        suppressed_identity_events = []
        for row in drop_first_setup(identity_events, get=_row_value):
            cleared, authorized_at = _identity_event_cleared_by_authorization(db, row)
            payload = dict(row)
            payload["cleared_by_authorization"] = cleared
            payload["cleared_authorized_at"] = authorized_at
            if cleared:
                suppressed_identity_events.append(payload)
                continue
            actionable_identity_events.append(payload)
            events.append(_incident_event(
                "recent_nickname_change",
                f"Identity event for {row['user_id']}",
                row["created_at"],
                row["user_id"],
                payload,
            ))
        for row in repeat_offenders:
            events.append(_incident_event(
                "repeat_offender",
                f"{row['user_id']} has {row['warning_count']} recent actions",
                row["last_warning_at"],
                row["user_id"],
                dict(row),
            ))

        source_pairs = [(event["kind"], event["source_id"]) for event in events]
        workflow_map = _load_incident_workflow_map(db, source_pairs)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        db.close()

    for event in events:
        workflow = workflow_map.get((event["kind"], event["source_id"]))
        if workflow:
            event["workflow"] = workflow
            event["status"] = workflow.get("status") or "open"
            event["assigned_to"] = workflow.get("assigned_to") or ""
            event["note"] = workflow.get("note") or ""
            event["severity"] = workflow.get("severity") or event["severity"]
        else:
            event["workflow"] = None
            event["status"] = "new"
            event["assigned_to"] = ""
            event["note"] = ""

    workflow_only = []
    for row in workflow_rows:
        key = (row["source_kind"], row["source_id"])
        if key not in workflow_map:
            workflow_only.append({
                "kind": row["source_kind"],
                "source_id": row["source_id"],
                "severity": row["severity"],
                "title": row["title"],
                "timestamp": _ts_to_str(row["updated_at"]),
                "timestamp_raw": row["updated_at"],
                "user_id": None,
                "trust_profile_url": None,
                "payload": {},
                "workflow": dict(row),
                "status": row["status"],
                "assigned_to": row["assigned_to"] or "",
                "note": row["note"] or "",
            })
    events.extend(workflow_only)

    return {
        "ok": True,
        "summary": {
            "unknown_travelers": len(unknown),
            "active_warnings": len(warnings),
            "recent_dodo_reveals": len(dodo_reveals),
            "recent_identity_events": len(actionable_identity_events),
            "suppressed_identity_events": len(suppressed_identity_events),
            "open_queue_entries": len(queue),
            "repeat_offenders": len(repeat_offenders),
            "workflow_open": sum(1 for row in workflow_rows if row["status"] in {"open", "investigating", "watching"}),
        },
        "events": sorted(events, key=lambda item: item.get("timestamp_raw") or 0, reverse=True)[:limit],
        "unknown_travelers": [dict(row) for row in unknown],
        "active_warnings": [dict(row) for row in warnings],
        "recent_dodo_reveals": [dict(row) for row in dodo_reveals],
        "recent_identity_events": actionable_identity_events,
        "suppressed_identity_events": suppressed_identity_events,
        "open_queue": [dict(row) for row in queue],
        "repeat_offenders": [dict(row) for row in repeat_offenders],
        "workflow": [dict(row) for row in workflow_rows],
    }


def _command_analytics_payload(days: int = 30, limit: int = 15) -> dict:
    cutoff = int(time.time()) - max(days, 1) * 86400
    db = get_db()
    try:
        CS = CommandSearchEvent.__table__
        recent = CS.c.created_at >= cutoff
        count = func.count().label("count")
        failed_n = func.sum(case((CS.c.found == 0, 1), else_=0))
        top_queries = db.run(
            select(CS.c.command, CS.c.normalized_query, count, failed_n.label("failed_count")).where(recent)
            .group_by(CS.c.command, CS.c.normalized_query).order_by(count.desc()).limit(limit)
        ).fetchall()
        failed = db.run(
            select(CS.c.command, CS.c.normalized_query, count).where(recent, CS.c.found == 0)
            .group_by(CS.c.command, CS.c.normalized_query).order_by(count.desc()).limit(limit)
        ).fetchall()
        channels = db.run(
            select(CS.c.channel_id, count).where(recent, CS.c.channel_id.is_not(None), CS.c.channel_id != "")
            .group_by(CS.c.channel_id).order_by(count.desc()).limit(limit)
        ).fetchall()
        totals = db.run(select(func.count().label("total"), failed_n.label("failed")).where(recent)).fetchone()
        busiest_islands = db.run(
            select(V.c.destination, count).where(V.c.timestamp >= cutoff)
            .group_by(V.c.destination).order_by(count.desc()).limit(limit)
        ).fetchall()
        hour = local_hour(V.c.timestamp).label("hour")
        peak_hours = db.run(
            select(hour, count).where(V.c.timestamp >= cutoff).group_by(hour).order_by(count.desc()).limit(limit)
        ).fetchall()
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        db.close()

    total = int(totals["total"] or 0) if totals else 0
    failed_total = int(totals["failed"] or 0) if totals else 0
    return {
        "ok": True,
        "days": days,
        "summary": {
            "total_searches": total,
            "failed_searches": failed_total,
            "success_rate_pct": round((total - failed_total) * 100 / total, 1) if total else None,
        },
        "top_queries": [dict(row) for row in top_queries],
        "failed_queries": [dict(row) for row in failed],
        "top_channels": [dict(row) for row in channels],
        "busiest_islands": [dict(row) for row in busiest_islands],
        "peak_hours": [dict(row) for row in peak_hours],
    }


def _load_dashboard_islands() -> list[dict]:
    db = get_db()
    try:
        rows = db.run(select(Island.__table__).order_by(Island.name)).fetchall()
        return _merge_dashboard_fs_islands([_row_to_island_dict(dict(r)) for r in rows])
    finally:
        db.close()


def _fs_island_stub(fs: dict) -> dict:
    """Build dashboard metadata for an island folder that has no DB row yet."""
    name = fs.get("name", "")
    fs_type = fs.get("fs_type") or ""
    cat = "member" if fs_type == "VIP" else "order" if fs_type == "Order" else "public"
    island_type = "Order Bot" if fs_type == "Order" else fs_type
    channel_id = str(Config.ORDER_BOT_CHANNEL_ID or "") if fs_type == "Order" else None
    return {
        "id": name.lower(),
        "name": name,
        "display_name": None,
        "is_visible": True,
        "type": island_type,
        "items": [],
        "theme": "teal",
        "cat": cat,
        "description": "",
        "seasonal": "Year-Round" if fs_type == "Order" else "",
        "map_url": None,
        "updated_at": None,
        "required_roles": [],
        "channel_id": channel_id,
    }


def _merge_dashboard_fs_islands(db_islands: list[dict]) -> list[dict]:
    """Return DB islands plus filesystem-only islands such as Sinta/order bot."""
    fs_map = _collect_fs_islands()
    merged = []
    seen = set()

    for isl in db_islands:
        uname = str(isl.get("name") or isl.get("id") or "").upper()
        if uname:
            seen.add(uname)
        merged.append(_merge_island(isl, fs_map.get(uname)))

    for uname, fs in fs_map.items():
        if uname in seen:
            continue
        merged.append(_merge_island(_fs_island_stub(fs), fs))

    merged.sort(key=lambda item: str(item.get("name") or item.get("id") or ""))
    return merged


def _find_island_filesystem_meta(island_id: str, display_name: str | None = None) -> dict:
    """Return filesystem metadata used by the legacy island detail page."""
    upper = (display_name or island_id).upper()
    # Live values come from the SysBot telemetry cache, not the SysBot folders.
    fs_islands = _collect_fs_islands()
    telem = fs_islands.get(upper) or fs_islands.get(str(island_id).upper())
    return {
        "fs_path": None,
        "fs_type": telem.get("fs_type") if telem else None,
        "fs_dodo": telem.get("fs_dodo") if telem else None,
        "fs_visitors": str(telem.get("fs_visitors")) if telem and telem.get("fs_visitors") is not None else None,
    }


def _island_sparkline_7d(destination: str) -> list[dict]:
    """Return per-island visit counts for the last seven days."""
    db_sp = get_db()
    try:
        return [
            dict(r) for r in db_sp.run(
                _visits_per_day(func.lower(V.c.destination) == func.lower(destination), V.c.timestamp > days_ago(7))
            ).fetchall()
        ]
    except Exception:
        return []
    finally:
        db_sp.close()


def _island_detail_api_dict(isl: dict) -> dict:
    """Return the React dashboard island editor payload."""
    payload = _island_api_dict(isl)
    payload.update(_find_island_filesystem_meta(isl.get("id", ""), isl.get("name")))
    payload.update({
        "allowed_categories": list(ALLOWED_CATEGORIES),
        "allowed_themes": list(ALLOWED_THEMES),
        "r2_configured": bool(
            Config.R2_ACCOUNT_ID
            and Config.R2_ACCESS_KEY_ID
            and Config.R2_SECRET_ACCESS_KEY
            and Config.R2_BUCKET_NAME
            and Config.R2_PUBLIC_URL
        ),
        "sparkline_7d": _island_sparkline_7d(isl.get("name") or isl.get("id", "")),
    })
    return payload


def _merge_island(db_row: dict, fs: dict | None) -> dict:
    """Overlay live filesystem data (Dodo / Visitors) onto a DB island record."""
    db_row["fs_dodo"]     = fs["fs_dodo"]     if fs else None
    db_row["fs_visitors"] = fs["fs_visitors"] if fs else None
    db_row["fs_type"]     = fs["fs_type"]     if fs else None
    db_row["fs_path"]     = fs["fs_path"]     if fs else None
    return db_row


# ===========================================================================
# WEB ROUTES
# ===========================================================================

# ---------------------------------------------------------------------------
# Domain restriction — dashboard is served from the API_BASE_URL host,
# and localhost for local development.
# ---------------------------------------------------------------------------
# API_BASE_URL can be an internal address in production, so the public console host is
# always allowed too (DASHBOARD_HOSTS adds more). Without it every /dashboard/api/*
# request from console.chopaeng.com returned 404 (Islands and Analytics pages).
_ALLOWED_DASHBOARD_HOSTS = {
    host
    for host in (
        urllib.parse.urlparse(Config.API_BASE_URL).hostname,
        "console.chopaeng.com",
        "localhost",
        "127.0.0.1",
        *(h.strip().lower() for h in os.getenv("DASHBOARD_HOSTS", "").split(",")),
    )
    if host
}


def _dashboard_notice(message: str, category: str = "info") -> None:
    """Log retired dashboard page notices that used to be Flask flash messages."""
    logger.info("Dashboard UI notice [%s]: %s", category, message)


def _dashboard_frontend_response(*_args, **_kwargs):
    """Send dashboard page requests to the React frontend app."""
    frontend = getattr(Config, "DASHBOARD_FRONTEND_URL", "").strip().rstrip("/")
    if frontend:
        path = request.path
        if path.startswith("/dashboard"):
            path = path[len("/dashboard"):] or "/"
        query = f"?{request.query_string.decode()}" if request.query_string else ""
        return redirect(f"{frontend}{path}{query}")
    return jsonify({
        "error": "Dashboard UI is served by the React frontend",
        "api": "/dashboard/api",
        "path": request.path,
    }), 404


def _is_dashboard_frontend_request() -> bool:
    """True for dashboard UI routes owned by the React frontend."""
    path = request.path.rstrip("/") or "/dashboard"
    if path.startswith("/dashboard/api"):
        return False
    if path.startswith("/dashboard/static"):
        return False
    if path.startswith("/dashboard/oauth2"):
        return False
    if path.endswith("/analytics/export.csv"):
        return False

    exact_pages = {
        "/dashboard",
        "/dashboard/login",
        "/dashboard/auth-log",
        "/dashboard/forbidden",
        "/dashboard/islands",
        "/dashboard/logs",
        "/dashboard/status",
        "/dashboard/analytics",
        "/dashboard/database",
        "/dashboard/ops",
        "/dashboard/incidents",
        "/dashboard/trust",
    }
    return path in exact_pages or path.startswith("/dashboard/islands/")


@dashboard.before_request
def _restrict_to_console_domain():
    """Return 404 for any request that did not arrive via an allowed dashboard host."""
    host = request.host.split(":")[0]  # strip optional port
    if host not in _ALLOWED_DASHBOARD_HOSTS:
        abort(404)
    if _is_dashboard_frontend_request():
        return _dashboard_frontend_response()
    if request.method in {"POST", "PUT", "DELETE"} and not request.path.startswith("/dashboard/api/"):
        if not _csrf_is_valid():
            abort(403)


@dashboard.errorhandler(403)
def _forbidden(_e):
    return jsonify({"error": "Forbidden"}), 403

@dashboard.errorhandler(500)
def _internal_server_error(e):
    logger.exception("Internal server error: %s", e)
    return jsonify({"error": "Internal server error"}), 500


@dashboard.route("/api/session", methods=["GET"])
def api_session():
    """Return the current dashboard session state for a React dashboard."""
    user = _dashboard_bearer_user()
    from utils.dashboard_access import dashboard_access
    bearer_mod = bool(dashboard_access(user))
    session_auth = _check_session()
    role = _get_session_role() if session_auth else ("admin" if bearer_mod else None)
    return jsonify({
        "authenticated": bool(session_auth or bearer_mod or _check_bearer()),
        "role": role,
        "frontend_owned": True,
        "csrf_token": _csrf_token() if session_auth else None,
        "user": user if bearer_mod else {
            "id": session.get("discord_user_id"),
            "username": session.get("discord_username"),
            "avatar": session.get("discord_avatar_url"),
        } if session_auth else None,
    })


# Failed secret-key logins, per client IP and in total. The secret is the master key (admin,
# acting for any mod, OTA update), so guessing it must be slow: 5 misses per IP per 15 minutes,
# and 50 across everyone (so rotating IPs doesn't help). Success clears that IP's count.
_LOGIN_WINDOW_SECONDS = 15 * 60
_LOGIN_MAX_FAILS_PER_IP = 5
_LOGIN_MAX_FAILS_TOTAL = 50
_login_fails: dict[str, list[float]] = {}
_login_fails_lock = threading.Lock()


def _login_client_ip() -> str:
    # Not X-Forwarded-For: its first entry is whatever the client sent. CF-Connecting-IP is set by
    # Cloudflare (the API is only reachable through the tunnel); remote_addr is ProxyFix-resolved.
    return (request.headers.get("CF-Connecting-IP") or "").strip() or request.remote_addr or ""


def _secret_login_retry_after(ip: str) -> int:
    """Seconds until this IP may try again, or 0."""
    now = time.time()
    with _login_fails_lock:
        for key in list(_login_fails):
            _login_fails[key] = [t for t in _login_fails[key] if now - t < _LOGIN_WINDOW_SECONDS]
            if not _login_fails[key]:
                del _login_fails[key]
        mine = _login_fails.get(ip, [])
        everyone = sorted(t for times in _login_fails.values() for t in times)
    waits = []
    if len(mine) >= _LOGIN_MAX_FAILS_PER_IP:
        waits.append(mine[-_LOGIN_MAX_FAILS_PER_IP] + _LOGIN_WINDOW_SECONDS - now)
    if len(everyone) >= _LOGIN_MAX_FAILS_TOTAL:
        waits.append(everyone[-_LOGIN_MAX_FAILS_TOTAL] + _LOGIN_WINDOW_SECONDS - now)
    return max(int(max(waits)) + 1, 1) if waits else 0


def _secret_login_failed(ip: str) -> None:
    with _login_fails_lock:
        _login_fails.setdefault(ip, []).append(time.time())


def _secret_login_succeeded(ip: str) -> None:
    with _login_fails_lock:
        _login_fails.pop(ip, None)


@dashboard.route("/api/login", methods=["POST"])
def api_login():
    """Secret-key login endpoint for a React dashboard."""
    ip = _login_client_ip()
    wait = _secret_login_retry_after(ip)
    if wait:
        resp = jsonify({"ok": False, "error": "Too many failed attempts. Try again later.", "code": "rate_limited"})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(wait)
        return resp
    payload = request.get_json(silent=True) or {}
    secret = payload.get("secret") or request.form.get("secret", "")
    if secret and Config.DASHBOARD_SECRET and secrets.compare_digest(secret, Config.DASHBOARD_SECRET):
        _secret_login_succeeded(ip)
        session["mod_logged_in"] = True
        session["mod_logged_in_at"] = int(time.time())
        session["mod_role"] = "admin"
        session.permanent = True
        return jsonify({
            "ok": True,
            "role": "admin",
            "csrf_token": _csrf_token(),
        })
    _secret_login_failed(ip)
    logger.warning("Dashboard secret login failed from %s", ip)
    return jsonify({"ok": False, "error": "Invalid secret key"}), 401


@dashboard.route("/api/logout", methods=["POST"])
def api_logout():
    """Clear the browser dashboard session for a React dashboard."""
    _clear_dashboard_session()
    return jsonify({"ok": True})


def _clear_dashboard_session() -> None:
    session.pop("mod_logged_in",       None)
    session.pop("mod_logged_in_at",    None)
    session.pop("mod_role",            None)
    session.pop("discord_user_id",     None)
    session.pop("discord_username",    None)
    session.pop("discord_avatar_url",  None)
    session.pop("discord_checked_at",  None)
    session.pop("oauth_state",         None)
    session.pop("csrf_token",          None)


@dashboard.route("/login", methods=["GET", "POST"])
def login():
    return _dashboard_frontend_response()


@dashboard.route("/logout")
def logout():
    _clear_dashboard_session()
    return redirect(url_for("dashboard.login"))


# ---------------------------------------------------------------------------
# Discord OAuth2 routes
# ---------------------------------------------------------------------------

@dashboard.route("/oauth2/redirect")
def oauth2_redirect():
    """Redirect the user to Discord's authorization page."""
    if not Config.DISCORD_CLIENT_ID:
        return redirect(url_for("dashboard.login"))
    if not Config.GUILD_ID:
        return redirect(url_for("dashboard.login"))
    state = secrets.token_hex(16)
    session["oauth_state"] = state
    # Derive the callback URL from the current request so operators don't need
    # to set a DISCORD_REDIRECT_URI env var — just register this URL in the
    # Discord application's OAuth2 Redirects list:
    #   https://your-domain/dashboard/oauth2/callback
    callback_url = url_for("dashboard.oauth2_callback", _external=True)
    params = urllib.parse.urlencode({
        "client_id":     Config.DISCORD_CLIENT_ID,
        "redirect_uri":  callback_url,
        "response_type": "code",
        "scope":         "identify guilds.members.read",
        "state":         state,
    })
    return redirect(f"https://discord.com/api/oauth2/authorize?{params}")


@dashboard.route("/oauth2/callback")
def oauth2_callback():
    """Handle the OAuth2 callback from Discord."""
    error = request.args.get("error")
    if error:
        return redirect(url_for("dashboard.login"))

    state = request.args.get("state", "")
    if state != session.pop("oauth_state", ""):
        return redirect(url_for("dashboard.login"))

    code = request.args.get("code", "")
    if not code:
        return redirect(url_for("dashboard.login"))

    # Exchange authorization code for access token
    # The redirect_uri must exactly match what was sent during the authorization request.
    callback_url = url_for("dashboard.oauth2_callback", _external=True)
    try:
        token_body = urllib.parse.urlencode({
            "client_id":     Config.DISCORD_CLIENT_ID,
            "client_secret": Config.DISCORD_CLIENT_SECRET,
            "grant_type":    "authorization_code",
            "code":          code,
            "redirect_uri":  callback_url,
        }).encode()
        resp = discord_request(
            "https://discord.com/api/oauth2/token",
            data=token_body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent":   _DISCORD_USER_AGENT,
            },
            method="POST",
            timeout=10,
        )
        token_resp = json.loads(resp.body)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode(errors="replace")
        except Exception:
            pass
        logger.error(
            "OAuth token exchange HTTP %s — redirect_uri=%s — Discord response: %s",
            exc.code, callback_url, body,
        )
        return redirect(url_for("dashboard.login"))
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as exc:
        logger.error("OAuth token exchange failed: %s", exc)
        return redirect(url_for("dashboard.login"))

    access_token = token_resp.get("access_token")
    if not access_token:
        return redirect(url_for("dashboard.login"))

    # Fetch the user's guild-member record (includes roles and computed permissions)
    role = None
    member_perms = 0
    try:
        resp = discord_request(
            f"https://discord.com/api/users/@me/guilds/{Config.GUILD_ID}/member",
            headers={
                "Authorization": f"Bearer {access_token}",
                "User-Agent":    _DISCORD_USER_AGENT,
            },
            timeout=10,
        )
        member_data = json.loads(resp.body)
        member_roles = [str(r) for r in member_data.get("roles", [])]
        try:
            member_perms = int(member_data.get("permissions", "0") or 0)
        except (ValueError, TypeError):
            member_perms = 0
        # Guild administrators (ADMINISTRATOR permission bit) always get admin access,
        # regardless of whether ADMIN_ROLE_ID is configured.
        if member_perms & _ADMINISTRATOR_PERM:
            role = "admin"
        elif ADMIN_ROLE_ID and str(ADMIN_ROLE_ID) in member_roles:
            role = "admin"
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            logger.warning("OAuth member fetch returned 404")
        else:
            logger.error("OAuth member fetch HTTP error %s", exc.code)
        return redirect(url_for("dashboard.login"))
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as exc:
        logger.error("OAuth member fetch failed: %s", exc)
        return redirect(url_for("dashboard.login"))

    if role is None:
        logger.warning(
            "OAuth role check: no qualifying role — "
            "member_roles=%s, admin_id=%s, permissions=%s",
            member_roles, ADMIN_ROLE_ID, member_perms,
        )
        return redirect(url_for("dashboard.login"))

    # Fetch basic user info for display
    discord_username   = ""
    discord_user_id    = ""
    discord_avatar_url = ""
    try:
        resp = discord_request(
            "https://discord.com/api/users/@me",
            headers={
                "Authorization": f"Bearer {access_token}",
                "User-Agent":    _DISCORD_USER_AGENT,
            },
            timeout=10,
        )
        user_data = json.loads(resp.body)
        discord_user_id  = str(user_data.get("id", ""))
        discord_username = user_data.get("global_name") or user_data.get("username", "")
        avatar_hash      = user_data.get("avatar") or ""
        # Discord avatar hashes are lowercase hex strings (32 chars) or
        # animated variants prefixed with 'a_'.  Validate before using.
        if (discord_user_id and avatar_hash
                and re.fullmatch(r"(?:a_)?[0-9a-f]{32}", avatar_hash)):
            discord_avatar_url = (
                f"https://cdn.discordapp.com/avatars/{discord_user_id}/{avatar_hash}.png?size=64"
            )
    except (urllib.error.URLError, json.JSONDecodeError, OSError):
        pass  # Non-critical — display info is optional

    session["mod_logged_in"]      = True
    session["mod_logged_in_at"]   = int(time.time())
    session["mod_role"]           = role
    session["discord_user_id"]    = discord_user_id
    session["discord_username"]   = discord_username
    session["discord_avatar_url"] = discord_avatar_url
    session["discord_checked_at"] = int(time.time())
    session.permanent          = True
    logger.info("OAuth login: user=%s role=%s", discord_username, role)
    return redirect(url_for("dashboard.index"))


@dashboard.route("/")
@admin_required
def index():
    db = get_db()
    try:
        total_visits   = _count(db, V)
        total_warnings = _count(db, W)
        visits_today   = _count(db, V, V.c.timestamp > manila_day_start())
        visits_week    = _count(db, V, V.c.timestamp > days_ago(7))
        warnings_week  = _count(db, W, W.c.timestamp > days_ago(7))
        recent_raw     = db.run(
            select(V.c.ign, V.c.destination, V.c.authorized, V.c.timestamp, V.c.user_id)
            .order_by(V.c.timestamp.desc()).limit(10)
        ).fetchall()
        visit_count = func.count().label("visit_count")
        top_islands_raw = db.run(
            select(V.c.destination, visit_count).group_by(V.c.destination).order_by(visit_count.desc()).limit(5)
        ).fetchall()
        top_travelers_raw = db.run(
            select(V.c.ign, visit_count).group_by(V.c.ign).order_by(visit_count.desc()).limit(5)
        ).fetchall()
        trend_raw = db.run(_visits_per_day(V.c.timestamp > days_ago(7))).fetchall()
    except Exception:
        total_visits = total_warnings = visits_today = visits_week = warnings_week = 0
        recent_raw = []
        top_islands_raw = []
        top_travelers_raw = []
        trend_raw = []
    finally:
        db.close()

    recent_user_ids = [r["user_id"] for r in recent_raw if r["user_id"]]
    recent_name_map = _resolve_discord_usernames(recent_user_ids) if recent_user_ids else {}

    recent = [
        {
            "ign":         r["ign"],
            "destination": r["destination"],
            "authorized":  bool(r["authorized"]),
            "timestamp":   _ts_to_str(r["timestamp"]),
            "user_name":   recent_name_map.get(str(r["user_id"])) if r["user_id"] else None,
        }
        for r in recent_raw
    ]

    top_islands  = [{"name": r["destination"], "count": r["visit_count"]} for r in top_islands_raw]
    top_travelers = [{"ign": r["ign"], "count": r["visit_count"]} for r in top_travelers_raw]

    # Build a complete 7-day trend (fill gaps with 0)
    trend_map = {r["day"]: r["count"] for r in trend_raw}
    today_dt  = datetime.now(timezone.utc)
    trend_labels = []
    trend_counts = []
    for offset in range(6, -1, -1):
        d = (today_dt - timedelta(days=offset)).strftime("%Y-%m-%d")
        trend_labels.append(d[-5:])  # "MM-DD"
        trend_counts.append(trend_map.get(d, 0))

    warn_rate_7d = round(warnings_week / visits_week * 100, 1) if visits_week > 0 else 0

    db2 = get_db()
    try:
        rows2        = db2.run(select(Island.__table__).order_by(Island.name)).fetchall()
        db_islands2  = _apply_live_status([_row_to_island_dict(dict(r)) for r in rows2])
    except Exception:
        db_islands2 = []
    finally:
        db2.close()

    island_count = len(db_islands2)
    status_map: dict[str, int] = {STATUS_ONLINE: 0, STATUS_REFRESHING: 0, STATUS_OFFLINE: 0}
    for isl in db_islands2:
        status_map[isl["status"]] += 1

    online_count = status_map[STATUS_ONLINE]

    return _dashboard_frontend_response(
        "dashboard/index.html",
        total_visits=total_visits,
        total_warnings=total_warnings,
        visits_today=visits_today,
        visits_week=visits_week,
        warnings_week=warnings_week,
        warn_rate_7d=warn_rate_7d,
        recent=recent,
        island_count=island_count,
        status_map=status_map,
        online_count=online_count,
        top_islands=top_islands,
        top_travelers=top_travelers,
        trend_labels=trend_labels,
        trend_counts=trend_counts,
    )


@dashboard.route("/islands")
@admin_required
def islands():
    db = get_db()
    try:
        rows       = db.run(select(Island.__table__).order_by(Island.name)).fetchall()
        db_islands = [_row_to_island_dict(dict(r)) for r in rows]
    except Exception:
        db_islands = []
    finally:
        db.close()

    merged = _apply_live_status(_merge_dashboard_fs_islands(db_islands))
    return _dashboard_frontend_response("dashboard/islands.html", islands=merged)


@dashboard.route("/islands/<name>", methods=["GET", "POST"])
@admin_required
def island_detail(name):
    island_id = name.lower()
    upper     = name.upper()

    db = get_db()
    try:
        row  = db.run(select(Island.__table__).where(Island.id == island_id)).fetchone()
        meta = _row_to_island_dict(dict(row)) if row else None
    finally:
        db.close()

    fs_meta = _find_island_filesystem_meta(island_id, upper)
    fs_path = fs_meta["fs_path"]
    fs_type = fs_meta["fs_type"]

    if request.method == "POST":
        isl_type         = request.form.get("type", "").strip()
        isl_seasonal     = request.form.get("seasonal", "").strip()
        isl_desc         = request.form.get("description", "").strip()
        isl_cat          = request.form.get("cat", "public")
        isl_theme        = request.form.get("theme", "teal")
        # required_roles comes as a JSON array from the hidden input
        roles_raw = request.form.get("required_roles_json", "") or "[]"
        try:
            isl_required_roles = json.loads(roles_raw) if roles_raw.startswith("[") else []
            # Only keep string role IDs to avoid injecting arbitrary data
            isl_required_roles = [str(r) for r in isl_required_roles if str(r).isdigit()]
        except (ValueError, TypeError):
            isl_required_roles = []
        # items come as a JSON array from the hidden input
        items_raw = request.form.get("items_json", "") or request.form.get("items", "")
        try:
            items_list = json.loads(items_raw) if items_raw.startswith("[") else [
                i.strip() for i in items_raw.split(",") if i.strip()
            ]
        except (ValueError, TypeError):
            items_list = []

        errors = []
        if isl_cat    not in ALLOWED_CATEGORIES: errors.append("Invalid category.")
        if isl_theme  not in ALLOWED_THEMES:     errors.append("Invalid theme.")

        if errors:
            for e in errors:
                _dashboard_notice(e, "error")
        else:
            db2 = get_db()
            try:
                # We do NOT include `required_roles` in the DO UPDATE SET clause
                # so that we do not overwrite the background sync performed by the bot.
                # It is included in INSERT so that new records get the default '[]'.
                db2.run(upsert(Island, {
                    "id": island_id, "name": upper,
                    "display_name": meta.get("display_name") if meta else None,
                    "is_visible": int(bool(meta.get("is_visible", True) if meta else True)),
                    "type": isl_type, "items": json.dumps(items_list),
                    "theme": isl_theme, "cat": isl_cat, "description": isl_desc, "seasonal": isl_seasonal,
                    "map_url": meta["map_url"] if meta else None,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "required_roles": json.dumps(isl_required_roles),
                }, key=["id"], update=["name", "type", "items", "theme", "cat", "description",
                                       "seasonal", "updated_at"]))
                db2.commit()
            finally:
                db2.close()

            _dashboard_notice(f'Island "{upper}" saved successfully.', "success")
            return redirect(url_for("dashboard.islands"))

    island = meta or {
        "id": island_id, "name": upper, "type": "", "items": [],
        "theme": "teal", "cat": "public", "description": "", "seasonal": "",
        "map_url": None, "updated_at": None, "required_roles": [],
    }
    _apply_live_status([island])
    island["fs_path"]     = fs_path
    island["fs_type"]     = fs_type
    island["fs_dodo"]     = _read_file(fs_path, "Dodo.txt")     if fs_path else None
    island["fs_visitors"] = _parse_visitor_value(_read_file(fs_path, "Visitors.txt")) if fs_path else None
    island["items_text"]  = ", ".join(island["items"]) if isinstance(island.get("items"), list) else ""

    r2_configured = bool(Config.R2_ACCOUNT_ID and Config.R2_ACCESS_KEY_ID and Config.R2_SECRET_ACCESS_KEY)

    return _dashboard_frontend_response(
        "dashboard/island_detail.html",
        island=island,
        allowed_categories=ALLOWED_CATEGORIES,
        allowed_themes=ALLOWED_THEMES,
        r2_configured=r2_configured,
        sparkline_7d=_island_sparkline_7d(upper),
    )


_ALLOWED_SORT_COLS = {"ign", "destination", "timestamp"}

@dashboard.route("/logs")
@admin_required
def logs():
    page              = request.args.get("page", 1, type=int)
    per_page          = 25
    island_filter     = request.args.get("island", "").strip()
    authorized_filter = request.args.get("authorized", "")
    category_filter   = request.args.get("category", "")
    sort_by           = request.args.get("sort_by", "timestamp")
    sort_order        = request.args.get("sort_order", "desc")
    log_type          = request.args.get("type", "flights")
    ign_filter        = request.args.get("ign", "").strip()
    _ALLOWED_ACTION_TYPES = {"WARN", "KICK", "BAN", "DISMISS", "NOTE", "ADMIT"}
    action_type_filter = request.args.get("action_type", "").strip().upper()
    if action_type_filter not in _ALLOWED_ACTION_TYPES:
        action_type_filter = ""

    # Sanitise sort params
    if sort_by not in _ALLOWED_SORT_COLS:
        sort_by = "timestamp"
    sort_order = "asc" if sort_order == "asc" else "desc"

    db = get_db()
    try:
        # Fetch island list for dropdown (used in flights filter UI)
        island_names = [
            r[0] for r in db.run(select(Island.name).order_by(Island.name)).fetchall()
        ]

        if log_type == "warnings":
            conditions = []
            if ign_filter:
                conditions.append(func.lower(V.c.ign).contains(ign_filter.lower(), autoescape=True))
            if action_type_filter:
                conditions.append(func.upper(W.c.action_type) == action_type_filter)
            joined = W.outerjoin(V, W.c.visit_id == V.c.id)
            total = db.run(select(func.count()).select_from(joined).where(*conditions)).fetchone()[0]
            rows = db.run(
                select(W, V.c.ign, V.c.destination).select_from(joined).where(*conditions)
                .order_by(W.c.timestamp.desc()).limit(per_page).offset((page - 1) * per_page)
            ).fetchall()
            name_map = _resolve_discord_usernames(
                [r["user_id"] for r in rows if r["user_id"]] + [r["mod_id"] for r in rows if r["mod_id"]]
            )
            entries = [
                {
                    "user_id":     r["user_id"],
                    "user_name":   name_map.get(str(r["user_id"]), str(r["user_id"])) if r["user_id"] else "—",
                    "reason":      r["reason"],
                    "mod_id":      r["mod_id"],
                    "mod_name":    name_map.get(str(r["mod_id"]), str(r["mod_id"])) if r["mod_id"] else "—",
                    "timestamp":   _ts_to_str(r["timestamp"]),
                    "ign":         r["ign"],
                    "destination": r["destination"],
                    "action_type": r["action_type"],
                }
                for r in rows
            ]
        else:
            conditions = []
            use_island_join = bool(category_filter in ("public", "member"))

            if island_filter:
                conditions.append(func.lower(V.c.destination) == island_filter.lower())
            if ign_filter:
                conditions.append(func.lower(V.c.ign).contains(ign_filter.lower(), autoescape=True))
            if authorized_filter in ("0", "1"):
                conditions.append(V.c.authorized == int(authorized_filter))

            source = V
            if use_island_join:
                I = Island.__table__
                source = V.join(I, func.lower(V.c.destination) == I.c.id)
                conditions.append(I.c.cat == category_filter)
            order_col = V.c[sort_by]  # sort_by is one of _ALLOWED_SORT_COLS
            total = db.run(select(func.count()).select_from(source).where(*conditions)).fetchone()[0]
            rows = db.run(
                select(V).select_from(source).where(*conditions)
                .order_by(order_col.asc() if sort_order == "asc" else order_col.desc())
                .limit(per_page).offset((page - 1) * per_page)
            ).fetchall()

            entries = [
                {
                    "id":            r["id"],
                    "ign":           r["ign"],
                    "origin_island": r["origin_island"],
                    "destination":   r["destination"],
                    "authorized":    bool(r["authorized"]),
                    "timestamp":     _ts_to_str(r["timestamp"]),
                    "user_id":       r["user_id"],
                }
                for r in rows
            ]
            flight_name_map = _resolve_discord_usernames([r["user_id"] for r in rows if r["user_id"]])
            for e in entries:
                e["user_name"] = flight_name_map.get(str(e["user_id"])) if e["user_id"] else None
    except Exception:
        total, entries, island_names = 0, [], []
    finally:
        db.close()

    return _dashboard_frontend_response(
        "dashboard/logs.html",
        entries=entries,
        page=page,
        per_page=per_page,
        total=total,
        total_pages=max(1, (total + per_page - 1) // per_page),
        island_filter=island_filter,
        authorized_filter=authorized_filter,
        category_filter=category_filter,
        sort_by=sort_by,
        sort_order=sort_order,
        log_type=log_type,
        island_names=island_names,
        ign_filter=ign_filter,
        action_type_filter=action_type_filter,
    )


@dashboard.route("/status")
@admin_required
def island_status():
    """Dedicated Island Status Breakdown page."""
    db = get_db()
    try:
        rows = db.run(select(Island.__table__).order_by(Island.name)).fetchall()
        db_islands = _apply_live_status(_merge_dashboard_fs_islands([_row_to_island_dict(dict(r)) for r in rows]))
    except Exception:
        db_islands = []
    finally:
        db.close()

    island_count = len(db_islands)

    online_count    = 0
    refreshing_count = 0
    offline_count   = 0
    grouped: dict[str, list] = {STATUS_ONLINE: [], STATUS_REFRESHING: [], STATUS_OFFLINE: []}
    for isl in db_islands:
        s = isl["status"]
        grouped[s].append(isl)
        if s == STATUS_ONLINE:
            online_count += 1
        elif s == STATUS_REFRESHING:
            refreshing_count += 1
        else:
            offline_count += 1

    def _pct(count):
        return round(count * 100 / island_count) if island_count else 0

    online_pct     = _pct(online_count)
    refreshing_pct = _pct(refreshing_count)
    off_pct        = _pct(offline_count)

    return _dashboard_frontend_response(
        "dashboard/status.html",
        island_count=island_count,
        online_count=online_count,
        refreshing_count=refreshing_count,
        offline_count=offline_count,
        online_pct=online_pct,
        refreshing_pct=refreshing_pct,
        off_pct=off_pct,
        grouped=grouped,
    )


@dashboard.route("/analytics")
@admin_required
def analytics():
    # ── Island-type filter (free / sub / all) ──────────────────────────────
    island_type_filter = request.args.get("island_type", "").lower()
    if island_type_filter not in ("free", "sub"):
        island_type_filter = ""

    # island_visits condition for the chosen island type (none for all)
    it = [V.c.island_type == island_type_filter] if island_type_filter else []

    db = get_db()
    try:
        visit_count = func.count().label("visit_count")
        count = func.count().label("count")
        top_islands = [
            dict(r) for r in db.run(
                select(V.c.destination, visit_count).where(*it)
                .group_by(V.c.destination).order_by(visit_count.desc()).limit(10)
            ).fetchall()
        ]
        top_travelers = [
            dict(r) for r in db.run(
                select(V.c.ign, visit_count).where(*it).group_by(V.c.ign).order_by(visit_count.desc()).limit(10)
            ).fetchall()
        ]
        visits_by_day = [dict(r) for r in db.run(_visits_per_day(V.c.timestamp > days_ago(7), *it)).fetchall()]
        visits_by_day_30 = [dict(r) for r in db.run(_visits_per_day(V.c.timestamp > days_ago(30), *it)).fetchall()]
        hour = local_hour(V.c.timestamp).label("hour")
        visits_by_hour = [
            dict(r) for r in db.run(select(hour, count).where(*it).group_by(hour).order_by(hour)).fetchall()
        ]
        auth_raw = db.run(select(V.c.authorized, count).where(*it).group_by(V.c.authorized)).fetchall()
        # Visits by island category (public vs member/VIP)
        I = Island.__table__
        cat_raw = db.run(
            select(I.c.cat, visit_count).select_from(V.join(I, func.lower(V.c.destination) == I.c.id))
            .where(*it).group_by(I.c.cat)
        ).fetchall()
        # Top users per action type (WARN, KICK, BAN, NOTE)
        _VALID_COUNT_KEYS = {"warn_count", "kick_count", "ban_count", "note_count"}
        warnings_of_type = W.join(V, W.c.visit_id == V.c.id) if island_type_filter else W

        def _top_by_action(action: str, count_key: str) -> list:
            if count_key not in _VALID_COUNT_KEYS:
                raise ValueError(f"Invalid count_key: {count_key!r}")
            n = func.count().label(count_key)
            rows = db.run(
                select(W.c.user_id, n).select_from(warnings_of_type)
                .where(W.c.user_id.is_not(None), func.upper(W.c.action_type) == action, *it)
                .group_by(W.c.user_id).order_by(n.desc()).limit(10)
            ).fetchall()
            return [dict(r) for r in rows]

        top_warned  = _top_by_action("WARN",    "warn_count")
        top_kicked  = _top_by_action("KICK",    "kick_count")
        top_banned  = _top_by_action("BAN",     "ban_count")
        top_noted   = _top_by_action("NOTE",    "note_count")

        all_action_user_ids = (
            [r["user_id"] for r in top_warned]
            + [r["user_id"] for r in top_kicked]
            + [r["user_id"] for r in top_banned]
            + [r["user_id"] for r in top_noted]
        )
        action_name_map = _resolve_discord_usernames(all_action_user_ids)
        for collection in (top_warned, top_kicked, top_banned, top_noted):
            for row in collection:
                row["user_name"] = action_name_map.get(str(row["user_id"]), str(row["user_id"]))
        # Quick summary stats
        visits_today = _count(db, V, V.c.timestamp > manila_day_start(), *it)
        visits_week = _count(db, V, V.c.timestamp > days_ago(7), *it)
        warnings_week = _count(db, warnings_of_type, W.c.timestamp > days_ago(7), *it)
        # Day-of-week breakdown (0=Sunday … 6=Saturday)
        dow = local_weekday(V.c.timestamp).label("dow")
        dow_raw = [dict(r) for r in db.run(select(dow, count).where(*it).group_by(dow).order_by(dow)).fetchall()]
        # New vs returning travelers (7d and 30d)
        new_7d = _new_travelers(db, days_ago(7), it)
        total_unique_7d = _distinct_count(db, V.c.ign, V.c.timestamp > days_ago(7), *it)
        new_30d = _new_travelers(db, days_ago(30), it)
        total_unique_30d = _distinct_count(db, V.c.ign, V.c.timestamp > days_ago(30), *it)
        # All-time unique travelers and islands
        total_unique_travelers = _distinct_count(db, V.c.ign, *it)
        total_unique_islands = _distinct_count(db, V.c.destination, *it)
        # Visits in the previous week (7–14 days ago) for week-over-week delta
        visits_prev_week = _count(db, V, V.c.timestamp > days_ago(14), V.c.timestamp <= days_ago(7), *it)
        # Warnings issued today
        warnings_today = _count(db, warnings_of_type, W.c.timestamp > manila_day_start(), *it)
        # Peak hour (hour with the most visits all-time, in UTC+8)
        cnt = func.count().label("cnt")
        peak_hour_row = db.run(select(hour, cnt).where(*it).group_by(hour).order_by(cnt.desc()).limit(1)).fetchone()
        peak_hour = peak_hour_row["hour"] if peak_hour_row else None
        # Average visits per day over the last 30 days
        avg_visits_30d = round(_count(db, V, V.c.timestamp > days_ago(30), *it) / 30, 1)
    except Exception:
        top_islands = top_travelers = visits_by_day = visits_by_day_30 = []
        visits_by_hour = []
        auth_raw = []
        cat_raw = []
        top_warned = []
        top_kicked = []
        top_banned = []
        top_noted = []
        visits_today = visits_week = warnings_week = 0
        dow_raw = []
        new_7d = total_unique_7d = new_30d = total_unique_30d = 0
        total_unique_travelers = total_unique_islands = 0
        visits_prev_week = warnings_today = 0
        peak_hour = None
        avg_visits_30d = 0.0
    finally:
        db.close()

    auth_map   = {r["authorized"]: r["count"] for r in auth_raw}
    auth_stats = {"authorized": auth_map.get(1, 0), "unauthorized": auth_map.get(0, 0)}
    cat_map    = {r["cat"]: r["visit_count"] for r in cat_raw}
    cat_stats  = {"public": cat_map.get("public", 0), "member": cat_map.get("member", 0)}

    # Build full 24-hour array (fill missing hours with 0)
    hour_map = {r["hour"]: r["count"] for r in visits_by_hour}
    visits_by_hour_full = [{"hour": h, "count": hour_map.get(h, 0)} for h in range(24)]

    # Build full 7-day-of-week array (fill missing days with 0)
    dow_map = {r["dow"]: r["count"] for r in dow_raw}
    visits_by_dow = [{"dow": d, "label": _DOW_LABELS[d], "count": dow_map.get(d, 0)} for d in range(7)]

    returning_7d  = max(total_unique_7d  - new_7d,  0)
    returning_30d = max(total_unique_30d - new_30d, 0)
    new_returning = {
        "new_7d":  new_7d,  "returning_7d":  returning_7d,  "total_7d":  total_unique_7d,
        "new_30d": new_30d, "returning_30d": returning_30d, "total_30d": total_unique_30d,
    }

    total_visits = auth_stats["authorized"] + auth_stats["unauthorized"]
    auth_rate_pct = round(auth_stats["authorized"] / total_visits * 100) if total_visits else None
    warn_rate_week = round(warnings_week / visits_week * 100, 1) if visits_week else 0.0

    return _dashboard_frontend_response(
        "dashboard/analytics.html",
        top_islands=top_islands,
        top_travelers=top_travelers,
        visits_by_day=visits_by_day,
        visits_by_day_30=visits_by_day_30,
        visits_by_hour=visits_by_hour_full,
        visits_by_dow=visits_by_dow,
        auth_stats=auth_stats,
        cat_stats=cat_stats,
        top_warned=top_warned,
        top_kicked=top_kicked,
        top_banned=top_banned,
        top_noted=top_noted,
        visits_today=visits_today,
        visits_week=visits_week,
        warnings_week=warnings_week,
        warnings_today=warnings_today,
        new_returning=new_returning,
        island_type_filter=island_type_filter,
        total_unique_travelers=total_unique_travelers,
        total_unique_islands=total_unique_islands,
        visits_prev_week=visits_prev_week,
        peak_hour=peak_hour,
        avg_visits_30d=avg_visits_30d,
        auth_rate_pct=auth_rate_pct,
        warn_rate_week=warn_rate_week,
    )


@dashboard.route("/database")
@admin_required
def database():
    """Admin database tools."""
    return _dashboard_frontend_response("dashboard/database.html", db_backend=get_backend())


@dashboard.route("/ops")
@admin_required
def ops():
    """Operations dashboard page."""
    return _dashboard_frontend_response("dashboard/ops.html")


@dashboard.route("/incidents")
@admin_required
def incidents():
    """Incident center page."""
    return _dashboard_frontend_response("dashboard/incidents.html")


@dashboard.route("/trust")
@admin_required
def trust():
    """User trust profile lookup page."""
    return _dashboard_frontend_response("dashboard/trust.html", initial_user_id=(request.args.get("user_id") or "").strip())


@dashboard.route("/analytics/export.csv")
@admin_required
def analytics_export_csv():
    """Export visit log data as a CSV download."""
    return _analytics_csv_response()


@dashboard.route("/api/analytics/export.csv")
@api_auth_required
def api_analytics_export_csv():
    """Export visit log data as CSV for the React dashboard."""
    return _analytics_csv_response()


def _analytics_csv_response():
    """Build a CSV export response for dashboard analytics."""
    island_type_filter = request.args.get("island_type", "").lower()
    if island_type_filter not in ("free", "sub"):
        island_type_filter = ""

    it = [V.c.island_type == island_type_filter] if island_type_filter else []

    db = get_db()
    try:
        # Limit to 10 000 rows to keep response size and memory usage reasonable.
        rows = db.run(
            select(V.c.ign, V.c.origin_island, V.c.destination, V.c.island_type, V.c.authorized,
                   local_datetime(V.c.timestamp).label("visit_time"))
            .where(*it).order_by(V.c.timestamp.desc()).limit(10000)
        ).fetchall()
    except Exception:
        rows = []
    finally:
        db.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["IGN", "Origin Island", "Destination", "Island Type", "Authorized", "Visit Time (UTC+8)"])
    for r in rows:
        writer.writerow([
            r["ign"],
            r["origin_island"],
            r["destination"],
            r["island_type"],
            "Yes" if r["authorized"] else "No",
            r["visit_time"],
        ])

    filename = f"chobot_visits{'_' + island_type_filter if island_type_filter else ''}.csv"
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ===========================================================================
# JSON CRUD API  (Bearer token OR active browser session)
# ===========================================================================

def _parse_bool(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def _parse_positive_int(value, default: int) -> int:
    try:
        return max(int(value), 1)
    except (TypeError, ValueError):
        return default


def _request_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    return request.remote_addr or ""


def _dashboard_actor() -> tuple[str | None, str | None]:
    user_id = session.get("discord_user_id")
    name = session.get("discord_username") or session.get("discord_global_name")
    bearer_user = _dashboard_bearer_user()
    if bearer_user:
        user_id = user_id or str(bearer_user.get("user_id") or bearer_user.get("id") or "")
        name = name or bearer_user.get("username") or bearer_user.get("global_name")
    return (str(user_id) if user_id else None, str(name) if name else None)


def _record_audit_event(action: str, target: str | None = None, details: dict | None = None,
                        actor: tuple[str | None, str | None] | None = None, ip: str | None = None) -> None:
    """Write an audit row. Outside a request (a background job), pass the actor and ip captured
    when the job was started."""
    db = get_db()
    try:
        actor_user_id, actor_name = actor if actor is not None else _dashboard_actor()
        db.run(insert(AE).values(
            actor_user_id=actor_user_id, actor_name=actor_name, action=action, target=target,
            details=json.dumps(details or {}, sort_keys=True, default=str),
            ip_address=ip if actor is not None else _request_ip(), created_at=int(time.time()),
        ))
        db.commit()
    except Exception as exc:
        logger.debug("Audit event insert failed: %s", exc)
    finally:
        db.close()


@dashboard.route("/api/database/maintenance", methods=["POST"])
@ops_owner_required()
def api_database_maintenance():
    """Prune volatile and stale operational rows."""
    data = request.get_json(silent=True) or {}
    warning_days = _parse_positive_int(data.get("warning_days"), 3)
    reveal_days = _parse_positive_int(data.get("reveal_days"), 30)
    audit_days = _parse_positive_int(data.get("audit_days"), 180)
    now = int(time.time())
    # Cleanup deletes rows for good: only after a backup it could be undone from
    backup = create_backup("pre_maintenance")
    if not backup.get("ok"):
        return jsonify({"ok": False, "error": f"Cleanup cancelled: the backup before it failed "
                                              f"({backup.get('error') or 'unknown error'})"}), 503
    backup_file = backup.get("file")

    deleted: dict[str, int] = {}
    db = get_db()
    try:
        from utils.db_models import CommandClaim
        cur = db.run(delete(CommandClaim))
        deleted["command_claims"] = max(cur.rowcount, 0)

        cur = db.run(delete(W).where(W.c.timestamp.is_not(None), W.c.timestamp < now - warning_days * 86400))
        deleted["expired_warnings"] = max(cur.rowcount, 0)

        cur = db.run(delete(RV).where(RV.c.created_at < now - reveal_days * 86400))
        deleted["stale_dodo_reveals"] = max(cur.rowcount, 0)

        cur = db.run(delete(AE).where(AE.c.created_at < now - audit_days * 86400))
        deleted["old_audit_events"] = max(cur.rowcount, 0)

        from utils.db_models import BroadcastNotification as BN
        cur = db.run(delete(BN).where(BN.created_at < now - audit_days * 86400))
        deleted["old_audience_notices"] = max(cur.rowcount, 0)

        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception("Database maintenance failed")
        return jsonify({"ok": False, "error": str(exc)}), 500
    finally:
        db.close()

    _record_audit_event(
        "database_maintenance",
        "database",
        {
            "deleted": deleted,
            "warning_days": warning_days,
            "reveal_days": reveal_days,
            "audit_days": audit_days,
            "backup_file": backup_file,
        },
    )
    return jsonify({"ok": True, "deleted": deleted, "backup_file": backup_file})


# ------------------------------------------------------------------ notifications

def _notice_viewer_is_owner() -> bool:
    """The dashboard secret, or the console owner's login: may send to and see "owners"."""
    if _check_bearer():
        return True
    user = _dashboard_bearer_user()
    return bool(user) and can_manage_settings(user)


@dashboard.route("/api/notifications", methods=["GET", "POST"])
@api_auth_required
def api_notifications():
    """Notices for the website bell (utils/notifications.py). Full console access only.

    GET ?audience=&before=: notices sent, newest first. "owners" ones only for the owner.
    POST {audience, title, body?, kind?, href?, expires_hours?}: send to everyone in members,
    staff, admins or owners (owners: the owner only); or {audience: "member", member, ...}
    to one member by website account or Discord ID.
    """
    from utils import notifications as N

    is_owner = _notice_viewer_is_owner()
    if request.method == "GET":
        audience = (request.args.get("audience") or "").strip()
        if audience == N.OWNERS and not is_owner:
            return jsonify({"ok": True, "items": [], "next_before": None})
        try:
            data = N.list_sent(limit=request.args.get("limit", 50, type=int),
                               before=request.args.get("before", type=int), audience=audience or None)
        except Exception as exc:
            logger.warning("Could not list notices: %s", exc)
            return jsonify({"ok": False, "error": "Couldn't read notices"}), 500
        if not is_owner:
            data["items"] = [i for i in data["items"] if i["audience"] != N.OWNERS]
        return jsonify({"ok": True, **data})

    data = request.get_json(silent=True) or {}
    audience = str(data.get("audience") or "").strip().lower()
    title = " ".join(str(data.get("title") or "").split())
    body = str(data.get("body") or "").strip()
    kind = str(data.get("kind") or "info").strip().lower()
    href_raw = str(data.get("href") or "").strip()
    href = N.clean_href(href_raw)

    if not title:
        return jsonify({"ok": False, "error": "Write a title", "field": "title"}), 400
    if len(title) > N.TITLE_MAX:
        return jsonify({"ok": False, "error": f"Keep the title under {N.TITLE_MAX} characters", "field": "title"}), 400
    if len(body) > N.BODY_MAX:
        return jsonify({"ok": False, "error": f"Keep the message under {N.BODY_MAX} characters", "field": "body"}), 400
    if kind not in N.KINDS:
        return jsonify({"ok": False, "error": f"kind must be one of {list(N.KINDS)}", "field": "kind"}), 400
    if href_raw and not href:
        return jsonify({"ok": False, "error": "The link must be a page on this site, starting with /", "field": "href"}), 400

    actor = _dashboard_actor()
    if audience == "member":
        member = str(data.get("member") or "").strip()
        if not member or len(member) > 64:
            return jsonify({"ok": False, "error": "Give the member's website account or Discord ID", "field": "member"}), 400
        from utils.member_notices import notify_member
        if not notify_member(member, title=title, body=body, ntype=kind):
            return jsonify({"ok": False, "error": "Couldn't send the notice"}), 500
        _record_audit_event("notification_send", f"user:{member}", {"audience": "member", "title": title[:80], "kind": kind})
        return jsonify({"ok": True, "audience": "member", "member": member})

    if audience not in N.AUDIENCES:
        return jsonify({"ok": False, "error": f"audience must be one of {list(N.AUDIENCES) + ['member']}", "field": "audience"}), 400
    if audience == N.OWNERS and not is_owner:
        return jsonify({"ok": False, "error": "Only the console owner can send to owners", "code": "forbidden"}), 403

    expires_at = None
    if data.get("expires_hours") not in (None, ""):
        try:
            hours = float(data.get("expires_hours"))
        except (TypeError, ValueError):
            hours = -1
        if not 0 < hours <= 24 * 60:
            return jsonify({"ok": False, "error": "Expiry must be between 1 hour and 60 days", "field": "expires_hours"}), 400
        expires_at = int(time.time() + hours * 3600)

    notice_id = N.notify_audience(audience, title, body, kind=kind, href=href, actor=actor, expires_at=expires_at)
    if not notice_id:
        return jsonify({"ok": False, "error": "Couldn't send the notice"}), 500
    _record_audit_event("notification_send", f"notice:{notice_id}", {"audience": audience, "title": title[:80], "kind": kind})
    return jsonify({"ok": True, "id": notice_id, "audience": audience}), 201


@dashboard.route("/api/notifications/<int:notice_id>", methods=["DELETE"])
@api_auth_required
def api_notification_retract(notice_id: int):
    """Take an audience notice out of everyone's bell."""
    from utils import notifications as N
    from utils.db_models import BroadcastNotification as BN

    db = get_db()
    try:
        row = db.run(select(BN.audience, BN.title).where(BN.id == notice_id)).fetchone()
    finally:
        db.close()
    if not row:
        return jsonify({"ok": False, "error": "No such notice"}), 404
    if row["audience"] == N.OWNERS and not _notice_viewer_is_owner():
        return jsonify({"ok": False, "error": "Forbidden", "code": "forbidden"}), 403
    N.retract(notice_id)
    _record_audit_event("notification_retract", f"notice:{notice_id}", {"audience": row["audience"], "title": row["title"][:80]})
    return jsonify({"ok": True})


@dashboard.route("/api/runtime-status", methods=["GET"])
@ops_owner_required()
def api_runtime_status():
    """Return authenticated operational health and integration details."""
    return jsonify(build_health_payload(
        data_manager=get_active_data_manager(),
        include_private=True,
    ))


@dashboard.route("/api/backups", methods=["GET"])
@ops_owner_required()
def api_backups():
    """Recent database backups (R2 and this machine) without exposing filesystem paths."""
    limit = min(max(request.args.get("limit", 25, type=int), 1), 100)
    return jsonify(list_backups(limit=limit))


@dashboard.route("/api/backups/<filename>", methods=["GET"])
@ops_owner_required()
def api_backup_download(filename):
    """Download a backup (fetched from R2 when this machine doesn't have it)."""
    from utils import db_backup

    safe_name = os.path.basename(filename)
    if safe_name != filename or not db_backup.valid_name(safe_name):
        return jsonify({"ok": False, "error": "Invalid backup filename"}), 400
    try:
        path = db_backup.fetch_backup(safe_name)
    except db_backup.BackupError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    _record_audit_event("backup_download", safe_name, {})
    return send_from_directory(str(path.parent), path.name, as_attachment=True)


@dashboard.route("/api/bot-log", methods=["GET"])
@ops_owner_required()
def api_bot_log():
    """ChoBot's bot.log, newest last. ?lines=500&level=WARNING&q=text; poll with
    ?after=<next_offset>&file=<file> to get only what was written since. Secrets are masked."""
    from utils import bot_log

    after = request.args.get("after", type=int)
    result = bot_log.read_log(
        Config.LOG_FILE,
        lines=request.args.get("lines", 500, type=int),
        after=after,
        file_id=request.args.get("file") or None,
        level=request.args.get("level") or None,
        query=request.args.get("q") or None,
    )
    result["name"] = os.path.basename(Config.LOG_FILE)
    resp = jsonify(result)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@dashboard.route("/api/backups", methods=["POST"])
@ops_owner_required()
def api_backup_create():
    """Back up the database now (to R2)."""
    result = create_backup("manual")
    _record_audit_event("backup_create", result.get("file") or "database",
                        {k: result.get(k) for k in ("ok", "size_bytes", "uploaded", "upload_error", "error")})
    return jsonify(result), (200 if result.get("ok") else 500)


@dashboard.route("/api/backups/<filename>/restore", methods=["POST"])
@ops_owner_required()
def api_backup_restore(filename):
    """Start replacing every table's rows with a backup's. Body {"confirm": "<filename>"}. A
    pre_restore backup is taken first, so the restore can itself be undone. Answers 202 at once."""
    from utils import db_backup

    if not db_backup.valid_name(filename):
        return jsonify({"ok": False, "error": "Invalid backup filename"}), 400
    if str((request.get_json(silent=True) or {}).get("confirm") or "").strip() != filename:
        return jsonify({"ok": False, "error": "Type the backup's file name to confirm", "code": "confirm_required"}), 400
    actor, ip = _dashboard_actor(), _request_ip()

    def record(job: dict) -> None:
        # Written after the restore, into the restored database, so the log keeps a record of it
        details = job.get("result") if job["state"] == "done" else {"ok": False, "error": job.get("error")}
        _record_audit_event("backup_restore", filename, details, actor=actor, ip=ip)
        # Minutes long: whoever started it has probably left the Ops page
        from utils.notifications import OWNERS, notify_audience
        if job["state"] == "done":
            notify_audience(OWNERS, "Database restore finished", f"Every table now holds the rows from {filename}.",
                            kind="system", href="/dashboard/ops")
        else:
            notify_audience(OWNERS, "Database restore failed",
                            f"{filename}: {str(job.get('error') or 'unknown error')[:300]}", kind="alert", href="/dashboard/ops")

    try:
        job = db_backup.start_restore(filename, on_done=record)
    except db_backup.BackupError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    # Minutes on real data: runs in the background; the page polls GET /api/backups/restore
    return jsonify({"ok": True, **job}), 202


@dashboard.route("/api/backups/restore", methods=["GET"])
@ops_owner_required()
def api_backup_restore_status():
    """The running or last restore: state idle | running | done | failed."""
    from utils import db_backup
    return jsonify(db_backup.restore_status())


@dashboard.route("/api/update", methods=["POST"])
@ops_owner_required(allow_secret=True)
def api_ota_update():
    """OTA update, like Discord /update: git pull, then restart the process if code changed.

    The Ops page owner, or DASHBOARD_SECRET. (Discord /update keeps its own allowlist.)
    Body (JSON): {"restart": false} pulls without restarting.
    """
    data = request.get_json(silent=True) or {}
    want_restart = data.get("restart", True) is not False

    update = ota_update.run_update()
    result, pip = update["pull"], update["pip"] or {}
    # Back up only when the pull brings a migration (it runs on the restart below); other updates
    # leave the database alone and the scheduled backup covers them
    backup = None
    if result.get("migrations_changed"):
        backup = create_backup("pre_update")
        if not backup.get("ok"):
            logger.warning("Pre-update backup failed: %s", backup.get("error"))
    restarting = bool(update["restart_needed"] and want_restart and ota_update.request_restart(delay_seconds=1.5))
    if restarting:
        ota_update.announce_restart()   # ChoBot's other processes (Discord bot...) load the new code too

    _record_audit_event(
        "ota_update",
        "git pull + pip install",
        {"ok": result["ok"], "updated": result["updated"], "restarting": restarting,
         "returncode": result["returncode"], "output": result["output"][:2000],
         "commits": (result.get("commits") or [])[:50],
         "pip_ok": pip.get("ok"), "pip_installed": pip.get("installed") or [],
         "pip_pending": update["pip_pending"]},
    )
    logger.info("[OTA] Website update: ok=%s updated=%s pip_installed=%d restarting=%s",
                result["ok"], result["updated"], len(pip.get("installed") or []), restarting)

    if result["returncode"] is None and result["error"] == "Another update is already running.":
        status = 409
    elif not result["ok"]:
        status = 500
    else:
        status = 200
    return jsonify({
        "ok": result["ok"],
        "updated": result["updated"],
        "restarting": restarting,
        "output": result["output"],
        "error": result["error"],
        "commits": result.get("commits") or [],
        "requirements": {
            "ok": pip.get("ok"),
            "skipped": pip.get("skipped"),
            "installed": pip.get("installed") or [],
            "output": pip.get("output") or "",
            "error": pip.get("error"),
            "retry_on_restart": update["pip_pending"],
        } if pip else None,
        "backup": (backup or {}).get("file") if (backup or {}).get("ok") else None,
        "message": (
            result["error"] if not result["ok"]
            else "Update installed. Restarting now." if restarting
            else "Update installed. Restart skipped." if update["restart_needed"]
            else "Already up to date. No restart needed."
        ),
    }), status


@dashboard.route("/api/maintenance-mode", methods=["POST"])
@ops_owner_required()
def api_maintenance_mode():
    """Update maintenance-mode switches stored in the settings table."""
    from utils.ops_status import MaintenanceError

    data = request.get_json(silent=True) or {}
    try:
        settings = update_maintenance_settings(data, actor=_dashboard_actor())
    except MaintenanceError as exc:
        return jsonify({"ok": False, "error": str(exc), "field": exc.field}), 400
    except Exception as exc:
        logger.exception("Maintenance mode update failed")
        return jsonify({"ok": False, "error": str(exc)}), 500

    _record_audit_event(
        "maintenance_mode_update",
        "settings",
        {
            "maintenance_mode": settings["maintenance_mode"],
            "disable_dodo_reveals": settings["disable_dodo_reveals"],
            "disable_refresh": settings["disable_refresh"],
            "disable_commands": settings.get("disable_commands", False),
            "island_count": len(settings.get("islands") or {}),
            "has_message": bool(settings["message"]),
            "ends_at": settings.get("ends_at"),
            "auto_end": settings.get("auto_end", False),
            "notified_members": bool(data.get("notify_members") and settings.get("notice_id")),
        },
    )
    return jsonify({"ok": True, "maintenance": settings})


# Audit actions shown as "Recent ops activity" on the Ops page
OPS_AUDIT_ACTIONS = (
    "ota_update", "ops_restart", "backup_download", "backup_create", "backup_restore",
    "database_maintenance", "maintenance_mode_update",
    "mariadb_migration_dry_run", "mariadb_migration_run",   # past runs of the removed SQLite -> MariaDB copy
    "SETTING_CREATE", "SETTING_UPDATE", "SETTING_DELETE",
)


@dashboard.route("/api/ops/overview", methods=["GET"])
@ops_owner_required()
def api_ops_overview():
    """Everything the Ops page shows on load: health, deployed version, backups, recent ops activity."""
    activity = []
    db = get_db()
    try:
        rows = db.run(
            select(AE.c.actor_name, AE.c.action, AE.c.target, AE.c.details, AE.c.created_at)
            .where(AE.c.action.in_(list(OPS_AUDIT_ACTIONS)))
            .order_by(AE.c.created_at.desc(), AE.c.id.desc()).limit(20)
        ).fetchall()
        for r in rows:
            item = dict(r)
            try:
                item["details"] = json.loads(item.get("details") or "{}")
            except (TypeError, ValueError):
                item["details"] = {}
            activity.append(item)
    except Exception as exc:
        logger.warning("Ops activity query failed: %s", exc)
    finally:
        db.close()

    return jsonify({
        "ok": True,
        "health": build_health_payload(data_manager=get_active_data_manager(), include_private=True),
        "version": ota_update.current_version(),
        "restart_supported": ota_update.restart_supported(),
        "backups": list_backups(limit=15),
        "activity": activity,
    })


@dashboard.route("/api/ops/check-updates", methods=["POST"])
@ops_owner_required()
def api_ops_check_updates():
    """git fetch and list what an update would pull. Changes no files."""
    result = ota_update.check_for_updates()
    return jsonify(result), 200 if result["ok"] else 502


@dashboard.route("/api/ops/restart", methods=["POST"])
@ops_owner_required()
def api_ops_restart():
    """Restart every service in place (no git pull). The API is down for a few seconds."""
    if not ota_update.restart_supported():
        return jsonify({"ok": False, "error": "This process can't restart itself (not started from main.py)."}), 409
    _record_audit_event("ops_restart", "process", {})
    logger.info("[OPS] Restart requested from the Ops page")
    ota_update.request_restart(delay_seconds=1.5)
    ota_update.announce_restart()   # every ChoBot process, not only the one serving the API
    return jsonify({"ok": True, "message": "Restarting now. The console reconnects in a few seconds."})


@dashboard.route("/api/audit-events", methods=["GET"])
@api_auth_required
def api_audit_events():
    """Dashboard/system audit entries, newest first (admins only: rows name every admin action).

    Filters: action (exact), actor (name or Discord id), q (target or details text),
    before (id cursor for the next page). IP addresses are only returned to the console owner.
    """
    user = _audit_viewer()
    if user is False:
        return jsonify({"ok": False, "error": "Forbidden: admins only", "code": "forbidden"}), 403
    show_ip = user is None or can_manage_settings(user)

    limit = min(max(request.args.get("limit", 50, type=int), 1), 200)
    action = (request.args.get("action") or "").strip()
    actor = (request.args.get("actor") or "").strip()
    q = (request.args.get("q") or "").strip()
    before = request.args.get("before", type=int)

    clauses = []
    if action:
        clauses.append(AE.c.action == action)
    if actor:
        clauses.append(or_(AE.c.actor_user_id == actor,
                           func.lower(AE.c.actor_name).contains(actor.lower(), autoescape=True)))
    if q:
        clauses.append(or_(func.lower(AE.c.target).contains(q.lower(), autoescape=True),
                           func.lower(AE.c.details).contains(q.lower(), autoescape=True)))
    if before:
        clauses.append(AE.c.id < before)

    db = get_db()
    try:
        rows = db.run(select(AE).where(*clauses).order_by(AE.c.id.desc()).limit(limit + 1)).fetchall()
        n = func.count().label("n")
        actions = db.run(select(AE.c.action, n).group_by(AE.c.action).order_by(n.desc()).limit(200)).fetchall()
    except Exception as exc:
        logger.warning("Audit log query failed: %s", exc)
        return jsonify({"ok": False, "error": "Couldn't read the audit log", "entries": []}), 500
    finally:
        db.close()

    has_more = len(rows) > limit
    entries = []
    for row in rows[:limit]:
        item = dict(row)
        try:
            item["details"] = json.loads(item.get("details") or "{}")
        except (TypeError, ValueError):
            item["details"] = {"text": item.get("details")}
        if not show_ip:
            item.pop("ip_address", None)
        item["created_at"] = int(item.get("created_at") or 0)
        entries.append(item)

    return jsonify({
        "ok": True,
        "entries": entries,
        "next_before": entries[-1]["id"] if has_more and entries else None,
        "actions": [{"action": r["action"], "count": int(r["n"])} for r in actions],
    })


def _audit_viewer():
    """None for the dashboard secret / legacy admin session, the user dict for an admin
    login, False for anyone else (full-access non-admins included)."""
    if _check_bearer():
        return None
    if _check_session() and _get_session_role() == "admin":
        return None
    user = _dashboard_bearer_user()
    if user and user.get("is_admin"):
        return user
    return False


@dashboard.route("/api/incidents", methods=["GET", "POST", "PATCH"])
@api_auth_required
def api_incidents():
    """Return incident-center moderation queues and alert levels."""
    if request.method == "GET":
        limit = min(max(request.args.get("limit", 25, type=int), 1), 100)
        payload = _recent_incident_payload(limit=limit)
        status = 200 if payload.get("ok") else 500
        return jsonify(payload), status

    data = request.get_json(silent=True) or {}
    source_kind = str(data.get("kind") or data.get("source_kind") or "").strip()
    source_id = str(data.get("source_id") or "").strip()
    title = str(data.get("title") or "").strip()[:240]
    status_value = str(data.get("status") or ("open" if request.method == "POST" else "")).strip().lower()
    severity = str(data.get("severity") or "attention").strip().lower()
    assigned_to = str(data.get("assigned_to") or "").strip()[:80]
    note = str(data.get("note") or "").strip()[:1000]
    allowed_statuses = {"open", "investigating", "watching", "resolved", "dismissed"}
    allowed_severities = {"critical", "warning", "attention", "info"}

    if not source_kind or not source_id:
        return jsonify({"ok": False, "error": "kind/source_kind and source_id are required"}), 400
    if status_value and status_value not in allowed_statuses:
        return jsonify({"ok": False, "error": f"status must be one of {sorted(allowed_statuses)}"}), 400
    if severity not in allowed_severities:
        return jsonify({"ok": False, "error": f"severity must be one of {sorted(allowed_severities)}"}), 400

    actor_user_id, _actor_name = _dashboard_actor()
    now = int(time.time())
    db = get_db()
    try:
        if request.method == "POST":
            if not title:
                title = f"{source_kind.replace('_', ' ').title()} {source_id}"
            db.run(upsert(IncidentWorkflow, {
                "source_kind": source_kind, "source_id": source_id, "title": title, "status": status_value,
                "severity": severity, "assigned_to": assigned_to, "note": note,
                "actor_user_id": actor_user_id, "created_at": now, "updated_at": now,
            }, key=["source_kind", "source_id"], update=["title", "status", "severity", "assigned_to", "note",
                                                         "actor_user_id", "updated_at"]))
        else:
            this = and_(IW.c.source_kind == source_kind, IW.c.source_id == source_id)
            row = db.run(select(IW).where(this)).fetchone()
            if not row:
                title = title or f"{source_kind.replace('_', ' ').title()} {source_id}"
                db.run(insert(IW).values(
                    source_kind=source_kind, source_id=source_id, title=title, status=status_value or "open",
                    severity=severity, assigned_to=assigned_to, note=note, actor_user_id=actor_user_id,
                    created_at=now, updated_at=now,
                ))
            else:
                # PATCH only touches the fields it was sent: "resolve" must not wipe the
                # assignee, note or severity someone set earlier.
                values = {"actor_user_id": actor_user_id, "updated_at": now}
                if status_value:
                    values["status"] = status_value
                for key, value in (("severity", severity), ("assigned_to", assigned_to), ("note", note)):
                    if key in data:
                        values[key] = value
                db.run(update(IW).where(this).values(**values))
        db.commit()
        row = db.run(select(IW).where(IW.c.source_kind == source_kind, IW.c.source_id == source_id)).fetchone()
    except Exception as exc:
        db.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 500
    finally:
        db.close()

    _record_audit_event(
        "incident_workflow_update",
        f"{source_kind}:{source_id}",
        {"status": status_value, "severity": severity, "assigned": bool(assigned_to), "has_note": bool(note)},
    )
    return jsonify({"ok": True, "incident": dict(row) if row else None})


@dashboard.route("/api/command-analytics", methods=["GET"])
@api_auth_required
def api_command_analytics():
    """Return command/search analytics for dashboard reporting."""
    days = min(max(request.args.get("days", 30, type=int), 1), 365)
    limit = min(max(request.args.get("limit", 15, type=int), 1), 100)
    payload = _command_analytics_payload(days=days, limit=limit)
    status = 200 if payload.get("ok") else 500
    return jsonify(payload), status


@dashboard.route("/api/search-aliases", methods=["GET", "POST"])
@api_auth_required
def api_search_aliases():
    """List or upsert typo/synonym aliases for item and villager search."""
    db = get_db()
    try:
        if request.method == "GET":
            SA = SearchAlias
            rows = db.run(select(SA.alias, SA.target, SA.kind, SA.created_by, SA.created_at)
                          .order_by(SA.kind, SA.alias)).fetchall()
            return jsonify({"ok": True, "items": [dict(row) for row in rows]})

        data = request.get_json(silent=True) or {}
        alias = re.sub(r"\s+", " ", str(data.get("alias") or "").lower()).strip()
        target = re.sub(r"\s+", " ", str(data.get("target") or "").lower()).strip()
        kind = (data.get("kind") or "item").strip().lower()
        if kind not in {"item", "villager"}:
            return jsonify({"ok": False, "error": "kind must be item or villager"}), 400
        if not alias or not target:
            return jsonify({"ok": False, "error": "alias and target are required"}), 400
        now = int(time.time())
        db.run(upsert(SearchAlias, {"alias": alias, "target": target, "kind": kind,
                                    "created_by": session.get("discord_user_id") or "", "created_at": now},
                      key=["alias", "kind"]))
        db.commit()
    except Exception as exc:
        db.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 500
    finally:
        db.close()

    _record_audit_event("search_alias_upsert", alias, {"target": target, "kind": kind})
    return jsonify({"ok": True, "alias": alias, "target": target, "kind": kind})


def _send_dodo_queue_dm(user_id: str, island_name: str):
    from utils.ban_identifiers import notify_account

    def notify_on_site():
        notify_account(
            user_id, f"It's your turn for {island_name}",
            "You have been called from the Dodo queue. Open the island page to reveal your Dodo code now.",
        )

    token = str(Config.DISCORD_TOKEN or "").strip()
    if not str(user_id or "").isdigit() or not token:
        # Website account (Patreon/Twitch login) or no bot: there is no one to DM
        notify_on_site()
        return
    try:
        auth = token if token.lower().startswith("bot ") else f"Bot {token}"
        headers = {"Authorization": auth, "Content-Type": "application/json", "User-Agent": _DISCORD_USER_AGENT}
        
        resp = discord_request(
            "https://discord.com/api/v10/users/@me/channels",
            method="POST",
            headers=headers,
            data=json.dumps({"recipient_id": user_id}).encode("utf-8"),
            timeout=5,
        )
        ch_id = json.loads(resp.body).get("id")
        if not ch_id:
            notify_on_site()
            return

        discord_request(
            f"https://discord.com/api/v10/channels/{ch_id}/messages",
            method="POST",
            headers=headers,
            data=json.dumps({
                "content": f"✈️ **It's your turn!** You have been called for **{island_name}**. Please check the dashboard to reveal your Dodo code now."
            }).encode("utf-8"),
            timeout=5,
        )
    except Exception as e:
        logger.warning("Failed to send queue DM to %s: %s", user_id, e)
        # DMs closed, or the member left the server: they still need to know
        notify_on_site()


@dashboard.route("/api/dodo-queue", methods=["GET", "PATCH"])
@api_auth_required
def api_dodo_queue():
    """List and moderate Dodo queue entries."""
    db = get_db()
    try:
        if request.method == "GET":
            status_filter = (request.args.get("status") or "waiting,called,investigating").strip()
            statuses = [item.strip() for item in status_filter.split(",") if item.strip()]
            if not statuses:
                statuses = ["waiting", "called", "investigating"]
            rows = db.run(select(DQ).where(DQ.c.status.in_(list(statuses)))
                          .order_by(DQ.c.created_at.asc()).limit(100)).fetchall()
            return jsonify({"ok": True, "items": [dict(row) for row in rows]})

        data = request.get_json(silent=True) or {}
        entry_id = int(data.get("id") or 0)
        status = (data.get("status") or "").strip().lower()
        note = (data.get("note") or "").strip()[:500]
        if not entry_id or status not in {"waiting", "called", "done", "cancelled", "investigating"}:
            return jsonify({"ok": False, "error": "id and valid status are required"}), 400
            
        row = db.run(select(DQ).where(DQ.c.id == entry_id)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "entry not found"}), 404
        prev_status = row.get("status")

        cur = db.run(update(DQ).where(DQ.c.id == entry_id).values(status=status, note=note,
                                                                 updated_at=int(time.time())))
        db.commit()
        
        if status == "called" and prev_status != "called":
            uid = str(row.get("user_id") or "")
            iname = str(row.get("island_name") or "")
            if uid and iname:
                threading.Thread(
                    target=_send_dodo_queue_dm,
                    args=(uid, iname),
                    daemon=True,
                ).start()
    except Exception as exc:
        db.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 500
    finally:
        db.close()

    _record_audit_event("dodo_queue_update", str(entry_id), {"status": status, "note": bool(note)})
    return jsonify({"ok": True, "updated": max(cur.rowcount, 0)})


@dashboard.route("/api/access-simulator", methods=["POST"])
@api_auth_required
def api_access_simulator():
    """Alias for the role/access simulator with audit logging."""
    response = api_island_test_access()
    _record_audit_event("access_simulator_run", None, {"payload_keys": sorted((request.get_json(silent=True) or {}).keys())})
    return response


@dashboard.route("/api/status-summary", methods=["GET"])
@api_auth_required
def api_status_summary():
    """Return live island status counts and per-island effective statuses."""
    db = get_db()
    try:
        rows       = db.run(select(Island.__table__).order_by(Island.name)).fetchall()
        db_islands = _apply_live_status(_merge_dashboard_fs_islands([_row_to_island_dict(dict(r)) for r in rows]))
    except Exception:
        db_islands = []
    finally:
        db.close()

    island_count     = len(db_islands)
    online_count     = 0
    refreshing_count = 0
    offline_count    = 0
    islands_out      = []
    access_problem_count = 0

    for isl in db_islands:
        s = isl["status"]
        access_status = _island_access_status(isl)
        if access_status["warnings"]:
            access_problem_count += 1
        islands_out.append({
            "id": isl.get("id", ""),
            "name": isl.get("name", ""),
            "status": s,
            "access_source": access_status["access_source"],
            "role_count": access_status["role_count"],
            "access_warnings": access_status["warnings"],
        })
        if s == STATUS_ONLINE:
            online_count += 1
        elif s == STATUS_REFRESHING:
            refreshing_count += 1
        else:
            offline_count += 1

    def _pct(count):
        return round(count * 100 / island_count) if island_count else 0

    return jsonify({
        "island_count":     island_count,
        "online_count":     online_count,
        "refreshing_count": refreshing_count,
        "offline_count":    offline_count,
        "online_pct":       _pct(online_count),
        "refreshing_pct":   _pct(refreshing_count),
        "off_pct":          _pct(offline_count),
        "access_problem_count": access_problem_count,
        "islands":          islands_out,
    })


@dashboard.route("/api/island-health", methods=["GET"])
@api_auth_required
def api_island_health():
    """Per-island health from live SysBot telemetry: what a moderator should look at, worst first.

    Built from the same island list as /api/islands. Each warning is {code, tone, label}:
    tone "bad" = the island isn't serving people, "warn" = degraded or misconfigured.
    An island with a member-facing notice is intentionally offline and isn't flagged for it.
    `stale_minutes` (default 3) is how long telemetry may go without an update.
    """
    stale_minutes = min(max(request.args.get("stale_minutes", 3, type=int), 1), 1440)
    islands, telemetry = _dashboard_islands_with_telemetry()
    now = time.time()
    items = []
    for isl in islands:
        live = telemetry.get(isl["id"]) or {}
        warnings = _island_health_warnings(isl, live, now=now, stale_seconds=stale_minutes * 60)
        tone = "bad" if any(w["tone"] == "bad" for w in warnings) else ("warn" if warnings else "ok")
        items.append({
            "id": isl["id"],
            "name": isl["name"],
            "display_name": isl.get("display_name"),
            "cat": isl.get("cat"),
            "is_visible": isl.get("is_visible", True),
            "status": isl.get("status"),
            "has_notice": bool(isl.get("notice")),
            "visitors": isl.get("visitors") or 0,
            "queue_count": int(live.get("queue_count") or 0),
            "latency_ms": isl.get("latency_ms"),
            "consecutive_errors": int(live.get("consecutive_errors") or 0),
            "discord_bot_online": isl.get("discord_bot_online"),
            "last_updated": isl.get("last_updated"),
            "tone": tone,
            "ok": not warnings,
            "warnings": warnings,
        })

    rank = {"bad": 0, "warn": 1, "ok": 2}
    items.sort(key=lambda i: (rank[i["tone"]], str(i.get("display_name") or i["name"]).lower()))
    visible = [i for i in items if i["is_visible"] is not False]
    return jsonify({
        "ok": True,
        "stale_minutes": stale_minutes,
        "problem_count": sum(1 for i in visible if i["warnings"]),
        "bad_count": sum(1 for i in visible if i["tone"] == "bad"),
        "islands": items,
    })


HEALTH_LATENCY_WARN_MS = 1500
HEALTH_QUEUE_WARN = 8
_ACCESS_WARNING_LABELS = {
    "missing_channel_id": "No Discord channel",
    "no_view_roles": "No roles can see it",
    "using_database_fallback": "Roles not synced",
}


def _island_health_warnings(isl: dict, live: dict, *, now: float, stale_seconds: int) -> list[dict]:
    """Health warnings for one dashboard island dict and its raw telemetry entry."""
    out: list[dict] = []

    def add(code: str, tone: str, label: str) -> None:
        out.append({"code": code, "tone": tone, "label": label})

    status = str(isl.get("status") or "").upper()
    has_notice = bool(isl.get("notice"))
    if status == "OFFLINE":
        if not has_notice:
            add("offline", "bad", "Offline")
    else:
        if int(live.get("consecutive_errors") or 0) > 2:
            add("connection_errors", "bad", f"{int(live['consecutive_errors'])} failed polls")
        if status == "ONLINE" and not isl.get("dodo_code") and isl.get("cat") != "order":
            add("no_dodo", "warn", "No Dodo code")
        latency = isl.get("latency_ms")
        if latency is not None and latency >= HEALTH_LATENCY_WARN_MS:
            add("high_latency", "warn", f"Slow ({int(latency)} ms)")
        queue = int(live.get("queue_count") or 0)
        if queue >= HEALTH_QUEUE_WARN:
            add("long_queue", "warn", f"{queue} in queue")
        if isl.get("discord_bot_online") is False:
            add("bot_offline", "warn", "Discord bot offline")

    last = isl.get("last_updated")
    if last and now - float(last) > stale_seconds:
        add("stale_telemetry", "warn", f"No telemetry for {int((now - float(last)) // 60)}m")

    if isl.get("cat") == "member":
        with contextlib.suppress(Exception):
            for code in _island_access_status(isl)["warnings"]:
                add(code, "warn", _ACCESS_WARNING_LABELS.get(code, code.replace("_", " ")))
    return out


@dashboard.route("/api/user-trust-profile", methods=["GET"])
@api_auth_required
def api_user_trust_profile():
    """Return a compact moderation/trust profile for a Discord user."""
    user_id = (request.args.get("user_id") or "").strip()
    guild_id = (request.args.get("guild_id") or str(Config.GUILD_ID or "")).strip()
    if not user_id:
        return jsonify({"ok": False, "error": "user_id is required"}), 400

    db = get_db()
    try:
        def of_member(table):
            conds = [table.c.user_id == user_id]
            if guild_id:
                conds.append(table.c.guild_id == guild_id)
            return and_(*conds)

        def count_if(cond):
            return func.sum(case((cond, 1), else_=0))

        visit_summary = db.run(
            select(func.count().label("total_visits"),
                   count_if(V.c.authorized == 1).label("authorized_visits"),
                   count_if(V.c.authorized == 0).label("unauthorized_visits"),
                   func.max(V.c.timestamp).label("last_visit_at")).where(of_member(V))
        ).fetchone()
        action = func.upper(W.c.action_type)
        warning_summary = db.run(
            select(func.count().label("total_actions"), count_if(action == "WARN").label("warnings"),
                   count_if(action == "KICK").label("kicks"), count_if(action == "BAN").label("bans"),
                   func.max(W.c.timestamp).label("last_action_at")).where(of_member(W))
        ).fetchone()
        recent_visits = db.run(
            select(V.c.ign, V.c.destination, V.c.authorized, V.c.timestamp).where(of_member(V))
            .order_by(V.c.timestamp.desc()).limit(10)
        ).fetchall()
        recent_actions = db.run(
            select(W.c.action_type, W.c.reason, W.c.mod_id, W.c.timestamp).where(of_member(W))
            .order_by(W.c.timestamp.desc()).limit(10)
        ).fetchall()
        dodo_reveals = _optional_rows(
            db,
            select(RV.c.island_clean, RV.c.message_url, RV.c.username, RV.c.nickname, RV.c.created_at)
            .where(RV.c.user_id == user_id).order_by(RV.c.created_at.desc()).limit(10),
        )
        identity_events = _optional_rows(
            db,
            select(MIE.c.event_type, MIE.c.old_display_name, MIE.c.new_display_name, MIE.c.created_at)
            .where(of_member(MIE)).order_by(MIE.c.created_at.desc()).limit(10),
        )
        latest_authorized_visit = db.run(
            select(func.max(V.c.timestamp).label("authorized_at")).where(of_member(V), V.c.authorized == 1)
        ).fetchone()
        visit_count = func.count().label("visit_count")
        last_seen = func.max(V.c.timestamp).label("last_seen_at")
        known_igns = db.run(
            select(V.c.ign, visit_count, last_seen).where(of_member(V)).group_by(V.c.ign)
            .order_by(visit_count.desc(), last_seen.desc()).limit(10)
        ).fetchall()
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    finally:
        db.close()

    total_visits = int(visit_summary["total_visits"] or 0)
    total_actions = int(warning_summary["total_actions"] or 0)
    warnings_count = int(warning_summary["warnings"] or 0)
    kicks_count = int(warning_summary["kicks"] or 0)
    bans_count = int(warning_summary["bans"] or 0)
    unauthorized_count = int(visit_summary["unauthorized_visits"] or 0)
    risk_score = min(
        100,
        warnings_count * 20
        + kicks_count * 35
        + bans_count * 60
        + unauthorized_count * 5,
    )
    risk_flags = []
    if warnings_count >= 2:
        risk_flags.append("repeat_warning")
    if kicks_count > 0:
        risk_flags.append("has_kick_action")
    if bans_count > 0:
        risk_flags.append("has_ban_action")
    if unauthorized_count > 0:
        risk_flags.append("unauthorized_visit_history")
    latest_authorized_at = int(latest_authorized_visit["authorized_at"] or 0) if latest_authorized_visit else 0
    actionable_identity_events = [
        row
        for row in drop_first_setup(identity_events, get=_row_value)
        if int(row["created_at"] or 0) > latest_authorized_at
    ]
    suppressed_identity_events = len(identity_events) - len(actionable_identity_events)
    if actionable_identity_events:
        risk_flags.append("recent_identity_activity")

    if bans_count or risk_score >= 80:
        trust_state = "restricted"
    elif kicks_count or risk_score >= 45:
        trust_state = "watch"
    elif warnings_count or unauthorized_count:
        trust_state = "warned"
    elif total_visits >= 5:
        trust_state = "trusted"
    else:
        trust_state = "new"

    timeline = []
    for row in recent_visits:
        timeline.append({
            "type": "visit",
            "label": "Authorized visit" if row["authorized"] else "Unknown visit",
            "title": f"{row['ign']} visited {row['destination']}",
            "timestamp": _ts_to_str(row["timestamp"]),
            "timestamp_raw": row["timestamp"],
            "severity": "info" if row["authorized"] else "warning",
            "payload": {
                "ign": row["ign"],
                "destination": row["destination"],
                "authorized": bool(row["authorized"]),
            },
        })
    for row in recent_actions:
        action = (row["action_type"] or "WARN").upper()
        timeline.append({
            "type": "moderation",
            "label": action,
            "title": row["reason"] or action,
            "timestamp": _ts_to_str(row["timestamp"]),
            "timestamp_raw": row["timestamp"],
            "severity": "critical" if action == "BAN" else "warning" if action in {"WARN", "KICK"} else "attention",
            "payload": {
                "mod_id": row["mod_id"],
                "reason": row["reason"],
                "action_type": action,
            },
        })
    for row in dodo_reveals:
        timeline.append({
            "type": "dodo_reveal",
            "label": "Dodo reveal",
            "title": f"Revealed {row['island_clean']}",
            "timestamp": _ts_to_str(row["created_at"]),
            "timestamp_raw": row["created_at"],
            "severity": "info",
            "payload": dict(row),
        })
    for row in identity_events:
        cleared = bool(latest_authorized_at and int(row["created_at"] or 0) <= latest_authorized_at)
        payload = dict(row)
        payload["cleared_by_authorization"] = cleared
        payload["cleared_authorized_at"] = latest_authorized_at if cleared else None
        timeline.append({
            "type": "identity",
            "label": row["event_type"],
            "title": f"{row['old_display_name'] or 'Unknown'} -> {row['new_display_name'] or 'Unknown'}",
            "timestamp": _ts_to_str(row["created_at"]),
            "timestamp_raw": row["created_at"],
            "severity": "info" if cleared else "attention",
            "payload": payload,
        })
    timeline.sort(key=lambda item: int(item.get("timestamp_raw") or 0), reverse=True)

    return jsonify({
        "ok": True,
        "user_id": user_id,
        "guild_id": guild_id,
        "user_name": _resolve_discord_username(user_id),
        "risk_score": risk_score,
        "trust_state": trust_state,
        "status_label": trust_state.replace("_", " ").title(),
        "risk_flags": risk_flags,
        "summary": {
            "total_visits": total_visits,
            "authorized_visits": int(visit_summary["authorized_visits"] or 0),
            "unauthorized_visits": unauthorized_count,
            "total_actions": total_actions,
            "warnings": warnings_count,
            "kicks": kicks_count,
            "bans": bans_count,
            "dodo_reveals": len(dodo_reveals),
            "known_igns": len(known_igns),
            "recent_identity_events": len(actionable_identity_events),
            "suppressed_identity_events": suppressed_identity_events,
            "last_visit_at": _ts_to_str(visit_summary["last_visit_at"]),
            "last_action_at": _ts_to_str(warning_summary["last_action_at"]),
        },
        "timeline": timeline[:30],
        "known_igns": [
            {
                "ign": row["ign"],
                "visit_count": row["visit_count"],
                "last_seen_at": _ts_to_str(row["last_seen_at"]),
            }
            for row in known_igns
        ],
        "recent_visits": [
            {
                "ign": row["ign"],
                "destination": row["destination"],
                "authorized": bool(row["authorized"]),
                "timestamp": _ts_to_str(row["timestamp"]),
            }
            for row in recent_visits
        ],
        "recent_actions": [
            {
                "action_type": row["action_type"],
                "reason": row["reason"],
                "mod_id": row["mod_id"],
                "timestamp": _ts_to_str(row["timestamp"]),
            }
            for row in recent_actions
        ],
        "recent_dodo_reveals": [
            {
                "island": row["island_clean"],
                "message_url": row["message_url"],
                "username": row["username"],
                "nickname": row["nickname"],
                "created_at": _ts_to_str(row["created_at"]),
            }
            for row in dodo_reveals
        ],
        "recent_identity_events": [
            {
                "event_type": row["event_type"],
                "old_display_name": row["old_display_name"],
                "new_display_name": row["new_display_name"],
                "created_at": _ts_to_str(row["created_at"]),
                "cleared_by_authorization": bool(latest_authorized_at and int(row["created_at"] or 0) <= latest_authorized_at),
            }
            for row in identity_events
        ],
    })


@dashboard.route("/api/islands", methods=["GET"])
@api_auth_required
def api_islands_list():
    """List every island for the moderator dashboard, with live SysBot data.

    Islands come from the configured 48-port order (plus the order bot and any DB-only
    islands). Sub vs free follows /api/islands ("SUB ONLY" = sub island), the same source
    as the Flights radar. Status, Dodo code and visitors are live SysBot telemetry;
    display name, theme, map, etc. are the stored metadata.
    """
    islands, _telemetry = _dashboard_islands_with_telemetry()
    return jsonify(islands)


def _dashboard_islands_with_telemetry() -> tuple[list[dict], dict[str, dict]]:
    """The dashboard island list plus the raw telemetry entries it was built from (by lower name)."""
    from api.control_panel import get_sub_island_names
    from utils.sysbot_telemetry import get_all_cached_telemetry, start_telemetry_worker

    try:
        start_telemetry_worker()
    except Exception as exc:
        logger.warning("Failed to start SysBot telemetry worker: %s", exc)

    db = get_db()
    try:
        db_rows = {
            str(r["id"] or "").lower(): _row_to_island_dict(dict(r))
            for r in db.run(select(Island.__table__)).fetchall()
        }
    except Exception:
        logger.exception("Failed to load island metadata for the dashboard")
        db_rows = {}
    finally:
        db.close()

    try:
        telemetry = {k.lower(): v for k, v in get_all_cached_telemetry(mask_sub_dodo=False).items()}
    except Exception:
        telemetry = {}

    order_name = (getattr(Config, "ORDER_BOT_ISLAND", "") or "Sinta").strip()
    names: list[str] = [n.strip() for n in getattr(Config, "ALL_ISLAND_PORT_ORDER", []) if n and n.strip()]
    for extra in [order_name, *(r.get("name") or k for k, r in db_rows.items()), *telemetry]:
        if extra and extra.lower() not in {n.lower() for n in names}:
            names.append(extra.strip().title() if extra.isupper() or extra.islower() else extra.strip())

    sub_names = get_sub_island_names()
    try:
        notice_map = get_maintenance_settings().get("islands") or {}
    except Exception:
        notice_map = {}
    result = []
    for port_index, raw_name in enumerate(names):
        island_id = raw_name.lower()
        meta = db_rows.get(island_id, {})
        if island_id == order_name.lower():
            cat = "order"
        else:
            cat = "member" if island_id in sub_names else "public"
        live = telemetry.get(island_id) or {}
        online = bool(live.get("is_online"))
        live_fields = _live_island_fields(telemetry.get(island_id))

        access_info = island_access.resolved_island_required_roles(
            raw_name, cat, meta.get("required_roles") or [], meta.get("type"), meta.get("channel_id"),
        )
        result.append({
            "id": island_id,
            "name": raw_name.upper(),
            "display_name": meta.get("display_name") or raw_name,
            "cat": cat,
            # The island's own label ("Pink Island", "2.0 Treasure Island"...). It used to be a
            # computed VIP/Free/Order, which the dashboard sent back on every save, wiping the label.
            "type": meta.get("type") or "",
            "kind": "Order" if cat == "order" else ("VIP" if cat == "member" else "Free"),
            "is_visible": meta.get("is_visible", True),
            "description": meta.get("description") or "",
            "seasonal": meta.get("seasonal") or "",
            "theme": meta.get("theme") or "teal",
            "items": meta.get("items") or [],
            "map_url": meta.get("map_url"),
            "updated_at": meta.get("updated_at"),
            "has_metadata": bool(meta),
            "port_index": port_index,
            "status": live_fields["status"],
            "dodo_code": live_fields["dodo_code"],
            "visitors": live_fields["visitors"],
            "visitor_list": live.get("visitor_list") or [] if online else [],
            "game_time": live.get("game_time"),
            "nooks_status": live.get("nooks_status"),
            "health_score": live.get("health_score"),
            "latency_ms": live.get("latency_ms"),
            "console_stage": live.get("console_stage"),
            "last_updated": live.get("last_updated"),
            "last_arrival": live.get("last_arrival"),
            "discord_bot_online": live_fields["discord_bot_online"],
            "required_roles": access_info.required_roles,
            "channel_id": access_info.channel_id,
            "access_source": access_info.access_source,
            "notice": _dashboard_notice_for(notice_map.get(clean_text(raw_name))),
        })
    return result, telemetry


def _dashboard_notice_for(entry) -> dict | None:
    notice = island_notice(entry)
    if notice:
        notice["set_by"] = entry.get("set_by")
        notice["set_at"] = entry.get("set_at")
    return notice


NOTICE_MESSAGE_MAX = 180
NOTICE_MAX_DAYS_AHEAD = 60


@dashboard.route("/api/islands/notices", methods=["POST"])
@api_auth_required
def api_island_notices():
    """Set or clear the member-facing notice on several islands at once.

    Body: {islands: [name, ...], status: "updating"|"offline", message?, ends_at? (epoch s)}
    or {islands: [...], clear: true}. A notice also pauses Dodo reveals and the queue for
    those islands (see utils.ops_status.set_island_notices).
    """
    data = request.get_json(silent=True) or {}
    names = data.get("islands")
    if not isinstance(names, list) or not names:
        return jsonify({"ok": False, "error": "Pick at least one island."}), 400
    keys = sorted({clean_text(str(n))[:64] for n in names[:100] if str(n or "").strip()} - {""})
    if not keys:
        return jsonify({"ok": False, "error": "Pick at least one island."}), 400

    clearing = bool(data.get("clear"))
    notice = None
    if not clearing:
        status = str(data.get("status") or "").strip().lower()
        if status not in ISLAND_NOTICE_STATUSES:
            return jsonify({"ok": False, "error": "Status must be 'updating' or 'offline'."}), 400
        message = " ".join(str(data.get("message") or "").split())[:NOTICE_MESSAGE_MAX]
        ends_at = data.get("ends_at")
        now = int(time.time())
        if ends_at in (None, "", 0):
            ends_at = None
        else:
            try:
                ends_at = int(ends_at)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "Return time is not a valid time."}), 400
            if ends_at <= now or ends_at > now + NOTICE_MAX_DAYS_AHEAD * 86400:
                return jsonify({"ok": False, "error": f"Return time must be in the next {NOTICE_MAX_DAYS_AHEAD} days."}), 400
        _actor_id, actor_name = _dashboard_actor()
        notice = {
            "status": status,
            "message": message,
            "ends_at": ends_at,
            "set_by": actor_name or "Moderator",
            "set_at": now,
        }

    try:
        set_island_notices(keys, notice)
    except Exception as exc:
        logger.exception("Island notice update failed")
        return jsonify({"ok": False, "error": str(exc)}), 500

    _record_audit_event(
        "island_notice_clear" if clearing else "island_notice_set",
        "islands",
        {"islands": keys, **({} if clearing else {k: notice[k] for k in ("status", "message", "ends_at")})},
    )
    return jsonify({"ok": True, "updated": len(keys)})


# Same SysBot actions as the Discord control panel (bots/cogs/control_panel_cog.py), minus Revive,
# which relaunches a program on the bot host and stays in Discord.
ISLAND_CONTROL_ACTIONS = {
    "start": "Start bot",
    "stop": "Stop bot",
    "restart": "Restart connection",
    "pause": "Pause requests",
    "resume": "Resume requests",
    "newdodo": "New Dodo code",
    "screen": "Toggle screen",
}
ISLAND_CONTROL_COOLDOWN = 10.0
ISLAND_CONTROL_TIMEOUT = 20
_island_control_locks: dict[str, threading.Lock] = {}
_island_control_last: dict[tuple[str, str], float] = {}
_island_control_guard = threading.Lock()


@dashboard.route("/api/islands/<name>/control", methods=["POST"])
@api_auth_required
def api_island_control(name):
    """Send one control action to an island's SysBot (the web twin of the Discord control panel)."""
    from utils.sysbot_api import get_island_sysbot_client

    island = Config.resolve_known_island(name)
    if not island:
        return jsonify({"ok": False, "error": "Unknown island."}), 404
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "").strip().lower()
    if action not in ISLAND_CONTROL_ACTIONS:
        return jsonify({"ok": False, "error": "Unknown action."}), 400

    with _island_control_guard:
        lock = _island_control_locks.setdefault(island.lower(), threading.Lock())
        last = _island_control_last.get((island.lower(), action), 0.0)
    wait = ISLAND_CONTROL_COOLDOWN - (time.time() - last)
    if wait > 0:
        return jsonify({"ok": False, "error": f"{ISLAND_CONTROL_ACTIONS[action]} was just used. Try again in {int(wait) + 1}s."}), 429
    if not lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": f"Another action is already running on {island}."}), 409

    ok, message = False, ""
    try:
        _island_control_last[(island.lower(), action)] = time.time()
        try:
            client = get_island_sysbot_client(island, timeout=ISLAND_CONTROL_TIMEOUT)
            res = client.control_action_sync(action)
            if isinstance(res, dict):
                message = str(res.get("message") or res.get("error") or "")
                success = res.get("success")
                ok = bool(success) if success is not None else not res.get("error")
            else:
                message = "Unexpected response from SysBot."
        except Exception as exc:
            logger.warning("Island control %s on %s failed: %s", action, island, exc)
            message = "Couldn't reach SysBot."
        if not ok:
            _island_control_last.pop((island.lower(), action), None)   # a failure can be retried right away
    finally:
        lock.release()

    actor_id, actor_name = _dashboard_actor()
    db = get_db()
    try:
        db.run(insert(ControlPanelAudit).values(
            island_name=island, action=action, user_id=actor_id or "",
            user_name=f"{actor_name or 'Moderator'} (Web)", ok=1 if ok else 0, message=(message or "")[:500],
        ))
        db.commit()
    except Exception as exc:
        logger.warning("Could not write control_panel_audit: %s", exc)
    finally:
        db.close()
    _record_audit_event("island_control", island, {"action": action, "ok": ok})

    return jsonify({
        "ok": ok,
        "island": island,
        "action": action,
        "label": ISLAND_CONTROL_ACTIONS[action],
        "message": message or ("Command sent." if ok else "No response from SysBot."),
    })


@dashboard.route("/api/islands/control-log", methods=["GET"])
@api_auth_required
def api_island_control_log():
    """Recent SysBot control actions from both the web dashboard and the Discord control panel."""
    limit = min(max(request.args.get("limit", 40, type=int), 1), 200)
    island = Config.resolve_known_island(request.args.get("island") or "") if request.args.get("island") else None
    db = get_db()
    try:
        CA = ControlPanelAudit.__table__
        stmt = select(CA)
        if island:
            stmt = stmt.where(func.lower(CA.c.island_name) == func.lower(island))
        rows = db.run(stmt.order_by(CA.c.id.desc()).limit(limit)).fetchall()
    except Exception as exc:
        logger.warning("Could not read control_panel_audit: %s", exc)
        rows = []
    finally:
        db.close()
    entries = []
    for row in rows:
        item = dict(row)
        entries.append({
            "id": item.get("id"),
            "island": item.get("island_name"),
            "action": item.get("action"),
            "label": ISLAND_CONTROL_ACTIONS.get(str(item.get("action") or ""), str(item.get("action") or "").title()),
            "user": item.get("user_name"),
            "ok": bool(item.get("ok")),
            "message": item.get("message") or "",
            "created_at": str(item.get("created_at") or ""),
        })
    return jsonify({"entries": entries})


@dashboard.route("/api/islands/role-status", methods=["GET"])
@api_auth_required
def api_island_role_status():
    """Return Discord role-gating diagnostics for dashboard island rows."""
    force_refresh = request.args.get("refresh") in {"1", "true", "yes"}
    if force_refresh:
        island_access.clear_access_caches()
    islands = _load_dashboard_islands()
    statuses = [_island_access_status(isl, force_refresh=force_refresh) for isl in islands]
    problem_count = sum(1 for item in statuses if item["warnings"])
    return jsonify({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "discord_configured": bool(Config.DISCORD_TOKEN and Config.GUILD_ID),
        "category_id": str(Config.CATEGORY_ID or ""),
        "total": len(statuses),
        "member_islands": sum(1 for item in statuses if item["is_member"]),
        "problem_count": problem_count,
        "items": statuses,
    })


@dashboard.route("/api/islands/sync-roles", methods=["POST"])
@api_auth_required
def api_island_sync_roles():
    """Refresh stored island required_roles/channel_id from Discord channel permissions."""
    islands = _load_dashboard_islands()
    db = get_db()
    try:
        summary = island_access.sync_island_role_cache(db, islands, force_refresh=True)
        db.commit()
    finally:
        db.close()
    summary.update({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "discord_configured": bool(Config.DISCORD_TOKEN and Config.GUILD_ID),
    })
    return jsonify(summary)


@dashboard.route("/api/islands/test-access", methods=["POST"])
@api_auth_required
def api_island_test_access():
    """Test island access for a set of Discord role IDs or a Discord user ID."""
    data = request.get_json(silent=True) or {}
    roles = [str(role) for role in data.get("roles", []) if str(role)]
    user_id = str(data.get("user_id") or "").strip()
    is_admin = bool(data.get("is_admin"))
    is_mod_user = bool(data.get("is_mod"))

    if user_id and not roles:
        member = island_access.discord_api_json(f"/guilds/{Config.GUILD_ID}/members/{user_id}")
        if isinstance(member, dict):
            roles = [str(role) for role in member.get("roles", []) if str(role)]
        else:
            return jsonify({"error": "Discord member not found or unavailable"}), 404

    if not roles and not is_admin and not is_mod_user:
        return jsonify({"error": "Provide roles, user_id, is_mod, or is_admin"}), 400

    is_mod_user = is_mod_user or is_admin or island_access.is_mod(roles)
    role_names = island_access.get_guild_role_names()
    islands = _load_dashboard_islands()
    results = []
    for isl in islands:
        info = island_access.resolved_island_required_roles(
            isl.get("name"),
            isl.get("cat"),
            isl.get("required_roles") or [],
            isl.get("type"),
            isl.get("channel_id"),
        )
        accessible = island_access.has_island_access(roles, info.required_roles, is_mod_user)
        matched_role_ids = sorted(set(roles) & set(info.required_roles))
        results.append({
            "id": isl.get("id"),
            "name": isl.get("name"),
            "type": isl.get("type"),
            "cat": isl.get("cat"),
            "channel_id": info.channel_id,
            "access_source": info.access_source,
            "accessible": accessible,
            "required_roles": [island_access.role_payload(role_id, role_names) for role_id in info.required_roles],
            "matched_roles": [island_access.role_payload(role_id, role_names) for role_id in matched_role_ids],
        })

    return jsonify({
        "user_id": user_id or None,
        "roles": [island_access.role_payload(role_id, role_names) for role_id in roles],
        "is_mod": is_mod_user,
        "accessible_count": sum(1 for item in results if item["accessible"]),
        "items": results,
    })


@dashboard.route("/api/islands", methods=["POST"])
@api_auth_required
def api_island_create():
    """Create or upsert a full island record."""
    data      = request.get_json(silent=True) or {}
    island_id = (data.get("id") or data.get("name", "")).strip().lower()
    name      = (data.get("name") or island_id).strip().upper()
    display_name = (data.get("display_name") or data.get("displayName") or "").strip() or None
    is_visible = _json_bool(data, "is_visible", _json_bool(data, "isVisible", True))
    isl_type  = data.get("type", "")
    items     = data.get("items", [])
    theme     = data.get("theme", "teal")
    cat       = data.get("cat", "public")
    desc      = data.get("description", "")
    seasonal  = data.get("seasonal", "")
    map_url   = data.get("mapUrl")   or data.get("map_url")   or None

    if not island_id:
        return jsonify({"error": "id or name is required"}), 400
    if cat    not in ALLOWED_CATEGORIES: return jsonify({"error": f"cat must be one of {ALLOWED_CATEGORIES}"}),  400
    if theme  not in ALLOWED_THEMES:     return jsonify({"error": f"theme must be one of {ALLOWED_THEMES}"}),    400

    db = get_db()
    try:
        db.run(upsert(Island, {
            "id": island_id, "name": name, "display_name": display_name, "is_visible": int(is_visible),
            "type": isl_type, "items": json.dumps(items), "theme": theme, "cat": cat,
            "description": desc, "seasonal": seasonal, "map_url": map_url,
            "updated_at": datetime.now(timezone.utc).isoformat(), "required_roles": "[]",
        }, key=["id"], update=_ISLAND_EDIT_COLUMNS))
        db.commit()
    finally:
        db.close()
    return jsonify({"status": "ok", "id": island_id}), 201


@dashboard.route("/api/islands/<name>", methods=["GET"])
@api_auth_required
def api_island_get(name):
    """Get a single island record."""
    island_id = name.lower()
    db = get_db()
    try:
        row = db.run(select(Island.__table__).where(Island.id == island_id)).fetchone()
    finally:
        db.close()
    if row:
        island = _row_to_island_dict(dict(row))
    else:
        fs_match = None
        for fs in _collect_fs_islands().values():
            if str(fs.get("name", "")).lower() == island_id:
                fs_match = fs
                break
        if not fs_match:
            return jsonify({"error": f'Island "{name}" not found'}), 404
        island = _merge_island(_fs_island_stub(fs_match), fs_match)
    access_info = island_access.resolved_island_required_roles(
        island.get("name"),
        island.get("cat"),
        island.get("required_roles") or [],
        island.get("type"),
        island.get("channel_id"),
    )
    island["required_roles"] = access_info.required_roles
    island["channel_id"] = access_info.channel_id
    island["access_source"] = access_info.access_source
    _apply_live_status([island])
    payload = _island_detail_api_dict(island)
    payload["access_status"] = _island_access_status(island)
    return jsonify(payload)


@dashboard.route("/api/islands/<name>", methods=["PUT"])
@api_auth_required
def api_island_update(name):
    """Update a single island record (partial or full)."""
    island_id = name.lower()
    data      = request.get_json(silent=True) or {}

    # Every return path below must give the connection back to the pool.
    db = get_db()
    try:
    
        row      = db.run(select(Island.__table__).where(Island.id == island_id)).fetchone()
        existing = _row_to_island_dict(dict(row)) if row else {}

        cat    = data.get("cat",    existing.get("cat",    "public"))
        theme  = data.get("theme",  existing.get("theme",  "teal"))

        if cat    not in ALLOWED_CATEGORIES: return jsonify({"error": f"cat must be one of {ALLOWED_CATEGORIES}"}),  400
        if theme  not in ALLOWED_THEMES:     return jsonify({"error": f"theme must be one of {ALLOWED_THEMES}"}),    400

        items_in = data.get("items", existing.get("items", []))
        if isinstance(items_in, str):
            try:
                items_in = json.loads(items_in)
            except ValueError:
                items_in = [i.strip() for i in items_in.split(",") if i.strip()]

        display_name = data.get("display_name", data.get("displayName", existing.get("display_name")))
        display_name = (display_name or "").strip() or None
    
        is_visible = _json_bool(data, "is_visible", _json_bool(data, "isVisible", existing.get("is_visible", True)))

        try:
            db.run(upsert(Island, {
                "id": island_id,
                "name": data.get("name", existing.get("name", island_id)).upper(),
                "display_name": display_name,
                "is_visible": 1 if is_visible else 0,
                "type": data.get("type", existing.get("type", "")),
                "items": json.dumps(items_in),
                "theme": theme,
                "cat": cat,
                "description": data.get("description", existing.get("description", "")),
                "seasonal": data.get("seasonal", existing.get("seasonal", "")),
                "map_url": existing.get("map_url"),
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "required_roles": "[]",
            }, key=["id"], update=_ISLAND_EDIT_COLUMNS))
            db.commit()
        except Exception as e:
            # If it still 500s, this will expose exactly why in your server logs
            print(f"[!] DB Execute Error on Island Update: {e}")
            return jsonify({"error": "Database operation failed."}), 500
        
        return jsonify({"status": "ok", "id": island_id})
    finally:
        db.close()


    
@dashboard.route("/api/islands/<name>", methods=["DELETE"])
@api_auth_required
def api_island_delete(name):
    """Delete stored metadata for an island (does not touch the filesystem)."""
    island_id = name.lower()
    db = get_db()
    try:
        db.run(delete(Island).where(Island.id == island_id))
        db.commit()
    finally:
        db.close()
    return jsonify({"status": "deleted", "id": island_id})


@dashboard.route("/api/islands/<name>/map", methods=["POST"])
@api_auth_required
def api_island_upload_map(name):
    """Upload an island map image to Cloudflare R2 and store the URL."""
    island_id = name.lower()
    # The app-wide body cap (flask_api MAX_CONTENT_LENGTH) is smaller than a map: raise it for this
    # route only, before the form is parsed. Oversized bodies are refused while being read.
    request.max_content_length = MAX_MAP_SIZE + 1024 * 1024

    if "map" not in request.files:
        return jsonify({"error": "No file part named 'map'"}), 400
    file = request.files["map"]
    if not file or not file.filename:
        return jsonify({"error": "Empty filename"}), 400

    file_bytes = file.read()
    if len(file_bytes) > MAX_MAP_SIZE:
        return jsonify({"error": f"File too large (max {MAX_MAP_SIZE // 1024 // 1024} MB)"}), 413

    content_type = file.content_type or mimetypes.guess_type(file.filename)[0] or "image/png"
    if content_type not in ALLOWED_MAP_TYPES:
        return jsonify({"error": f"Unsupported type: {content_type}. Allowed: {sorted(ALLOWED_MAP_TYPES)}"}), 415

    try:
        map_url = _upload_map_to_r2(file_bytes, content_type, island_id)
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except (ClientError, NoCredentialsError) as exc:
        logger.error("R2 upload failed for island %s: %s", island_id, exc)
        return jsonify({"error": "R2 upload failed", "details": str(exc)}), 502

    db = get_db()
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        if not db.run(update(Island).where(Island.id == island_id)
                      .values(map_url=map_url, updated_at=now_iso)).rowcount:
            db.run(insert(Island).values(_new_island_row(island_id, map_url, now_iso)))
        db.commit()
    finally:
        db.close()
    return jsonify({"status": "uploaded", "id": island_id, "map_url": map_url})


@dashboard.route("/api/islands/sync-maps", methods=["POST"])
@api_auth_required
def api_sync_maps():
    """Scan the R2 bucket for existing map images and back-fill map_url in the DB.

    For every object under the ``maps/`` prefix in the configured R2 bucket,
    derive the island id from the object key (e.g. ``maps/alapaap.jpg``
    → island id ``alapaap``), construct the public URL, and write it into the
    ``islands`` table.  Rows that already have a ``map_url`` are also updated
    so that any manually renamed/re-uploaded files are corrected.

    Returns a JSON summary ``{"synced": N, "skipped": N, "errors": [...]}``.
    """
    client = _get_r2_client()
    if client is None:
        return jsonify({"error": "R2 is not configured"}), 503

    base = (Config.R2_PUBLIC_URL or "").rstrip("/")
    if not base:
        return jsonify({"error": "R2_PUBLIC_URL is not configured"}), 503

    # Collect all objects under maps/ prefix (handle paginated responses)
    keys: list[str] = []
    kwargs: dict = {"Bucket": Config.R2_BUCKET_NAME, "Prefix": "maps/"}
    while True:
        try:
            resp = client.list_objects_v2(**kwargs)
        except (ClientError, NoCredentialsError) as exc:
            return jsonify({"error": "R2 list failed", "details": str(exc)}), 502
        for obj in resp.get("Contents", []):
            keys.append(obj["Key"])
        if resp.get("IsTruncated"):
            kwargs["ContinuationToken"] = resp["NextContinuationToken"]
        else:
            break

    synced = 0
    skipped = 0
    errors: list[str] = []
    now = datetime.now(timezone.utc).isoformat()

    db = get_db()
    try:
        for key in keys:
            # key looks like "maps/alapaap.jpg" or "maps/subdirectory/..." – skip nested
            parts = key.split("/")
            if len(parts) != 2:
                skipped += 1
                continue
            filename = parts[1]
            if not filename:
                skipped += 1
                continue
            # Strip extension to get island id
            island_id = filename.rsplit(".", 1)[0].lower()
            if not island_id:
                skipped += 1
                continue
            map_url = f"{base}/{key}"
            try:
                if not db.run(update(Island).where(Island.id == island_id)
                              .values(map_url=map_url, updated_at=now)).rowcount:
                    # Island row doesn't exist yet — create a minimal one
                    db.run(insert_ignore(Island, _new_island_row(island_id, map_url, now)))
                synced += 1
            except Exception as exc:
                errors.append(f"{island_id}: {exc}")
        db.commit()
    finally:
        db.close()

    return jsonify({"synced": synced, "skipped": skipped, "errors": errors})


HEATMAP_DAYS = 30
TREND_MAX_DAYS = 366
_GMT8 = timezone(timedelta(hours=8))


def _parse_gmt8_day(value: str):
    try:
        return datetime.strptime((value or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


@dashboard.route("/api/analytics/trend", methods=["GET"])
@api_auth_required
def api_analytics_trend():
    """Daily flight counts (GMT+8 calendar days) for a range, with empty days filled in.

    Either ``days`` (7, 30 or 90, ending today) or ``from`` / ``to`` as YYYY-MM-DD
    (inclusive, at most TREND_MAX_DAYS). ``island_type`` is free / sub as in /api/analytics.
    """
    island_type = request.args.get("island_type", "").lower()
    today = datetime.now(_GMT8).date()
    if request.args.get("from") or request.args.get("to"):
        start = _parse_gmt8_day(request.args.get("from", ""))
        end = _parse_gmt8_day(request.args.get("to", "")) or today
        if not start:
            return jsonify({"ok": False, "error": "from must be a date (YYYY-MM-DD)"}), 400
        if end < start:
            start, end = end, start
        if (end - start).days + 1 > TREND_MAX_DAYS:
            return jsonify({"ok": False, "error": f"Pick a range of at most {TREND_MAX_DAYS} days"}), 400
    else:
        try:
            days = int(request.args.get("days", 7))
        except ValueError:
            days = 7
        days = days if days in (7, 30, 90) else 7
        end = today
        start = today - timedelta(days=days - 1)

    lo = int(datetime(start.year, start.month, start.day, tzinfo=_GMT8).timestamp())
    hi = int(datetime(end.year, end.month, end.day, tzinfo=_GMT8).timestamp()) + 86400

    of_type = _island_type_filter(island_type)

    db = get_db()
    try:
        rows = db.run(_visits_per_day(V.c.timestamp >= lo, V.c.timestamp < hi, *of_type)).fetchall()
    except Exception as exc:
        logger.exception("Failed to build analytics trend")
        db.close()
        return jsonify({"ok": False, "error": str(exc)}), 500
    try:
        # Website visits per day (flask_api._record_site_visit: a browser that shows up after 90s+ away).
        # Its days are Philippine days, the same as GMT+8 here. Not split by island type.
        from utils.db_models import SiteVisitDaily as SV
        visit_rows = db.run(select(SV.day, SV.visits)
                            .where(SV.day.between(start.isoformat(), end.isoformat()))).fetchall()
    except Exception as exc:
        # The table appears with the first visit; a fresh install has none yet
        logger.debug("Site visits unavailable for the trend: %s", exc)
        visit_rows = []
    finally:
        db.close()

    # str() covers a driver that still hands back a date object
    counts = {str(r["day"])[:10]: int(r["count"] or 0) for r in rows}
    visits = {str(r["day"])[:10]: int(r["visits"] or 0) for r in visit_rows}
    span = (end - start).days + 1
    series = []
    for i in range(span):
        key = (start + timedelta(days=i)).isoformat()
        series.append({"day": key, "count": counts.get(key, 0), "visits": visits.get(key, 0)})
    return jsonify({
        "ok": True,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "days": series,
        "total": sum(d["count"] for d in series),
        "visits_total": sum(d["visits"] for d in series),
    })


ACTIVE_USERS_LIMIT = 15


@dashboard.route("/api/analytics/active-users", methods=["GET"])
@api_auth_required
def api_analytics_active_users():
    """Members with the most island visits over the last ``days`` (7, 30 or 90, default 30).

    Ranked by Discord account, not IGN: one member can fly under several IGNs, and an IGN
    can be shared. Flights without a user_id can't be tied to anyone and are left out.
    ``island_type`` is free / sub as in /api/analytics. Active days are GMT+8 calendar days.
    """
    try:
        days = int(request.args.get("days", 30))
    except ValueError:
        days = 30
    days = days if days in (7, 30, 90) else 30
    island_type = request.args.get("island_type", "").lower()

    since = int(time.time()) - days * 86400
    window = and_(V.c.timestamp >= since, V.c.user_id.is_not(None), *_island_type_filter(island_type))

    db = get_db()
    try:
        visits = func.count().label("visits")
        last_ts = func.max(V.c.timestamp).label("last_ts")
        ranked = db.run(
            select(V.c.user_id, visits, func.count(distinct(V.c.destination)).label("islands"), last_ts)
            .where(window).group_by(V.c.user_id).order_by(visits.desc(), last_ts.desc()).limit(ACTIVE_USERS_LIMIT)
        ).fetchall()
        totals = db.run(
            select(func.count(distinct(V.c.user_id)).label("members"), func.count().label("visits")).where(window)
        ).fetchone()
        ids = [r["user_id"] for r in ranked]
        detail = []
        if ids:
            # Only the ranked members' flights: few enough to work out days and IGNs here,
            # without date functions that differ between SQLite and MySQL
            detail = db.run(
                select(V.c.user_id, V.c.ign, V.c.timestamp).where(window, V.c.user_id.in_(ids))
                .order_by(V.c.timestamp.desc())
            ).fetchall()
    except Exception as exc:
        logger.exception("Failed to rank active users")
        return jsonify({"ok": False, "error": str(exc)}), 500
    finally:
        db.close()

    active_days: dict[str, set] = {}
    igns: dict[str, list[str]] = {}
    for r in detail:
        uid = str(r["user_id"])
        active_days.setdefault(uid, set()).add(datetime.fromtimestamp(int(r["timestamp"]), _GMT8).date())
        names = igns.setdefault(uid, [])
        if r["ign"] and r["ign"] not in names:
            names.append(r["ign"])  # newest first

    names = _resolve_discord_usernames(ids)
    users = []
    for r in ranked:
        uid = str(r["user_id"])  # a string: Discord ids don't fit in a JS number
        name = names.get(uid)
        users.append({
            "user_id": uid,
            "name": name if name and name != uid else None,
            "igns": igns.get(uid, []),
            "visits": int(r["visits"] or 0),
            "islands": int(r["islands"] or 0),
            "active_days": len(active_days.get(uid, ())),
            "last_visit": int(r["last_ts"] or 0),
        })
    return jsonify({
        "ok": True,
        "days": days,
        "users": users,
        "active_members": int((totals["members"] if totals else 0) or 0),
        "visits": int((totals["visits"] if totals else 0) or 0),
    })


@dashboard.route("/api/bundles/stats", methods=["GET"])
@api_auth_required
def api_bundle_stats():
    """Per pocket bundle: distinct viewer-days and orderer-days over the last N UTC days."""
    try:
        days = int(request.args.get("days", 7))
    except ValueError:
        days = 7
    days = days if days in (7, 30, 90) else 7
    since = (datetime.now(timezone.utc) - timedelta(days=days - 1)).strftime("%Y-%m-%d")

    db = get_db()
    try:
        stats: dict[str, dict] = {}
        from utils.db_models import PocketBundleOrder, PocketBundleView
        for model, key in ((PocketBundleView, "views"), (PocketBundleOrder, "orders")):
            table = model.__tablename__
            try:
                rows = db.run(select(model.bundle_id, func.count().label("cnt"))
                              .where(model.day >= since).group_by(model.bundle_id)).fetchall()
            except Exception as exc:
                logger.debug("[Bundles] %s unavailable: %s", table, exc)
                rows = []
            for r in rows:
                entry = stats.setdefault(str(r["bundle_id"]), {"views": 0, "orders": 0})
                entry[key] = int(r["cnt"] or 0)
    finally:
        db.close()
    return jsonify({"ok": True, "days": days, "since": since, "bundles": stats})


@dashboard.route("/api/analytics", methods=["GET"])
@api_auth_required
def api_analytics():
    """Return full analytics dataset as JSON.

    Accepts an optional ``island_type`` query parameter (``free`` or ``sub``)
    to filter results to a specific island type. Sub vs free follows /api/islands
    ("SUB ONLY" = sub island), not the stored island_type.
    """
    from api.control_panel import sub_destination_clause, unchecked_clause

    island_type_filter = request.args.get("island_type", "").lower()
    if island_type_filter not in ("free", "sub"):
        island_type_filter = ""

    it = _island_type_filter(island_type_filter)  # on island_visits.destination
    sub_only = sub_destination_clause()

    db = get_db()
    try:
        visit_count = func.count().label("visit_count")
        count = func.count().label("count")
        top_islands = [
            dict(r) for r in db.run(
                select(V.c.destination, visit_count).where(*it)
                .group_by(V.c.destination).order_by(visit_count.desc()).limit(10)
            ).fetchall()
        ]
        top_travelers = [
            dict(r) for r in db.run(
                select(V.c.ign, visit_count).where(*it).group_by(V.c.ign).order_by(visit_count.desc()).limit(10)
            ).fetchall()
        ]
        visits_by_day = [dict(r) for r in db.run(_visits_per_day(V.c.timestamp > days_ago(7), *it)).fetchall()]
        visits_by_day_30 = [dict(r) for r in db.run(_visits_per_day(V.c.timestamp > days_ago(30), *it)).fetchall()]
        hour = local_hour(V.c.timestamp).label("hour")
        dow = local_weekday(V.c.timestamp).label("dow")
        visits_by_hour = [
            dict(r) for r in db.run(select(hour, count).where(*it).group_by(hour).order_by(hour)).fetchall()
        ]
        # Weekday x hour (GMT+8) over the last 30 days, for staffing the busy windows
        heatmap_raw = db.run(
            select(dow, hour, count).where(V.c.timestamp > int(time.time()) - HEATMAP_DAYS * 86400, *it)
            .group_by(dow, hour)
        ).fetchall()
        bucket = case(
            (unchecked_clause(), "unchecked"),
            (V.c.review_status == "authorised", "authorised"),
            (V.c.review_status == "dismissed", "dismissed"),
            else_="unauthorised",
        ).label("bucket")
        auth_raw = db.run(select(bucket, count).where(sub_only, *it).group_by(bucket)).fetchall()
        cat = case((sub_only, "member"), else_="public").label("cat")
        cat_raw = db.run(select(cat, visit_count).where(*it).group_by(cat)).fetchall()
        dow_raw = [
            dict(r) for r in db.run(select(dow, count).where(*it).group_by(dow).order_by(dow)).fetchall()
        ]
        _VALID_COUNT_KEYS = {"warn_count", "kick_count", "ban_count", "note_count"}
        _VALID_ACTIONS    = {"WARN", "KICK", "BAN", "NOTE", "ADMIT", "DISMISS"}
        # Warnings joined to their flight when an island type is chosen (it filters the flight)
        warnings_of_type = W.join(V, W.c.visit_id == V.c.id) if island_type_filter else W

        def _top_by_action(action: str, count_key: str):
            if count_key not in _VALID_COUNT_KEYS:
                raise ValueError(f"Invalid count_key: {count_key!r}")
            if action not in _VALID_ACTIONS:
                raise ValueError(f"Invalid action: {action!r}")
            n = func.count().label(count_key)
            rows = db.run(
                select(W.c.user_id, n).select_from(warnings_of_type)
                .where(W.c.user_id.is_not(None), func.upper(W.c.action_type) == action, *it)
                .group_by(W.c.user_id).order_by(n.desc()).limit(10)
            ).fetchall()
            return [dict(r) for r in rows]

        top_warned = _top_by_action("WARN", "warn_count")
        top_kicked = _top_by_action("KICK", "kick_count")
        top_banned = _top_by_action("BAN",  "ban_count")
        top_noted  = _top_by_action("NOTE", "note_count")

        all_action_user_ids = (
            [r["user_id"] for r in top_warned]
            + [r["user_id"] for r in top_kicked]
            + [r["user_id"] for r in top_banned]
            + [r["user_id"] for r in top_noted]
        )
        action_name_map = _resolve_discord_usernames(all_action_user_ids)
        for collection in (top_warned, top_kicked, top_banned, top_noted):
            for row in collection:
                row["user_name"] = action_name_map.get(str(row["user_id"]), str(row["user_id"]))

        visits_today = _count(db, V, V.c.timestamp > manila_day_start(), *it)
        visits_week = _count(db, V, V.c.timestamp > days_ago(7), *it)
        warnings_week = _count(db, warnings_of_type, W.c.timestamp > days_ago(7), *it)
        warnings_today = _count(db, warnings_of_type, W.c.timestamp > manila_day_start(), *it)
        visits_prev_week = _count(db, V, V.c.timestamp > days_ago(14), V.c.timestamp <= days_ago(7), *it)
        cnt = func.count().label("cnt")
        peak_hour_row = db.run(select(hour, cnt).where(*it).group_by(hour).order_by(cnt.desc()).limit(1)).fetchone()
        peak_hour = peak_hour_row["hour"] if peak_hour_row else None
        avg_visits_30d = round(_count(db, V, V.c.timestamp > days_ago(30), *it) / 30, 1)
        new_7d = _new_travelers(db, days_ago(7), it)
        total_unique_7d = _distinct_count(db, V.c.ign, V.c.timestamp > days_ago(7), *it)
        new_30d = _new_travelers(db, days_ago(30), it)
        total_unique_30d = _distinct_count(db, V.c.ign, V.c.timestamp > days_ago(30), *it)
        total_unique_travelers = _distinct_count(db, V.c.ign, *it)
        total_unique_islands = _distinct_count(db, V.c.destination, *it)
    except Exception as exc:
        logger.exception("Failed to build dashboard analytics payload")
        return jsonify({"ok": False, "error": str(exc)}), 500
    finally:
        db.close()

    auth_map  = {r["bucket"]: r["count"] for r in auth_raw}
    cat_map   = {r["cat"]: r["visit_count"] for r in cat_raw}
    hour_map  = {r["hour"]: r["count"] for r in visits_by_hour}
    dow_map   = {r["dow"]: r["count"] for r in dow_raw}

    # Sub flights only: free-island flights are never reviewed
    auth_stats = {
        "authorized": auth_map.get("authorised", 0),
        "unauthorized": auth_map.get("unauthorised", 0),
        "dismissed": auth_map.get("dismissed", 0),
        "unchecked": auth_map.get("unchecked", 0),
    }
    cat_stats  = {"public": cat_map.get("public", 0), "member": cat_map.get("member", 0)}
    visits_by_hour_full = [{"hour": h, "count": hour_map.get(h, 0)} for h in range(24)]
    visits_by_dow = [{"dow": d, "label": _DOW_LABELS[d], "count": dow_map.get(d, 0)} for d in range(7)]
    # 7 rows (0 = Sunday) of 24 hourly counts
    heatmap = [[0] * 24 for _ in range(7)]
    for r in heatmap_raw:
        d, h = int(r["dow"] or 0), int(r["hour"] or 0)
        if 0 <= d < 7 and 0 <= h < 24:
            heatmap[d][h] = int(r["count"] or 0)

    # Of the sub flights that were actually checked, how many were authorised
    checked_visits = auth_stats["authorized"] + auth_stats["unauthorized"] + auth_stats["dismissed"]
    auth_rate_pct = round(auth_stats["authorized"] / checked_visits * 100) if checked_visits else None
    warn_rate_week = round(warnings_week / visits_week * 100, 1) if visits_week else 0.0

    returning_7d  = max(total_unique_7d  - new_7d,  0)
    returning_30d = max(total_unique_30d - new_30d, 0)

    return jsonify({
        "ok": True,
        # Basic summary (backward-compatible)
        "top_islands":         top_islands,
        "top_travelers":       top_travelers,
        "authorized_visits":   auth_stats["authorized"],
        "unauthorized_visits": auth_stats["unauthorized"],
        # Extended analytics
        "visits_by_day":       visits_by_day,
        "visits_by_day_30":    visits_by_day_30,
        "visits_by_hour":      visits_by_hour_full,
        "visits_by_dow":       visits_by_dow,
        "visits_heatmap":      heatmap,
        "heatmap_days":        HEATMAP_DAYS,
        "auth_stats":          auth_stats,
        "cat_stats":           cat_stats,
        "top_warned":          top_warned,
        "top_kicked":          top_kicked,
        "top_banned":          top_banned,
        "top_noted":           top_noted,
        "visits_today":        visits_today,
        "visits_week":         visits_week,
        "warnings_week":       warnings_week,
        "warnings_today":      warnings_today,
        "visits_prev_week":    visits_prev_week,
        "peak_hour":           peak_hour,
        "avg_visits_30d":      avg_visits_30d,
        "total_unique_travelers": total_unique_travelers,
        "total_unique_islands":   total_unique_islands,
        "auth_rate_pct":       auth_rate_pct,
        "warn_rate_week":      warn_rate_week,
        "new_returning": {
            "new_7d":        new_7d,
            "returning_7d":  returning_7d,
            "total_7d":      total_unique_7d,
            "new_30d":       new_30d,
            "returning_30d": returning_30d,
            "total_30d":     total_unique_30d,
        },
        "island_type_filter": island_type_filter,
    })


@dashboard.route("/api/website-logins", methods=["GET"])
@api_auth_required
def api_website_logins():
    """Return paginated Discord website login audit events."""
    page = max(request.args.get("page", 1, type=int), 1)
    per_page = min(max(request.args.get("per_page", 25, type=int), 1), 100)
    search = (request.args.get("q") or "").strip()
    access = (request.args.get("access") or "all").strip().lower()
    date_from = (request.args.get("from") or "").strip()
    date_to = (request.args.get("to") or "").strip()

    LE = WebsiteLoginEvent.__table__
    conditions = []

    if search:
        conditions.append(or_(*(col.contains(search, autoescape=True)
                                for col in (LE.c.user_id, LE.c.username, LE.c.account_name, LE.c.ip_address))))

    if access == "mod":
        conditions.append(LE.c.is_mod == 1)
    elif access == "admin":
        conditions.append(LE.c.is_admin == 1)
    elif access == "regular":
        conditions.append(and_(LE.c.is_mod == 0, LE.c.is_admin == 0))

    if date_from:
        conditions.append(LE.c.created_at >= date_from)
    if date_to:
        conditions.append(LE.c.created_at <= (f"{date_to}T23:59:59Z" if len(date_to) == 10 else date_to))

    offset = (page - 1) * per_page

    db = get_db()
    try:
        total = _count(db, LE, *conditions)
        rows = db.run(select(LE).where(*conditions).order_by(LE.c.id.desc()).limit(per_page).offset(offset)).fetchall()
        summary = db.run(
            select(func.count().label("total"),
                   func.sum(case((LE.c.is_mod == 1, 1), else_=0)).label("mod_count"),
                   func.sum(case((LE.c.is_admin == 1, 1), else_=0)).label("admin_count"))
        ).fetchone()
    except Exception as exc:
        logger.exception("Failed to load website login events")
        return jsonify({"error": str(exc)}), 500
    finally:
        db.close()

    entries = []
    for row in rows:
        item = dict(row)
        try:
            item["roles"] = json.loads(item.get("roles") or "[]")
        except (TypeError, ValueError):
            item["roles"] = []
        item["is_admin"] = bool(item.get("is_admin"))
        item["is_mod"] = bool(item.get("is_mod"))
        entries.append(item)

    return jsonify({
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": max(1, (total + per_page - 1) // per_page),
        "entries": entries,
        "filters": {
            "q": search,
            "access": access,
            "from": date_from,
            "to": date_to,
        },
        "summary": {
            "total": int(summary["total"] or 0),
            "mod_count": int(summary["mod_count"] or 0),
            "admin_count": int(summary["admin_count"] or 0),
        },
    })


@dashboard.route("/api/logs", methods=["GET"])
@api_auth_required
def api_logs():
    """Return paginated flight-log or warning entries as JSON.

    Query parameters
    ----------------
    type            : ``flights`` (default) or ``warnings``
    page            : page number (default 1)
    per_page        : rows per page, capped at 100 (default 25)
    ign             : IGN substring filter
    island          : island name filter (flights only)
    authorized      : ``0`` or ``1`` (flights only)
    category        : ``public`` or ``member`` (flights only)
    sort_by         : ``timestamp`` (default), ``ign``, or ``destination`` (flights only)
    sort_order      : ``desc`` (default) or ``asc`` (flights only)
    action_type     : ``WARN``, ``KICK``, ``BAN``, ``DISMISS``, ``NOTE``, ``ADMIT`` (warnings only)
    """
    log_type          = request.args.get("type", "flights")
    page              = request.args.get("page", 1, type=int)
    per_page          = min(request.args.get("per_page", 25, type=int), 100)
    ign_filter        = request.args.get("ign", "").strip()
    island_filter     = request.args.get("island", "").strip()
    authorized_filter = request.args.get("authorized", "")
    category_filter   = request.args.get("category", "")
    sort_by           = request.args.get("sort_by", "timestamp")
    sort_order        = request.args.get("sort_order", "desc")
    _ALLOWED_ACTION_TYPES = {"WARN", "KICK", "BAN", "DISMISS", "NOTE", "ADMIT"}
    action_type_filter = request.args.get("action_type", "").strip().upper()
    if action_type_filter not in _ALLOWED_ACTION_TYPES:
        action_type_filter = ""
    if sort_by not in _ALLOWED_SORT_COLS:
        sort_by = "timestamp"
    sort_order = "asc" if sort_order == "asc" else "desc"

    db = get_db()
    try:
        island_names = [
            r[0] for r in db.run(select(Island.name).order_by(Island.name)).fetchall()
        ]
        if log_type == "warnings":
            conditions = []
            if ign_filter:
                conditions.append(func.lower(V.c.ign).contains(ign_filter.lower(), autoescape=True))
            if action_type_filter:
                conditions.append(func.upper(W.c.action_type) == action_type_filter)
            joined = W.outerjoin(V, W.c.visit_id == V.c.id)
            total = db.run(select(func.count()).select_from(joined).where(*conditions)).fetchone()[0]
            rows = db.run(
                select(W, V.c.ign, V.c.destination).select_from(joined).where(*conditions)
                .order_by(W.c.timestamp.desc()).limit(per_page).offset((page - 1) * per_page)
            ).fetchall()
            name_map = _resolve_discord_usernames(
                [r["user_id"] for r in rows if r["user_id"]]
                + [r["mod_id"] for r in rows if r["mod_id"]]
            )
            entries = [
                {
                    "user_id":     r["user_id"],
                    "user_name":   name_map.get(str(r["user_id"]), str(r["user_id"])) if r["user_id"] else "—",
                    "reason":      r["reason"],
                    "mod_id":      r["mod_id"],
                    "mod_name":    name_map.get(str(r["mod_id"]), str(r["mod_id"])) if r["mod_id"] else "—",
                    "timestamp":   _ts_to_str(r["timestamp"]),
                    "ign":         r["ign"],
                    "destination": r["destination"],
                    "action_type": r["action_type"],
                }
                for r in rows
            ]
        else:
            conditions = []
            use_island_join = bool(category_filter in ("public", "member"))

            if island_filter:
                conditions.append(func.lower(V.c.destination) == island_filter.lower())
            if ign_filter:
                conditions.append(func.lower(V.c.ign).contains(ign_filter.lower(), autoescape=True))
            if authorized_filter in ("0", "1"):
                conditions.append(V.c.authorized == int(authorized_filter))

            source = V
            if use_island_join:
                I = Island.__table__
                source = V.join(I, func.lower(V.c.destination) == I.c.id)
                conditions.append(I.c.cat == category_filter)
            order_col = V.c[sort_by]  # sort_by is one of _ALLOWED_SORT_COLS
            total = db.run(select(func.count()).select_from(source).where(*conditions)).fetchone()[0]
            rows = db.run(
                select(V).select_from(source).where(*conditions)
                .order_by(order_col.asc() if sort_order == "asc" else order_col.desc())
                .limit(per_page).offset((page - 1) * per_page)
            ).fetchall()

            entries = [
                {
                    "id":            r["id"],
                    "ign":           r["ign"],
                    "origin_island": r["origin_island"],
                    "destination":   r["destination"],
                    "authorized":    bool(r["authorized"]),
                    "timestamp":     _ts_to_str(r["timestamp"]),
                    "user_id":       r["user_id"],
                }
                for r in rows
            ]
            flight_name_map = _resolve_discord_usernames([r["user_id"] for r in rows if r["user_id"]])
            for e in entries:
                e["user_name"] = flight_name_map.get(str(e["user_id"])) if e["user_id"] else None
    except Exception:
        total, entries, island_names = 0, [], []
    finally:
        db.close()

    return jsonify({
        "page":        page,
        "per_page":    per_page,
        "total":       total,
        "total_pages": max(1, (total + per_page - 1) // per_page),
        "log_type":    log_type,
        "entries":     entries,
        "island_names": island_names,
    })


@dashboard.route("/api/overview", methods=["GET"])
@api_auth_required
def api_overview():
    """Return the data powering the Overview dashboard page as JSON."""
    db = get_db()
    try:
        total_visits   = _count(db, V)
        total_warnings = _count(db, W)
        visits_today   = _count(db, V, V.c.timestamp > manila_day_start())
        visits_week    = _count(db, V, V.c.timestamp > days_ago(7))
        warnings_week  = _count(db, W, W.c.timestamp > days_ago(7))
        recent_raw = db.run(
            select(V.c.ign, V.c.destination, V.c.authorized, V.c.timestamp, V.c.user_id)
            .order_by(V.c.timestamp.desc()).limit(10)
        ).fetchall()
        visit_count = func.count().label("visit_count")
        top_islands_raw = db.run(
            select(V.c.destination, visit_count).group_by(V.c.destination).order_by(visit_count.desc()).limit(5)
        ).fetchall()
        top_travelers_raw = db.run(
            select(V.c.ign, visit_count).group_by(V.c.ign).order_by(visit_count.desc()).limit(5)
        ).fetchall()
        trend_raw = db.run(_visits_per_day(V.c.timestamp > days_ago(7))).fetchall()
    except Exception:
        total_visits = total_warnings = visits_today = visits_week = warnings_week = 0
        recent_raw = []
        top_islands_raw = []
        top_travelers_raw = []
        trend_raw = []
    finally:
        db.close()

    recent_user_ids = [r["user_id"] for r in recent_raw if r["user_id"]]
    recent_name_map = _resolve_discord_usernames(recent_user_ids) if recent_user_ids else {}

    recent = [
        {
            "ign":         r["ign"],
            "destination": r["destination"],
            "authorized":  bool(r["authorized"]),
            "timestamp":   _ts_to_str(r["timestamp"]),
            "user_name":   recent_name_map.get(str(r["user_id"])) if r["user_id"] else None,
        }
        for r in recent_raw
    ]

    top_islands  = [{"name": r["destination"], "count": r["visit_count"]} for r in top_islands_raw]
    top_travelers = [{"ign": r["ign"], "count": r["visit_count"]} for r in top_travelers_raw]

    trend_map = {r["day"]: r["count"] for r in trend_raw}
    today_dt  = datetime.now(timezone.utc)
    trend_labels, trend_counts = [], []
    for offset in range(6, -1, -1):
        d = (today_dt - timedelta(days=offset)).strftime("%Y-%m-%d")
        trend_labels.append(d[-5:])
        trend_counts.append(trend_map.get(d, 0))

    warn_rate_7d = round(warnings_week / visits_week * 100, 1) if visits_week > 0 else 0

    db2 = get_db()
    try:
        rows2       = db2.run(select(Island.__table__).order_by(Island.name)).fetchall()
        db_islands2 = _apply_live_status([_row_to_island_dict(dict(r)) for r in rows2])
    except Exception:
        db_islands2 = []
    finally:
        db2.close()

    island_count = len(db_islands2)
    status_map: dict[str, int] = {STATUS_ONLINE: 0, STATUS_REFRESHING: 0, STATUS_OFFLINE: 0}
    for isl in db_islands2:
        status_map[isl["status"]] += 1

    online_count = status_map[STATUS_ONLINE]
    online_pct   = round(online_count / island_count * 100) if island_count else 0

    return jsonify({
        "total_visits":   total_visits,
        "total_warnings": total_warnings,
        "visits_today":   visits_today,
        "visits_week":    visits_week,
        "warnings_week":  warnings_week,
        "warn_rate_7d":   warn_rate_7d,
        "island_count":   island_count,
        "online_count":   online_count,
        "online_pct":     online_pct,
        "status_map":     status_map,
        "top_islands":    top_islands,
        "top_travelers":  top_travelers,
        "trend_labels":   trend_labels,
        "trend_counts":   trend_counts,
        "recent":         recent,
    })
