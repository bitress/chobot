"""Feature announcements: the website's "What's New" page and its spotlight pop-up.

    GET  /api/announcements                      public: live + archived entries, newest first
    GET  /api/control-panel/announcements        console: every entry, drafts included
    POST /api/control-panel/announcements        create
    PUT  /api/control-panel/announcements/<id>   replace (send the whole entry)
    DELETE /api/control-panel/announcements/<id>

Writing needs full Mod Console access (Islander, Baby Islander, or a full grant). Every write leaves
a dashboard_audit_events row (ANNOUNCEMENT_*). The website's own seen/dismissed state stays in
user_features_seen (flask_api.api_user_features_seen), keyed by these ids.

Display fields are stored as JSON in `content`, in the shape the website renders (camelCase).
Portable SQL only: production is MySQL, local runs are SQLite.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from datetime import date
from functools import wraps
from typing import Any

from flask import Blueprint, jsonify, request

from api.control_panel import _get_current_user
from utils.config import Config
from utils.dashboard_access import FULL, dashboard_access
from utils.database import connect_db

logger = logging.getLogger("Announcements")

public_announcements_bp = Blueprint("announcements", __name__)
admin_announcements_bp = Blueprint("admin_announcements", __name__, url_prefix="/api/control-panel/announcements")

STATUSES = ("draft", "live", "archived")
PUBLIC_STATUSES = ("live", "archived")
CATEGORIES = ("order", "drop", "maps", "islands", "membership", "site")
AUDIENCES = ("all", "subs")
BADGE_VARIANTS = ("live", "new", "pro", "updated")
BANNER_TYPES = ("radar", "satellite", "bot", "dodo", "multipocket")
TAG_COLORS = ("success", "warning", "info", "primary", "danger")
MAX_HIGHLIGHTS = 6

ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
ICON_RE = re.compile(r"^fa-(solid|regular|brands) fa-[a-z0-9-]+$")
# Site-internal links only: "/order", "/whats-new#id". No scheme, no protocol-relative "//host".
PATH_RE = re.compile(r"^/(?!/)[A-Za-z0-9\-._~/?#=&%]*$")
SEEDED_KEY = "feature_announcements_seeded"

# The two entries that were hardcoded in the website before this table existed. Seeded once, so
# deleting them later sticks.
SEED: list[dict[str, Any]] = [
    {
        "id": "multi_pocket_autosplit_v1", "status": "live", "priority": 110, "addedAt": "2026-11-28",
        "title": "New: Multi-Pocket Auto-Split",
        "subtitle": "Bulk-order or import more than 40 items at once — ChoPaeng automatically splits overflow into queued pockets for you.",
        "badge": "SUB PERK · NEW", "badgeVariant": "pro", "icon": "fa-solid fa-layer-group", "bannerType": "multipocket",
        "audience": "subs", "category": "order",
        "highlights": [
            {"icon": "fa-solid fa-heart", "title": 'Wishlist "Order All" Auto-Split',
             "description": "Have 50+ items on your Wishlist? Hit Order All to load Batch 1 (up to 40 slots) and queue the remaining pockets automatically.",
             "tag": "40 Slots", "tagColor": "success"},
            {"icon": "fa-solid fa-file-import", "title": "Order & Drop Batch Importer",
             "description": "Paste oversized !order or !drop lists in Command Builder or Pocket Inventory — nothing gets cut off at the 40 or 9 slot limit.",
             "tag": "Order & Drop", "tagColor": "info"},
            {"icon": "fa-solid fa-boxes-stacked", "title": "Stacks Stay Whole",
             "description": "Multi-quantity stacks stay intact inside a single pocket (and 1 villager rides free per Order batch) so your trips stay tidy.",
             "tag": "Smart Split", "tagColor": "warning"},
            {"icon": "fa-solid fa-forward-step", "title": "One-Click Next Pocket",
             "description": "When your order or drop finishes, load Batch 2, 3, and beyond straight into your pocket in a single click.",
             "tag": "1-Click", "tagColor": "primary"},
        ],
        "primaryAction": {"label": "Try it in Order Bot", "path": "/order", "icon": "fa-solid fa-bag-shopping"},
        "secondaryAction": {"label": "Got It!"},
    },
    {
        "id": "interactive_radar_maps_v1", "status": "archived", "priority": 100, "addedAt": "2026-10-21",
        "title": "New: Live Interactive Radar Maps",
        "subtitle": "Real-time item coordinates, 7,000+ ground scatter dots, and sector telemetry!",
        "badge": "NEW FEATURE", "badgeVariant": "live", "icon": "fa-solid fa-satellite-dish", "bannerType": "radar",
        "audience": "all", "category": "maps",
        "highlights": [
            {"icon": "fa-solid fa-braille", "title": "7,000+ Live Item Scatter Dots",
             "description": "See every single dropped item on the island ground with real-time RAM coordinates and category colors.",
             "tag": "Live RAM", "tagColor": "success"},
            {"icon": "fa-solid fa-scroll", "title": "Instant DIY Recipe Scanner",
             "description": "Isolate DIY recipes cards across the island with glowing golden halos to find what you need in seconds.",
             "tag": "High-DPI", "tagColor": "warning"},
            {"icon": "fa-solid fa-border-all", "title": "Acre Sectors (A1 through G6)",
             "description": "Inspect individual acre squares, check live item counts, and view Cyrus variations & crafting materials.",
             "tag": "Telemetry", "tagColor": "info"},
            {"icon": "fa-solid fa-plane-arrival", "title": "Live Visitor Radar Tracker",
             "description": "Track incoming player flights and active airport travelers in real-time as they explore the island.",
             "tag": "Real-Time", "tagColor": "primary"},
        ],
        "primaryAction": {"label": "Explore Interactive Radar Map", "path": "/interactive-map", "icon": "fa-solid fa-map-location-dot"},
        "secondaryAction": {"label": "Got It, Thanks!"},
    },
]


# -----------------------------------------------------------------------------
# Validation
# -----------------------------------------------------------------------------

class Invalid(ValueError):
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


def _text(data: dict, key: str, label: str, max_len: int, *, required: bool = True, min_len: int = 1,
          field: str | None = None) -> str | None:
    """`field` is the path reported back to the editor (e.g. "highlights.0.title"); defaults to `key`."""
    field = field or key
    value = " ".join(str(data.get(key) or "").split())
    if not value:
        if required:
            raise Invalid(field, f"{label} is required")
        return None
    if len(value) < min_len:
        raise Invalid(field, f"{label} must be at least {min_len} characters")
    if len(value) > max_len:
        raise Invalid(field, f"{label} must be {max_len} characters or fewer")
    return value


def _choice(data: dict, key: str, label: str, choices: tuple[str, ...], default: str | None = None,
            *, required: bool = False) -> str | None:
    value = data.get(key)
    if value in (None, ""):
        if required:
            raise Invalid(key, f"{label} is required")
        return default
    if value not in choices:
        raise Invalid(key, f"{label} must be one of: {', '.join(choices)}")
    return value


def _icon(value: Any, field: str, *, required: bool = True) -> str | None:
    value = str(value or "").strip()
    if not value:
        if required:
            raise Invalid(field, "Icon is required")
        return None
    if not ICON_RE.match(value):
        raise Invalid(field, 'Icon must be a Font Awesome class like "fa-solid fa-star"')
    return value


def clean_announcement(data: Any, *, entry_id: str | None = None) -> dict[str, Any]:
    """Validate a create/update body into the stored shape. Raises Invalid(field, message)."""
    if not isinstance(data, dict):
        raise Invalid("body", "Send the announcement as a JSON object")

    aid = entry_id or str(data.get("id") or "").strip().lower()
    if not ID_RE.match(aid):
        raise Invalid("id", "ID must be 3-64 lowercase letters, digits, - or _, e.g. trip_planner_v1")

    added = str(data.get("addedAt") or "").strip()
    try:
        date.fromisoformat(added)
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", added):
            raise ValueError
    except ValueError:
        raise Invalid("addedAt", "Date must be YYYY-MM-DD")

    try:
        priority = int(data.get("priority", 100))
    except (TypeError, ValueError):
        raise Invalid("priority", "Priority must be a whole number")
    if not 0 <= priority <= 1000:
        raise Invalid("priority", "Priority must be between 0 and 1000")

    raw_highlights = data.get("highlights") or []
    if not isinstance(raw_highlights, list):
        raise Invalid("highlights", "Highlights must be a list")
    if len(raw_highlights) > MAX_HIGHLIGHTS:
        raise Invalid("highlights", f"At most {MAX_HIGHLIGHTS} highlights")
    highlights = []
    for i, h in enumerate(raw_highlights):
        if not isinstance(h, dict):
            raise Invalid(f"highlights.{i}", "Each highlight must be an object")
        item = {
            "icon": _icon(h.get("icon"), f"highlights.{i}.icon"),
            "title": _text(h, "title", f"Highlight {i + 1} title", 80, field=f"highlights.{i}.title"),
            "description": _text(h, "description", f"Highlight {i + 1} description", 300, field=f"highlights.{i}.description"),
        }
        tag = _text(h, "tag", f"Highlight {i + 1} tag", 24, required=False, field=f"highlights.{i}.tag")
        if tag:
            item["tag"] = tag
            item["tagColor"] = h.get("tagColor") if h.get("tagColor") in TAG_COLORS else "primary"
        highlights.append(item)

    action = data.get("primaryAction") if isinstance(data.get("primaryAction"), dict) else {}
    path = str(action.get("path") or "").strip()
    if not PATH_RE.match(path):
        raise Invalid("primaryAction.path", 'Button link must be a site path starting with "/", e.g. /order')
    primary = {"label": _text(action, "label", "Button label", 60, field="primaryAction.label"), "path": path}
    primary_icon = _icon(action.get("icon"), "primaryAction.icon", required=False)
    if primary_icon:
        primary["icon"] = primary_icon

    secondary = data.get("secondaryAction") if isinstance(data.get("secondaryAction"), dict) else {}
    dismiss_label = _text(secondary, "label", "Dismiss label", 40, required=False, field="secondaryAction.label")

    content = {
        "title": _text(data, "title", "Title", 120, min_len=3),
        "subtitle": _text(data, "subtitle", "Summary", 400),
        "badge": _text(data, "badge", "Badge", 40),
        "badgeVariant": _choice(data, "badgeVariant", "Badge style", BADGE_VARIANTS, "new"),
        "icon": _icon(data.get("icon"), "icon"),
        "bannerType": _choice(data, "bannerType", "Banner", BANNER_TYPES),
        "audience": _choice(data, "audience", "Audience", AUDIENCES, "all"),
        "category": _choice(data, "category", "Area", CATEGORIES, required=True),
        "highlights": highlights,
        "primaryAction": primary,
    }
    if dismiss_label:
        content["secondaryAction"] = {"label": dismiss_label}
    return {
        "id": aid,
        "status": _choice(data, "status", "Status", STATUSES, "draft"),
        "priority": priority,
        "added_at": added,
        "content": content,
    }


# -----------------------------------------------------------------------------
# Storage
# -----------------------------------------------------------------------------

def _row_out(row: Any, *, admin: bool = False) -> dict[str, Any]:
    r = dict(row)
    try:
        content = json.loads(r.get("content") or "{}")
    except (TypeError, ValueError):
        content = {}
    out = {
        **content,
        "id": r["id"],
        "status": r["status"],
        "active": r["status"] == "live",
        "priority": int(r["priority"] or 0),
        "addedAt": str(r["added_at"]),
    }
    if admin:
        out.update({
            "createdAt": int(r.get("created_at") or 0),
            "updatedAt": int(r.get("updated_at") or 0),
            "updatedByName": r.get("updated_by_name"),
        })
    return out


def _ensure_seeded(conn) -> None:
    """Insert the formerly hardcoded entries once. A settings flag stops them coming back after a delete."""
    flag = conn.execute("SELECT value FROM settings WHERE key = ?", (SEEDED_KEY,)).fetchone()
    if flag:
        return
    now = int(time.time())
    for entry in SEED:
        clean = clean_announcement(entry)
        conn.execute(
            "INSERT OR IGNORE INTO feature_announcements "
            "(id, status, priority, added_at, content, created_at, updated_at, updated_by, updated_by_name) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (clean["id"], clean["status"], clean["priority"], clean["added_at"],
             json.dumps(clean["content"], ensure_ascii=False), now, now, "system", "Imported"),
        )
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (SEEDED_KEY, str(now)),
    )
    conn.commit()


def _select(conn, statuses: tuple[str, ...]) -> list[Any]:
    ph = ",".join("?" for _ in statuses)
    return conn.execute(
        f"SELECT * FROM feature_announcements WHERE status IN ({ph}) ORDER BY added_at DESC, priority DESC",
        statuses,
    ).fetchall()


# -----------------------------------------------------------------------------
# Auth and audit
# -----------------------------------------------------------------------------

def _is_bot_secret() -> bool:
    auth = request.headers.get("Authorization", "")
    secret = getattr(Config, "DASHBOARD_SECRET", "") or ""
    return bool(auth.startswith("Bearer ") and secret and secrets.compare_digest(auth[len("Bearer "):].strip(), secret))


def require_full_console(f):
    """Full Mod Console access (not Senior Mods' limited view), or the internal dashboard secret."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if _is_bot_secret():
            return f(*args, **kwargs)
        user = _get_current_user()
        if not user:
            return jsonify({"error": "Unauthorized"}), 401
        if dashboard_access(user) != FULL:
            return jsonify({"error": "Forbidden: full Mod Console access required", "code": "forbidden"}), 403
        return f(*args, **kwargs)
    return decorated


def _actor() -> tuple[str, str]:
    user = _get_current_user() or {}
    return str(user.get("user_id") or "system"), str(user.get("username") or user.get("user_id") or "Staff")


def _audit(conn, action: str, aid: str, details: dict) -> None:
    actor_id, actor_name = _actor()
    try:
        conn.execute(
            "INSERT INTO dashboard_audit_events (actor_user_id, actor_name, action, target, details, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (actor_id, actor_name, action, f"announcement:{aid}", json.dumps(details, default=str), int(time.time())),
        )
    except Exception as exc:
        logger.warning("[Announcements] Audit row for %s on %s not written: %s", action, aid, exc)


def _invalid(exc: Invalid):
    return jsonify({"error": str(exc), "code": "invalid", "field": exc.field}), 400


# -----------------------------------------------------------------------------
# Routes
# -----------------------------------------------------------------------------

@public_announcements_bp.route("/api/announcements", methods=["GET"])
def list_public():
    conn = connect_db()
    try:
        _ensure_seeded(conn)
        rows = _select(conn, PUBLIC_STATUSES)
    except Exception as exc:
        logger.warning("[Announcements] Public list failed: %s", exc)
        return jsonify({"error": "Announcements are unavailable right now"}), 503
    finally:
        conn.close()
    resp = jsonify({"announcements": [_row_out(r) for r in rows]})
    # Short cache: a published change shows up within a minute
    resp.headers["Cache-Control"] = "public, max-age=60"
    return resp


@admin_announcements_bp.route("", methods=["GET"])
@require_full_console
def list_admin():
    conn = connect_db()
    try:
        _ensure_seeded(conn)
        rows = _select(conn, STATUSES)
    finally:
        conn.close()
    return jsonify({"announcements": [_row_out(r, admin=True) for r in rows]})


@admin_announcements_bp.route("", methods=["POST"])
@require_full_console
def create():
    try:
        clean = clean_announcement(request.get_json(silent=True))
    except Invalid as exc:
        return _invalid(exc)
    actor_id, actor_name = _actor()
    now = int(time.time())
    conn = connect_db()
    try:
        _ensure_seeded(conn)
        if conn.execute("SELECT 1 FROM feature_announcements WHERE id = ?", (clean["id"],)).fetchone():
            return jsonify({"error": f'An announcement with ID "{clean["id"]}" already exists', "code": "exists", "field": "id"}), 409
        conn.execute(
            "INSERT INTO feature_announcements "
            "(id, status, priority, added_at, content, created_at, updated_at, updated_by, updated_by_name) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (clean["id"], clean["status"], clean["priority"], clean["added_at"],
             json.dumps(clean["content"], ensure_ascii=False), now, now, actor_id, actor_name),
        )
        _audit(conn, "ANNOUNCEMENT_CREATE", clean["id"], {"status": clean["status"], "title": clean["content"]["title"]})
        conn.commit()
        row = conn.execute("SELECT * FROM feature_announcements WHERE id = ?", (clean["id"],)).fetchone()
    finally:
        conn.close()
    return jsonify({"success": True, "announcement": _row_out(row, admin=True)}), 201


