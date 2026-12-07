"""Settings: raw editor for the `settings` key/value table in the Mod Console.

Owner only (utils.dashboard_access.SETTINGS_OWNER_IDS): no role, staff grant or the bot
secret gets in. Known keys are validated by type so the bot and website keep reading values
they understand; unknown keys are free text. Every write leaves a dashboard_audit_events row
(action SETTING_*).

Portable SQL only: production is MySQL, local runs are SQLite. `key` is reserved in MySQL, so
it is always written "key" (utils.database turns double quotes into backticks).
"""

from __future__ import annotations

import json
import logging
import re
import time
from functools import wraps
from typing import Any

from flask import Blueprint, jsonify, request

from api.control_panel import _get_current_user
from utils.dashboard_access import can_manage_settings
from sqlalchemy import insert

from utils.database import connect_db
from utils.db_models import DashboardAuditEvent
from utils.ops_status import AD_PROVIDERS
from utils import settings_store

logger = logging.getLogger("AdminSettings")

admin_settings_bp = Blueprint("admin_settings", __name__, url_prefix="/api/control-panel/settings")

KEY_RE = re.compile(r"^[a-z0-9_.:-]{1,100}$")
MAX_VALUE_BYTES = 65000          # MySQL TEXT holds 65,535 bytes
AUDIT_VALUE_CHARS = 2000

_BOOL_TRUE = {"1", "true", "yes", "on"}
_BOOL_FALSE = {"0", "false", "no", "off", ""}

# kind: bool (stored "true"/"false"), flag (stored "1"/"0"), enum, json_object, int, text
_OPS = "/dashboard/ops"
KNOWN_SETTINGS: dict[str, dict[str, Any]] = {
    "ad_provider": {"kind": "enum", "choices": list(AD_PROVIDERS), "group": "Ads", "default": "adsense",
                    "description": "Ad network the website loads. maintenance_disable_ads overrides it."},
    "autoreply_enabled": {"kind": "flag", "group": "Discord bot", "default": "1",
                          "description": "Discord bot auto-replies on (1) or off (0)."},
    "feature_announcements_seeded": {"kind": "int", "group": "Announcements", "managed_in": "/dashboard/announcements",
                                     "description": "When the default announcements were seeded. Deleting it brings back any defaults you deleted."},
    "maintenance_mode": {"kind": "bool", "group": "Maintenance", "default": "false", "managed_in": _OPS,
                         "description": "Site-wide maintenance mode."},
    "maintenance_disable_ads": {"kind": "bool", "group": "Ads", "default": "false", "managed_in": _OPS,
                                "description": "Hide all ads, whatever ad_provider says."},
    "maintenance_disable_commands": {"kind": "bool", "group": "Maintenance", "default": "false", "managed_in": _OPS,
                                     "description": "Disable Discord bot commands."},
    "maintenance_disable_dodo_reveals": {"kind": "bool", "group": "Maintenance", "default": "false", "managed_in": _OPS,
                                         "description": "Pause Dodo code reveals everywhere."},
    "maintenance_disable_refresh": {"kind": "bool", "group": "Maintenance", "default": "false", "managed_in": _OPS,
                                    "description": "Stop island data refreshes."},
    "maintenance_islands": {"kind": "json_object", "group": "Maintenance", "default": "{}", "managed_in": "/dashboard/islands",
                            "description": "Per-island switches and notices, keyed by island name. Islands page edits this too."},
    "maintenance_message": {"kind": "text", "group": "Maintenance", "default": "", "managed_in": _OPS,
                            "description": "Banner text shown during maintenance (max 500 characters)."},
    "maintenance_ends_at": {"kind": "text", "group": "Maintenance", "default": "", "managed_in": _OPS,
                            "description": "When maintenance should be over (epoch seconds, empty if not said). Set it on Ops."},
    "maintenance_auto_end": {"kind": "bool", "group": "Maintenance", "default": "false", "managed_in": _OPS,
                             "description": "Switch the maintenance pauses off by themselves at maintenance_ends_at."},
    "maintenance_notice_id": {"kind": "text", "group": "Maintenance", "default": "", "managed_in": _OPS,
                              "description": "The members' bell notice sent when maintenance mode began; taken back when it ends."},
}
# Keys written by code under a prefix (one per guild, etc.): grouped and described, though not individually known
KNOWN_PREFIXES: dict[str, dict[str, Any]] = {
    "chobait:": {"group": "Discord bot", "kind": "json_object",
                 "description": "Chobait settings for one Discord server (the number is its ID). Set with the bot's commands."},
}


