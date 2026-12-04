"""Passport stamps API: daily check-in streak, milestone stamps and passport frames.

    GET /api/user/passport-stamps?date=YYYY-MM-DD    streak, recent days, stamps, frames (awards any now due)
    POST /api/user/passport-stamps/check-in           {"date": "YYYY-MM-DD"} stamp today's passport
    PUT /api/user/passport-stamps/frame               {"frame": "<id>" | null} equip an unlocked frame

`date` is the member's local calendar date; it must be within a day of the server's UTC date.
Rules and storage live in utils/passport_stamps.py.
"""

from __future__ import annotations

import logging

from flask import Blueprint, jsonify, request

from utils import passport_stamps as ps
from utils.database import connect_db

logger = logging.getLogger("PassportStampsAPI")

passport_stamps_bp = Blueprint("passport_stamps", __name__, url_prefix="/api/user/passport-stamps")


def _member() -> tuple[dict | None, str]:
    # Looked up at call time: flask_api imports this module, and tests patch _current_auth_user.
    from api import flask_api

    user = flask_api._current_auth_user()
    if not user or user.get("_internal_secret_auth"):
        return None, ""
    uid = str(user.get("user_id") or user.get("discord_id") or user.get("id") or "").strip()
    return (user, uid) if uid else (None, "")


def _order_ids(user: dict, uid: str) -> list[str]:
    """Every id the member's orders may be filed under (website account, Discord, ...)."""
    try:
        from utils.unified_auth import resolve_all_user_ids

        return list(dict.fromkeys([uid, *resolve_all_user_ids(user)]))
    except Exception as exc:
        logger.debug("Could not resolve linked ids for %s: %s", uid, exc)
        return [uid]


def _unauthorized():
    return jsonify({"ok": False, "error": "Authentication required"}), 401


def _bad_date():
    return jsonify({"ok": False, "error": "date must be today's date as YYYY-MM-DD"}), 400


@passport_stamps_bp.get("")
def get_passport_stamps():
    user, uid = _member()
    if not user:
        return _unauthorized()
    today = ps.parse_day(request.args.get("date"))
    if today is None:
        return _bad_date()

    conn = connect_db()
    try:
        payload, new = ps.refresh(conn, uid, _order_ids(user, uid), today)
        conn.commit()
    except Exception as exc:
        logger.warning("Passport stamps read failed for %s: %s", uid, exc)
        return jsonify({"ok": False, "error": "Could not load your passport stamps"}), 500
    finally:
        conn.close()
    ps.notify_new_stamps(uid, new)
    payload["newStamps"] = [s.id for s in new]
    return jsonify(payload)


@passport_stamps_bp.post("/check-in")
def post_check_in():
    user, uid = _member()
    if not user:
        return _unauthorized()
    if not request.is_json:
        return jsonify({"ok": False, "error": "JSON body required"}), 415
    data = request.get_json(silent=True) or {}
    today = ps.parse_day(data.get("date"))
    if today is None:
        return _bad_date()

    conn = connect_db()
    try:
        result = ps.check_in(conn, uid, today)
        _, frame = ps.load_streak(conn, uid)
        payload, new = ps.refresh(conn, uid, _order_ids(user, uid), today, result.streak, frame)
        conn.commit()
    except Exception as exc:
        logger.warning("Passport check-in failed for %s: %s", uid, exc)
        return jsonify({"ok": False, "error": "Could not stamp your passport"}), 500
    finally:
        conn.close()
    ps.notify_new_stamps(uid, new)
    payload.update({
        "checkedIn": result.checked_in,
        "usedGrace": result.used_grace,
        "earnedTicket": result.earned_ticket,
        "newStamps": [s.id for s in new],
    })
    return jsonify(payload)


@passport_stamps_bp.put("/frame")
def put_frame():
    user, uid = _member()
    if not user:
        return _unauthorized()
    if not request.is_json:
        return jsonify({"ok": False, "error": "JSON body required"}), 415
    data = request.get_json(silent=True) or {}
    frame = data.get("frame")
    if frame is not None and (not isinstance(frame, str) or frame not in ps.FRAMES):
        return jsonify({"ok": False, "error": "Unknown frame"}), 400

    conn = connect_db()
    try:
        if frame is not None and frame not in ps.unlocked_frames(ps.earned_stamps(conn, uid)):
            return jsonify({"ok": False, "error": "Earn the matching stamp to unlock this frame"}), 403
        ps.set_frame(conn, uid, frame)
        conn.commit()
    except Exception as exc:
        logger.warning("Passport frame update failed for %s: %s", uid, exc)
        return jsonify({"ok": False, "error": "Could not change your frame"}), 500
    finally:
        conn.close()
    return jsonify({"ok": True, "equipped": frame})
