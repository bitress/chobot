"""Operational health, maintenance-mode, and backup helpers."""

from __future__ import annotations

import os
import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from utils.config import Config
from sqlalchemy import literal, select

from utils.database import DEFAULT_SQLITE_PATH, connect_db, get_backend
from utils import settings_store

logger = logging.getLogger("OpsStatus")

APP_STARTED_AT = time.time()
MAINTENANCE_KEYS = {
    "maintenance_mode": "false",
    "maintenance_disable_dodo_reveals": "false",
    "maintenance_disable_refresh": "false",
    "maintenance_disable_commands": "false",
    "maintenance_disable_ads": "false",
    "maintenance_islands": "{}",
    "maintenance_message": "",
    "maintenance_ends_at": "",       # epoch seconds members are told to expect it back; "" = not said
    "maintenance_auto_end": "false",  # switch the pauses off by themselves at maintenance_ends_at
    "maintenance_notice_id": "",     # the bell notice sent when it began (utils/notifications.py)
}
# The switches an end time applies to. Hide ads is a preference, not an outage: it stays as set.
TIMED_SWITCHES = ("maintenance_mode", "disable_dodo_reveals", "disable_refresh", "disable_commands")
MAINTENANCE_MAX_DAYS_AHEAD = 30
# Every Dodo reveal, queue join and Discord message reads these: keep them a few seconds
# instead of a query each time. Other processes see a change within this long.
MAINTENANCE_CACHE_SECONDS = 5
_maintenance_cache: tuple[float, dict[str, Any]] | None = None
_maintenance_cache_lock = threading.Lock()
_runtime_lock = threading.Lock()
_runtime_services: dict[str, dict[str, Any]] = {}
_data_manager = None
_backup_scheduler_started = False


def set_active_data_manager(data_manager) -> None:
    global _data_manager
    _data_manager = data_manager


def get_active_data_manager():
    return _data_manager


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def uptime_seconds() -> int:
    return max(int(time.time() - APP_STARTED_AT), 0)


def configured_services_payload() -> dict[str, bool]:
    return {
        "discord_token": bool(Config.DISCORD_TOKEN),
        "twitch_token": bool(Config.TWITCH_TOKEN),
        "patreon": bool(Config.PATREON_TOKEN and Config.PATREON_CAMPAIGN_ID),
        "google_sheets": bool(Config.WORKBOOK_NAME and os.path.exists(Config.JSON_KEYFILE)),
        "discord_oauth": bool(Config.DISCORD_CLIENT_ID and Config.DISCORD_CLIENT_SECRET),
        "r2": bool(Config.R2_ACCOUNT_ID and Config.R2_ACCESS_KEY_ID and Config.R2_SECRET_ACCESS_KEY),
        "openai": bool(Config.OPENAI_API_KEY),
        "gemini": bool(Config.GEMINI_API_KEY),
    }


