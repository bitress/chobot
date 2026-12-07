"""Notices for a whole audience in the website bell: members, staff, admins, owners.

The bell (api/flask_api.api_user_notifications) shows two kinds of notice together:

- personal ones, one row per member, in user_in_app_notifications (utils/member_notices.py,
  utils/ban_identifiers.notify_account);
- audience ones, here: one row in broadcast_notifications however many people see it. Each
  account's notification_cursors row says how far it has read and cleared them.

Audiences nest by role: every signed-in member sees "members"; anyone with Mod Console access
also sees "staff"; full access ("Islander") also sees "admins"; the console owner
(utils.dashboard_access.can_manage_settings) also sees "owners".

Senders: admins from Mod Console > Notifications (api/dashboard.py), and the system itself
(an island down, a database restore finished) through notify_audience(). Never raises: a
notice must not break what it reports on.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Iterable

from sqlalchemy import case, delete, func, select
from sqlalchemy.exc import IntegrityError

from utils.database import connect_db
from utils.db_core import upsert
from utils.db_models import BroadcastNotification as BN
from utils.db_models import NotificationCursor as NC

logger = logging.getLogger(__name__)

MEMBERS = "members"
STAFF = "staff"
ADMINS = "admins"
OWNERS = "owners"
AUDIENCES = (MEMBERS, STAFF, ADMINS, OWNERS)

# Notice kinds the site styles (src/components/nav/NotificationsMenu.tsx)
KINDS = ("info", "update", "event", "alert", "maintenance", "system")

TITLE_MAX = 120
BODY_MAX = 1000
# Bell ids of audience notices: "b_<row id>", apart from personal ones ("notif_...")
BELL_PREFIX = "b_"


def audiences_for(user: dict | None) -> list[str]:
    """The audiences a signed-in website user belongs to, widest first."""
    if not user:
        return []
    out = [MEMBERS]
    # The bot secret names whatever user the caller sent: members' notices only
    if user.get("_internal_secret_auth") or user.get("via_bot"):
        return out
    try:
        from utils.dashboard_access import FULL, can_manage_settings, dashboard_access

        access = dashboard_access(user)
        if access:
            out.append(STAFF)
        if access == FULL:
            out.append(ADMINS)
        if access == FULL and can_manage_settings(user):
            out.append(OWNERS)
    except Exception as exc:
        logger.debug("Could not work out notice audiences: %s", exc)
    return out


def clean_href(href: Any) -> str | None:
    """A page on this site ("/order", "/dashboard/flights?x=1"), or None. No other sites."""
    h = str(href or "").strip()
    if not h or not h.startswith("/") or h.startswith("//") or "\\" in h:
        return None
    if re.search(r"[\s<>\"']", h):
        return None
    return h[:255]


def notify_audience(audience: str, title: str, body: str = "", *, kind: str = "info",
                    href: str | None = None, actor: tuple[str | None, str | None] | None = None,
                    expires_at: int | None = None, dedupe: tuple[str, int] | None = None) -> int | None:
    """Add a notice for everyone in `audience`; returns its id, or None if nothing was added.

    dedupe=(key, seconds): skip it when a notice with that key was sent in the last `seconds`
    (several processes report the same island going down; only one copy is kept).
    """
    if audience not in AUDIENCES:
        logger.warning("Unknown notice audience %r", audience)
        return None
    title = " ".join(str(title or "").split())[:TITLE_MAX]
    if not title:
        return None
    now = int(time.time())
    dedupe_key = None
    try:
        with connect_db() as conn:
            if dedupe:
                base, window = str(dedupe[0])[:100], max(60, int(dedupe[1]))
                bucket = now // window
                recent = conn.run(select(BN.id).where(
                    BN.dedupe_key.in_([f"{base}:{bucket}", f"{base}:{bucket - 1}"]),
                    BN.created_at > now - window,
                ).limit(1)).fetchone()
                if recent:
                    return None
                dedupe_key = f"{base}:{bucket}"
            result = conn.run(BN.__table__.insert().values(
                audience=audience, kind=kind if kind in KINDS else "info", title=title,
                body=str(body or "").strip()[:BODY_MAX], href=clean_href(href),
                created_by=(actor or (None, None))[0], created_by_name=(actor or (None, None))[1],
                created_at=now, expires_at=int(expires_at) if expires_at else None, dedupe_key=dedupe_key,
            ))
            return int(result.lastrowid)
    except IntegrityError:
        return None   # another process sent the same deduplicated notice first
    except Exception as exc:
        logger.warning("Could not add %s notice %r: %s", audience, title, exc)
        return None


def _visible(audiences: Iterable[str], now: int):
    return [BN.audience.in_(list(audiences)), (BN.expires_at.is_(None)) | (BN.expires_at > now)]


def _cursor(conn, user_id: str) -> tuple[int, int]:
    row = conn.run(select(NC.read_through, NC.cleared_through).where(NC.user_id == user_id)).fetchone()
    return (int(row[0]), int(row[1])) if row else (0, 0)


def bell_items(user: dict | None, user_id: str, limit: int = 50) -> list[dict]:
    """The audience notices this user's bell shows, newest first, in the bell's JSON shape."""
    audiences = audiences_for(user)
    if not audiences or not user_id:
        return []
    now = int(time.time())
    with connect_db() as conn:
        read_through, cleared_through = _cursor(conn, user_id)
        rows = conn.run(
            select(BN.id, BN.audience, BN.kind, BN.title, BN.body, BN.href, BN.created_at)
            .where(*_visible(audiences, now), BN.id > cleared_through)
            .order_by(BN.id.desc()).limit(limit)
        ).fetchall()
    return [{
        "id": f"{BELL_PREFIX}{r['id']}",
        "title": r["title"],
        "body": r["body"],
        "type": r["kind"],
        "audience": r["audience"],
        "href": r["href"],
        "read": int(r["id"]) <= read_through,
        "timestamp": int(r["created_at"]) * 1000,
    } for r in rows]


def _newest_id(conn, audiences: list[str]) -> int:
    return int(conn.run(select(func.max(BN.id)).where(BN.audience.in_(audiences))).scalar() or 0)


def _advance(user: dict | None, user_id: str, column: str) -> bool:
    audiences = audiences_for(user)
    if not audiences or not user_id:
        return False
    now = int(time.time())
    T = NC.__table__
    with connect_db() as conn:
        through = _newest_id(conn, audiences)
        if not through:
            return True
        values = {"user_id": user_id, "read_through": 0, "cleared_through": 0, "updated_at": now, column: through}
        # Only ever forward: an older request finishing late can't bring cleared notices back
        conn.run(upsert(NC, values, key=["user_id"], update=lambda new: {
            column: case((new[column] > T.c[column], new[column]), else_=T.c[column]),
            "updated_at": new["updated_at"],
        }))
    return True


def mark_read(user: dict | None, user_id: str) -> bool:
    """Every audience notice this user can see so far counts as read."""
    return _advance(user, user_id, "read_through")


def clear(user: dict | None, user_id: str) -> bool:
    """Hide every audience notice this user can see so far from their bell (others keep theirs)."""
    return _advance(user, user_id, "cleared_through")


# ------------------------------------------------------------------ console (admins)

def list_sent(limit: int = 50, before: int | None = None, audience: str | None = None) -> dict:
    """Notices sent, newest first, for Mod Console > Notifications."""
    limit = min(max(int(limit or 50), 1), 200)
    clauses = []
    if before:
        clauses.append(BN.id < int(before))
    if audience in AUDIENCES:
        clauses.append(BN.audience == audience)
    with connect_db() as conn:
        rows = conn.run(select(BN).where(*clauses).order_by(BN.id.desc()).limit(limit + 1)).fetchall()
    items = [{
        "id": int(r["id"]),
        "audience": r["audience"],
        "kind": r["kind"],
        "title": r["title"],
        "body": r["body"],
        "href": r["href"],
        "created_by": r["created_by"],
        "created_by_name": r["created_by_name"],
        "created_at": int(r["created_at"]),
        "expires_at": int(r["expires_at"]) if r["expires_at"] else None,
        "automatic": bool(r["dedupe_key"]) or not r["created_by"],
    } for r in rows[:limit]]
    return {"items": items, "next_before": items[-1]["id"] if len(rows) > limit and items else None}


def retract(notice_id: int) -> bool:
    """Take a notice out of everyone's bell. True if it existed."""
    with connect_db() as conn:
        return conn.run(delete(BN).where(BN.id == int(notice_id))).rowcount > 0


def prune(older_than_days: int = 90) -> int:
    """Delete audience notices older than this; returns how many."""
    cutoff = int(time.time()) - max(1, int(older_than_days)) * 86400
    with connect_db() as conn:
        return max(conn.run(delete(BN).where(BN.created_at < cutoff)).rowcount, 0)