class Invalid(ValueError):
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


def normalize_value(key: str, raw: Any) -> str:
    """The value to store for `key`, or Invalid. Known keys are checked by kind."""
    if raw is None:
        raise Invalid("value", "Value is required")
    if isinstance(raw, (dict, list)):
        raw = json.dumps(raw, ensure_ascii=False)
    value = raw if isinstance(raw, str) else str(raw).lower() if isinstance(raw, bool) else str(raw)
    spec = KNOWN_SETTINGS.get(key)
    kind = spec["kind"] if spec else "text"
    v = value.strip().lower()

    if kind in ("bool", "flag"):
        if v not in _BOOL_TRUE | _BOOL_FALSE:
            raise Invalid("value", "Use true or false")
        on = v in _BOOL_TRUE
        value = ("true" if on else "false") if kind == "bool" else ("1" if on else "0")
    elif kind == "enum":
        if v not in spec["choices"]:
            raise Invalid("value", f"Must be one of: {', '.join(spec['choices'])}")
        value = v
    elif kind == "int":
        if not re.fullmatch(r"-?\d{1,18}", value.strip()):
            raise Invalid("value", "Must be a whole number")
        value = value.strip()
    elif kind == "json_object":
        try:
            parsed = json.loads(value or "{}")
        except ValueError as exc:
            raise Invalid("value", f"Not valid JSON: {exc}") from None
        if not isinstance(parsed, dict):
            raise Invalid("value", "Must be a JSON object ({...})")
        value = json.dumps(parsed, ensure_ascii=False)
    elif key == "maintenance_message":
        value = value.strip()
        if len(value) > 500:
            raise Invalid("value", "Keep it under 500 characters")

    if len(value.encode("utf-8")) > MAX_VALUE_BYTES:
        raise Invalid("value", "Value is too long (64 KB max)")
    return value


def _prefix_spec(key: str) -> dict[str, Any] | None:
    return next((spec for prefix, spec in KNOWN_PREFIXES.items() if key.startswith(prefix)), None)


def _row_out(key: str, value: str | None, last: dict | None = None) -> dict[str, Any]:
    """One row for the Settings page. value None: a known key that isn't in the table (its default applies)."""
    spec = KNOWN_SETTINGS.get(key)
    pspec = None if spec else _prefix_spec(key)
    meta = spec or pspec or {}
    out = {"key": key, "value": "" if value is None else value, "known": bool(spec), "is_set": value is not None,
           # Prefixed keys are validated as text (the bot owns their shape); the page only shows them as JSON
           "kind": spec["kind"] if spec else "text", "display": meta.get("kind", "text"),
           "description": meta.get("description", ""), "group": meta.get("group", "Other")}
    for field in ("choices", "default", "managed_in"):
        if field in meta:
            out[field] = meta[field]
    if last:
        out["updated_at"], out["updated_by"] = last["created_at"], last["actor_name"]
    return out


def _last_changes(conn) -> dict[str, dict]:
    """{key: {created_at, actor_name}} of the latest audited change to each setting."""
    from sqlalchemy import func, select
    T = DashboardAuditEvent
    latest = (select(T.target, func.max(T.id).label("id"))
              .where(T.target.like("setting:%"), T.action.in_(["SETTING_CREATE", "SETTING_UPDATE", "SETTING_DELETE"]))
              .group_by(T.target).subquery())
    rows = conn.run(select(T.target, T.created_at, T.actor_name).join(latest, T.id == latest.c.id)).fetchall()
    return {r["target"][len("setting:"):]: {"created_at": int(r["created_at"]), "actor_name": r["actor_name"]} for r in rows}


# -----------------------------------------------------------------------------
# Auth and audit
# -----------------------------------------------------------------------------