def record_service_status(
    service: str,
    *,
    mode: str | None = None,
    status: str = "running",
    error: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Record an in-process service heartbeat/status snapshot."""
    now = utc_now_iso()
    with _runtime_lock:
        current = dict(_runtime_services.get(service, {}))
        current.update(
            {
                "service": service,
                "status": status,
                "last_heartbeat": now,
                "updated_at": now,
            }
        )
        if mode is not None:
            current["mode"] = mode
        if error:
            current["last_error"] = _safe_error(error)
            current["last_error_at"] = now
        if extra:
            current.update(extra)
        _runtime_services[service] = current


def service_statuses() -> dict[str, dict[str, Any]]:
    with _runtime_lock:
        return {key: dict(value) for key, value in _runtime_services.items()}


def _safe_error(error: str, limit: int = 300) -> str:
    cleaned = " ".join(str(error).split())
    return cleaned[:limit]


def _bool_from_setting(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _int_or_none(value: Any) -> int | None:
    try:
        n = int(str(value or "").strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _read_maintenance() -> dict[str, Any]:
    values = dict(MAINTENANCE_KEYS)
    try:
        db = connect_db()
        try:
            values.update(settings_store.get_many(db, MAINTENANCE_KEYS))
        finally:
            db.close()
    except Exception:
        pass

    try:
        islands = json.loads(values["maintenance_islands"] or "{}")
    except Exception:
        islands = {}
    return {
        "maintenance_mode": _bool_from_setting(values["maintenance_mode"]),
        "disable_dodo_reveals": _bool_from_setting(values["maintenance_disable_dodo_reveals"]),
        "disable_refresh": _bool_from_setting(values["maintenance_disable_refresh"]),
        "disable_commands": _bool_from_setting(values["maintenance_disable_commands"]),
        "disable_ads": _bool_from_setting(values["maintenance_disable_ads"]),
        "islands": islands if isinstance(islands, dict) else {},
        "message": str(values["maintenance_message"] or ""),
        "ends_at": _int_or_none(values["maintenance_ends_at"]),
        "auto_end": _bool_from_setting(values["maintenance_auto_end"]),
        "notice_id": _int_or_none(values["maintenance_notice_id"]),
    }


def clear_maintenance_cache() -> None:
    global _maintenance_cache
    with _maintenance_cache_lock:
        _maintenance_cache = None


def get_maintenance_settings() -> dict[str, Any]:
    """The maintenance switches, at most MAINTENANCE_CACHE_SECONDS old.

    With auto_end set, the timed switches go off by themselves once ends_at has passed (the first
    process to notice saves that and takes the bell notice back).
    """
    global _maintenance_cache
    now = time.time()
    with _maintenance_cache_lock:
        cached = _maintenance_cache
    if cached and now - cached[0] < MAINTENANCE_CACHE_SECONDS:
        settings = cached[1]
    else:
        settings = _read_maintenance()
        with _maintenance_cache_lock:
            _maintenance_cache = (now, settings)
    if settings["auto_end"] and settings["ends_at"] and now >= settings["ends_at"] \
            and any(settings[k] for k in TIMED_SWITCHES):
        try:
            settings = _end_maintenance(reason="auto")
        except Exception as exc:
            logger.warning("Could not end maintenance automatically: %s", exc)
            settings = {**settings, **{k: False for k in TIMED_SWITCHES}}
    return {**settings, "islands": dict(settings["islands"])}


def maintenance_public(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """What members may see: no per-island internals (who set a notice, saved switch states)."""
    m = settings or get_maintenance_settings()
    paused = {
        "dodo_reveals": bool(m["maintenance_mode"] or m["disable_dodo_reveals"]),
        "queues": bool(m["maintenance_mode"]),
        "refresh": bool(m["maintenance_mode"] or m["disable_refresh"]),
        "commands": bool(m["disable_commands"]),
    }
    active = bool(m["maintenance_mode"] or any(paused.values()))
    return {
        "active": active,
        "maintenance_mode": bool(m["maintenance_mode"]),
        "paused": paused,
        "message": m["message"] if active else "",
        "ends_at": m["ends_at"] if active else None,
        "auto_end": bool(m["auto_end"]) if active else False,
    }


def maintenance_eta_text(settings: dict[str, Any], *, discord: bool = False) -> str:
    """ " Back around <time>." for a reply, or "" with no end time (or one already passed)."""
    ends_at = settings.get("ends_at")
    if not ends_at or ends_at <= time.time():
        return ""
    if discord:
        return f" Back around <t:{int(ends_at)}:t> (<t:{int(ends_at)}:R>)."
    return f" Back around {datetime.fromtimestamp(ends_at, timezone.utc).strftime('%H:%M')} UTC."


AD_PROVIDERS = ("adsense", "nitropay", "none")


def get_ad_config() -> dict[str, str]:
    """Which ad network the website should load, from the `ad_provider` setting (edited by hand in the DB).

    `maintenance_disable_ads=true` wins over it, and anything unrecognised falls back to AdSense.
    """
    provider = "adsense"
    try:
        db = connect_db()
        try:
            stored = settings_store.get(db, "ad_provider")
            if stored is not None:
                value = str(stored or "").strip().lower()
                if value in AD_PROVIDERS:
                    provider = value
        finally:
            db.close()
    except Exception:
        pass
    if get_maintenance_settings()["disable_ads"]:
        provider = "none"
    return {"provider": provider}


class MaintenanceError(ValueError):
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


def _clean_ends_at(value: Any) -> int | None:
    """An end time in the next MAINTENANCE_MAX_DAYS_AHEAD days, None to clear it, or MaintenanceError."""
    if value in (None, "", 0, "0", False):
        return None
    ends_at = _int_or_none(value)
    now = time.time()
    if ends_at is None or ends_at <= now or ends_at > now + MAINTENANCE_MAX_DAYS_AHEAD * 86400:
        raise MaintenanceError("ends_at", f"The end time must be in the next {MAINTENANCE_MAX_DAYS_AHEAD} days")
    return ends_at


def update_maintenance_settings(payload: dict[str, Any], *, actor: tuple[str | None, str | None] | None = None) -> dict[str, Any]:
    """Save the maintenance switches. Fields missing from `payload` keep their current value,
    so flipping one switch can't wipe island notices set in the meantime.

    ends_at: epoch seconds, or null/"" to clear. auto_end: switch the timed pauses off then.
    notify_members: with maintenance_mode turning on, put a notice in every member's bell; it is
    taken back when maintenance mode goes off. Raises MaintenanceError for a bad field.
    """
    payload = dict(payload or {})
    before = _read_maintenance()
    if "ends_at" in payload:
        payload["ends_at"] = _clean_ends_at(payload["ends_at"])
    notify_members = bool(payload.pop("notify_members", False))
    merged = {**before, **{k: v for k, v in payload.items() if v is not None or k == "ends_at"}}
    if merged.get("auto_end") and not merged.get("ends_at"):
        raise MaintenanceError("auto_end", "Set an end time to end it automatically")
    turning_on = not before["maintenance_mode"] and _bool_from_setting(merged.get("maintenance_mode"))
    paused_after = any(_bool_from_setting(merged.get(k)) for k in TIMED_SWITCHES)
    if not paused_after:
        # Nothing paused: an end time or auto-end left over would only surprise the next person
        merged.update(ends_at=None, auto_end=False)
    _save_maintenance(merged)

    if turning_on and notify_members:
        _send_maintenance_notice(merged, actor)
    elif before["notice_id"] and not _bool_from_setting(merged.get("maintenance_mode")):
        _retract_maintenance_notice(before["notice_id"])
    return get_maintenance_settings()


def _save_maintenance(payload: dict[str, Any], *, notice_id: Any = "keep") -> None:
    updates = {
        "maintenance_mode": "true" if _bool_from_setting(payload.get("maintenance_mode")) else "false",
        "maintenance_disable_dodo_reveals": "true"
        if _bool_from_setting(payload.get("disable_dodo_reveals"))
        else "false",
        "maintenance_disable_refresh": "true" if _bool_from_setting(payload.get("disable_refresh")) else "false",
        "maintenance_disable_commands": "true" if _bool_from_setting(payload.get("disable_commands")) else "false",
        "maintenance_disable_ads": "true" if _bool_from_setting(payload.get("disable_ads")) else "false",
        "maintenance_islands": json.dumps(payload.get("islands") if isinstance(payload.get("islands"), dict) else {}),
        "maintenance_message": str(payload.get("message") or "").strip()[:500],
        "maintenance_ends_at": str(int(payload["ends_at"])) if payload.get("ends_at") else "",
        "maintenance_auto_end": "true" if _bool_from_setting(payload.get("auto_end")) and payload.get("ends_at") else "false",
    }
    if notice_id != "keep":
        updates["maintenance_notice_id"] = str(notice_id or "")
    db = connect_db()
    try:
        for key, value in updates.items():
            settings_store.put(db, key, value)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
        clear_maintenance_cache()


def _send_maintenance_notice(settings: dict[str, Any], actor) -> None:
    try:
        from utils.notifications import MEMBERS, notify_audience

        body = settings.get("message") or "Dodo codes, island queues and refreshes are paused for a little while."
        ends_at = settings.get("ends_at")
        if ends_at:
            body += " We'll be back as soon as we can."
        notice_id = notify_audience(
            MEMBERS, "ChoPaeng is under maintenance", body, kind="maintenance", actor=actor,
            # Gone by itself a little after the planned end, in case nobody switches it off
            expires_at=int(ends_at + 3600) if ends_at else int(time.time() + 24 * 3600),
        )
        if notice_id:
            db = connect_db()
            try:
                settings_store.put(db, "maintenance_notice_id", str(notice_id))
                db.commit()
            finally:
                db.close()
                clear_maintenance_cache()
    except Exception as exc:
        logger.warning("Could not send the maintenance notice: %s", exc)


def _retract_maintenance_notice(notice_id: int | None) -> None:
    try:
        if notice_id:
            from utils.notifications import retract
            retract(notice_id)
        db = connect_db()
        try:
            settings_store.put(db, "maintenance_notice_id", "")
            db.commit()
        finally:
            db.close()
            clear_maintenance_cache()
    except Exception as exc:
        logger.warning("Could not take back the maintenance notice: %s", exc)


def _end_maintenance(reason: str = "auto") -> dict[str, Any]:
    """Switch every timed pause off, clear the end time and take the bell notice back."""
    current = _read_maintenance()
    if not any(current[k] for k in TIMED_SWITCHES):
        return current   # another process got there first
    _save_maintenance({**current, **{k: False for k in TIMED_SWITCHES}, "ends_at": None, "auto_end": False})
    _retract_maintenance_notice(current["notice_id"])
    logger.info("Maintenance ended (%s)", reason)
    try:
        from utils.notifications import OWNERS, notify_audience
        notify_audience(OWNERS, "Maintenance ended on schedule",
                        "The end time you set passed, so reveals, queues, refreshes and bot commands are back on.",
                        kind="system", href="/dashboard/ops", dedupe=(f"maintenance_auto_end:{current['ends_at']}", 3600))
    except Exception:
        pass
    return _read_maintenance()


ISLAND_NOTICE_STATUSES = {
    "updating": "Offline for updates",
    "offline": "Temporarily offline",
}
_NOTICE_FIELDS = ("status", "message", "ends_at", "set_by", "set_at")
# Switches a notice turns on. Their earlier values are kept in "_before_notice" and restored on clear,
# so bringing an island online doesn't undo a reveal pause someone set separately.
_NOTICE_SWITCHES = ("disable_dodo_reveals", "queue_paused")


def island_notice(entry: Any) -> dict[str, Any] | None:
    """The member-facing part of a maintenance_islands entry, or None if no notice is set."""
    if not isinstance(entry, dict) or entry.get("status") not in ISLAND_NOTICE_STATUSES:
        return None
    return {
        "status": entry["status"],
        "label": ISLAND_NOTICE_STATUSES[entry["status"]],
        "message": str(entry.get("message") or ""),
        "ends_at": entry.get("ends_at"),
    }


def set_island_notices(keys: list[str], notice: dict[str, Any] | None) -> dict[str, Any]:
    """Set (or clear, with notice=None) the notice on each island key in maintenance_islands.

    Keys are clean_text() island names, the same keys the Dodo reveal and queue checks read.
    A notice also pauses Dodo reveals and the queue for that island; clearing removes only the
    notice fields, so other per-island switches stay as they were.
    """
    db = connect_db()
    try:
        try:
            islands = json.loads(settings_store.get(db, "maintenance_islands") or "{}")
        except Exception:
            islands = {}
        if not isinstance(islands, dict):
            islands = {}
        for key in keys:
            if not key:
                continue
            entry = dict(islands.get(key)) if isinstance(islands.get(key), dict) else {}
            if notice is None:
                if "status" not in entry:
                    continue   # no notice here: leave other switches alone
                before = entry.pop("_before_notice", {}) if isinstance(entry.get("_before_notice"), dict) else {}
                entry = {k: v for k, v in entry.items() if k not in _NOTICE_FIELDS and k not in _NOTICE_SWITCHES}
                entry.update({k: v for k, v in before.items() if k in _NOTICE_SWITCHES})
            else:
                if "status" not in entry:
                    entry["_before_notice"] = {k: entry[k] for k in _NOTICE_SWITCHES if k in entry}
                entry = {**entry, **notice, **{k: True for k in _NOTICE_SWITCHES}}
            if entry:
                islands[key] = entry
            else:
                islands.pop(key, None)
        settings_store.put(db, "maintenance_islands", json.dumps(islands))
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
        clear_maintenance_cache()
    return islands


def database_health() -> dict[str, Any]:
    started = time.time()
    try:
        db = connect_db()
        try:
            db.run(select(literal(1))).fetchone()
        finally:
            db.close()
        return {
            "status": "ok",
            "backend": get_backend(),
            "latency_ms": round((time.time() - started) * 1000, 1),
        }
    except Exception as exc:
        return {
            "status": "error",
            "backend": get_backend(),
            "error": _safe_error(str(exc)),
        }


def cache_health(data_manager=None, fallback_loader=None) -> dict[str, Any]:
    cache = {}
    last_update = None
    refresh_interval_seconds = None
    source = "unavailable"
    manager_initialised = data_manager is not None

    refresh_attempt = None
    refresh_status = "unavailable"
    refresh_error = None

    if data_manager is not None:
        with data_manager.lock:
            cache = dict(data_manager.cache)
            last_update = data_manager.last_update
            refresh_interval_seconds = float(data_manager.cache_refresh_hours or 0) * 3600
            refresh_attempt = getattr(data_manager, "last_refresh_attempt", None)
            refresh_status = getattr(data_manager, "last_refresh_status", "unknown")
            refresh_error = getattr(data_manager, "last_refresh_error", None)
        source = "data_manager"
    elif fallback_loader:
        cache, last_update, refresh_interval_seconds, source = fallback_loader()

    item_count = len([key for key in cache if key != "_display"])
    age_seconds = None
    if last_update is not None:
        age_seconds = max(int(time.time() - last_update.timestamp()), 0)

    max_age = int(getattr(Config, "HEALTH_CACHE_MAX_AGE_SECONDS", 7200) or 7200)
    # NHL mode builds the cache from the island map files and only rebuilds it on a map sync or a
    # manual refresh: DataManager.auto_refresh_loop exits on purpose. Its age says nothing about
    # health there, so only a timed refresh (Google Sheets) can go stale.
    fixed = str(getattr(Config, "ITEM_DATA_SOURCE", "nhl") or "nhl").strip().lower() == "nhl"
    if fixed:
        refresh_interval_seconds = None
    status = "ok"
    reasons = []
    if item_count <= 0:
        status = "error"
        reasons.append("item cache is empty")
    elif not fixed and age_seconds is not None and age_seconds > max_age:
        status = "degraded"
        reasons.append("item cache is stale")
    elif not fixed and last_update is None:
        status = "degraded"
        reasons.append("cache has no refresh timestamp")

    return {
        "status": status,
        "items": item_count,
        "last_update": last_update.isoformat() if last_update else None,
        "age_seconds": age_seconds,
        "max_age_seconds": max_age,
        "refresh_interval_seconds": refresh_interval_seconds,
        "refresh_mode": "on_map_sync" if fixed else "scheduled",
        "source": source,
        "data_manager_initialised": manager_initialised,
        "last_refresh_attempt": refresh_attempt.isoformat() if refresh_attempt else None,
        "last_refresh_status": refresh_status,
        "last_refresh_error": _safe_error(refresh_error) if refresh_error else None,
        "reasons": reasons,
    }


def build_health_payload(
    *,
    data_manager=None,
    fallback_loader=None,
    include_private: bool = False,
) -> dict[str, Any]:
    db = database_health()
    cache = cache_health(data_manager, fallback_loader)
    maintenance = get_maintenance_settings()

    reasons = []
    if db["status"] != "ok":
        reasons.append("database unavailable")
    reasons.extend(cache.get("reasons", []))
    if maintenance["maintenance_mode"]:
        reasons.append("maintenance mode enabled")

    status = "ok"
    if db["status"] == "error" or cache["status"] == "error":
        status = "error"
    elif reasons or cache["status"] == "degraded":
        status = "degraded"

    payload = {
        "status": status,
        "timestamp": utc_now_iso(),
        "uptime_seconds": uptime_seconds(),
        "reasons": reasons,
        "database": db,
        "cache": cache,
        # The public health check gets the member-facing summary only
        "maintenance": maintenance if include_private else maintenance_public(maintenance),
    }
    if include_private:
        payload["services"] = service_statuses()
        payload["integrations"] = configured_services_payload()
        payload["backup"] = {
            "backend": get_backend(),
            "backup_dir": safe_backup_dir_label(),
        }
    return payload


def backup_dir_path() -> str:
    configured = str(getattr(Config, "BACKUP_DIR", "backups") or "backups").strip()
    path = Path(configured)
    if not path.is_absolute():
        path = Path(os.path.dirname(DEFAULT_SQLITE_PATH)) / path
    return str(path)


def safe_backup_dir_label() -> str:
    path = Path(backup_dir_path())
    return path.name or "backups"


def create_backup(reason: str = "manual") -> dict[str, Any]:
    """Back up the database to R2 (utils/db_backup.py). Never raises: {"ok": False, "error": ...}."""
    from utils import db_backup
    try:
        return {**db_backup.create_backup(reason), "backend": get_backend()}
    except Exception as exc:
        logger.error("Database backup (%s) failed: %s", reason, exc)
        return {"ok": False, "backend": get_backend(), "reason": reason, "error": str(exc)[:500]}


def _newest_backup_time() -> float:
    try:
        stamps = [datetime.fromisoformat(e["created_at"]).timestamp() for e in list_backups(limit=200)["entries"]]
        return max(stamps, default=0.0)
    except Exception:
        return 0.0


def start_backup_scheduler(stop_event: threading.Event | None = None) -> bool:
    """Start the periodic database backup thread (every BACKUP_INTERVAL_HOURS)."""
    global _backup_scheduler_started
    if _backup_scheduler_started:
        return False
    _backup_scheduler_started = True
    interval_hours = max(int(getattr(Config, "BACKUP_INTERVAL_HOURS", 24) or 24), 1)
    stop_event = stop_event or threading.Event()

    interval = interval_hours * 3600
    mode = f"{interval_hours}h"

    def _loop() -> None:
        # Due by the newest existing backup, not by uptime: the app restarts on every update,
        # so "wait 24h after start" could mean never backing up at all.
        last = _newest_backup_time()
        record_service_status("backup_scheduler", mode=mode, status="running")
        while not stop_event.wait(60):
            if time.time() - last < interval:
                continue
            result = create_backup("scheduled")
            if result.get("ok"):
                last = time.time()
                record_service_status("backup_scheduler", mode=mode, status="running", extra={"last_backup": result})
            else:
                last = time.time() - interval + 1800   # try again in 30 minutes
                record_service_status("backup_scheduler", mode=mode, status="error", error=result.get("error"),
                                      extra={"last_backup": result})

    thread = threading.Thread(target=_loop, name="chobot-backup-scheduler", daemon=True)
    thread.start()
    return True


def list_backups(limit: int = 25) -> dict[str, Any]:
    from utils import db_backup
    return {**db_backup.list_backups(limit=limit), "backup_dir": safe_backup_dir_label()}