@admin_announcements_bp.route("/<aid>", methods=["PUT"])
@require_full_console
def update(aid: str):
    body = request.get_json(silent=True)
    try:
        clean = clean_announcement(body, entry_id=aid)
    except Invalid as exc:
        return _invalid(exc)
    # The editor sends the updatedAt it loaded; a mismatch means someone else saved in between
    expected = body.get("updatedAt") if isinstance(body, dict) else None
    actor_id, actor_name = _actor()
    conn = connect_db()
    try:
        current = conn.execute("SELECT * FROM feature_announcements WHERE id = ?", (aid,)).fetchone()
        if not current:
            return jsonify({"error": "Announcement not found", "code": "not_found"}), 404
        current = dict(current)
        if expected is not None and str(expected) != str(current["updated_at"]):
            who = current.get("updated_by_name") or "someone"
            return jsonify({"error": f"{who} changed this announcement after you opened it. Reload to see their version.",
                            "code": "conflict"}), 409
        conn.execute(
            "UPDATE feature_announcements SET status = ?, priority = ?, added_at = ?, content = ?, "
            "updated_at = ?, updated_by = ?, updated_by_name = ? WHERE id = ?",
            (clean["status"], clean["priority"], clean["added_at"], json.dumps(clean["content"], ensure_ascii=False),
             max(int(time.time()), int(current["updated_at"] or 0) + 1), actor_id, actor_name, aid),
        )
        details = {"title": clean["content"]["title"]}
        if clean["status"] != current["status"]:
            details["status"] = [current["status"], clean["status"]]
        _audit(conn, "ANNOUNCEMENT_UPDATE", aid, details)
        conn.commit()
        row = conn.execute("SELECT * FROM feature_announcements WHERE id = ?", (aid,)).fetchone()
    finally:
        conn.close()
    return jsonify({"success": True, "announcement": _row_out(row, admin=True)})


@admin_announcements_bp.route("/<aid>", methods=["DELETE"])
@require_full_console
def delete(aid: str):
    conn = connect_db()
    try:
        row = conn.execute("SELECT status, content FROM feature_announcements WHERE id = ?", (aid,)).fetchone()
        if not row:
            return jsonify({"error": "Announcement not found", "code": "not_found"}), 404
        row = dict(row)
        try:
            title = json.loads(row["content"]).get("title")
        except (TypeError, ValueError):
            title = None
        conn.execute("DELETE FROM feature_announcements WHERE id = ?", (aid,))
        _audit(conn, "ANNOUNCEMENT_DELETE", aid, {"status": row["status"], "title": title})
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True})