def require_settings_owner(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        user = _get_current_user()
        if not user:
            return jsonify({"error": "Unauthorized"}), 401
        if not can_manage_settings(user):
            logger.warning("Settings access refused for user_id=%s", user.get("user_id"))
            return jsonify({"error": "Forbidden", "code": "forbidden"}), 403
        return f(*args, **kwargs)
    return decorated


def _clip(value: str | None) -> str | None:
    if value is None:
        return None
    return value if len(value) <= AUDIT_VALUE_CHARS else value[:AUDIT_VALUE_CHARS] + "…"


def _audit(conn, action: str, key: str, details: dict) -> None:
    user = _get_current_user() or {}
    actor_id = str(user.get("user_id") or "system")
    actor_name = str(user.get("username") or actor_id)
    try:
        conn.run(insert(DashboardAuditEvent).values(
            actor_user_id=actor_id, actor_name=actor_name, action=action, target=f"setting:{key}",
            details=json.dumps(details, default=str), created_at=int(time.time()),
        ))
    except Exception as exc:
        logger.warning("[Settings] Audit row for %s on %s not written: %s", action, key, exc)


def _current(conn, key: str) -> str | None:
    value = settings_store.get(conn, key)
    return None if value is None else str(value)


def _bad_key(key: str):
    if not KEY_RE.match(key or ""):
        return jsonify({"error": "Keys use lowercase letters, digits and _ . : - (max 100)",
                        "code": "invalid", "field": "key"}), 400
    return None


# -----------------------------------------------------------------------------
# Routes
# -----------------------------------------------------------------------------

@admin_settings_bp.route("", methods=["GET"])
@require_settings_owner
def list_settings():
    conn = connect_db()
    try:
        rows = settings_store.all_settings(conn)
        try:
            last = _last_changes(conn)
        except Exception as exc:
            logger.warning("[Settings] Could not read last changes: %s", exc)
            last = {}
    finally:
        conn.close()
    stored = {str(k): str(v if v is not None else "") for k, v in rows}
    out = [_row_out(k, v, last.get(k)) for k, v in stored.items()]
    # Known keys not in the table yet: listed with their default, so they can be found and set
    out += [_row_out(k, None, last.get(k)) for k in KNOWN_SETTINGS if k not in stored]
    out.sort(key=lambda r: r["key"])
    return jsonify({"settings": out})


@admin_settings_bp.route("/<key>", methods=["PUT"])
@require_settings_owner
def save_setting(key: str):
    bad = _bad_key(key)
    if bad:
        return bad
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "Send a JSON body", "code": "invalid"}), 400
    try:
        value = normalize_value(key, body.get("value"))
    except Invalid as exc:
        return jsonify({"error": str(exc), "code": "invalid", "field": exc.field}), 400

    # The editor sends what it loaded (null = it thinks the key is new). A mismatch means the
    # bot or another console action changed it in between.
    check = "expected" in body
    expected = body.get("expected")
    conn = connect_db()
    try:
        old = _current(conn, key)
        if check and (old != (None if expected is None else str(expected))):
            msg = ("This setting already exists." if expected is None
                   else "This setting changed after you opened it. Reload to see the current value.")
            return jsonify({"error": msg, "code": "conflict", "current": old}), 409
        if old == value:
            return jsonify({"success": True, "setting": _row_out(key, value), "changed": False})
        settings_store.put(conn, key, value)
        _audit(conn, "SETTING_CREATE" if old is None else "SETTING_UPDATE", key,
               {"old": _clip(old), "new": _clip(value)})
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if key.startswith("maintenance_"):
        from utils.ops_status import clear_maintenance_cache
        clear_maintenance_cache()
    logger.info("[Settings] %s set (was %s)", key, "unset" if old is None else "set")
    return jsonify({"success": True, "setting": _row_out(key, value), "changed": True}), 201 if old is None else 200


@admin_settings_bp.route("/<key>", methods=["DELETE"])
@require_settings_owner
def delete_setting(key: str):
    bad = _bad_key(key)
    if bad:
        return bad
    body = request.get_json(silent=True) or {}
    if str(body.get("confirm") or "") != key:
        return jsonify({"error": "Type the key to confirm", "code": "confirm_required"}), 400
    conn = connect_db()
    try:
        old = _current(conn, key)
        if old is None:
            return jsonify({"error": "Setting not found", "code": "not_found"}), 404
        settings_store.remove(conn, key)
        _audit(conn, "SETTING_DELETE", key, {"old": _clip(old)})
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if key.startswith("maintenance_"):
        from utils.ops_status import clear_maintenance_cache
        clear_maintenance_cache()
    logger.info("[Settings] %s deleted", key)
    return jsonify({"success": True})
