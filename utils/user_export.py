"""GDPR right of access: one JSON archive of everything a member's website account holds.

api/flask_api.py /api/user/export calls build_export(). Rows are read straight from the tables
that are keyed by the member's ids (account id plus every linked login), so a new column shows
up in the archive without changes here. Secrets never leave: token hashes, OAuth tokens and
other members' ids are left out.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterable
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, desc, or_, select

from utils.db_models import (
    OrderBotQueue,
    OrderRating,
    UnifiedAccount,
    UserAchievement,
    UserCaughtCritter,
    UserCheckin,
    UserCustomPreset,
    UserFavoriteIsland,
    UserFriend,
    UserInAppNotification,
    UserItem,
    UserPocketState,
    UserProviderLink,
    UserPublicPassport,
    UserSavedCharacter,
    UserSettings,
    UserTracker,
    WebsiteLoginEvent,
)

EXPORT_VERSION = 1

# (archive key, model, columns to leave out, newest-first column, row cap)
_USER_TABLES: list[tuple[str, Any, set[str], str | None, int | None]] = [
    ("passport", UserPublicPassport, set(), None, None),
    ("characters", UserSavedCharacter, set(), "updated_at", None),
    ("orders", OrderBotQueue, {"guest_token_hash"}, "created_at", None),
    ("order_ratings", OrderRating, set(), "created_at", None),
    ("presets", UserCustomPreset, set(), "updated_at", None),
    ("collection_and_wishlist", UserItem, set(), None, None),
    ("pockets", UserPocketState, set(), None, None),
    ("caught_critters", UserCaughtCritter, set(), None, None),
    ("trackers", UserTracker, set(), None, None),
    ("favorite_islands", UserFavoriteIsland, set(), "created_at", None),
    ("notifications", UserInAppNotification, set(), "timestamp", 500),
    ("settings", UserSettings, set(), None, None),
    ("passport_checkins", UserCheckin, set(), "day", None),
    ("passport_stamps", UserAchievement, set(), "earned_at", None),
    ("sign_in_history", WebsiteLoginEvent, set(), "created_at", 200),
]

# Keys dropped from any parsed provider profile, at any depth
_SECRET_WORDS = ("token", "secret", "password", "refresh", "access_key")

# JSON text columns turned back into JSON so the archive reads cleanly
_JSON_COLUMNS = {"tags", "order_items", "drop_items", "favourite_villagers", "data", "roles", "roles_json"}


def _plain(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def _maybe_json(key: str, value: Any) -> Any:
    if key in _JSON_COLUMNS and isinstance(value, str) and value[:1] in "[{":
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()
                if not any(w in str(k).lower() for w in _SECRET_WORDS)}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def _row(r, skip: Iterable[str] = ()) -> dict:
    out = {}
    for key, value in r.items():
        if key in skip:
            continue
        out[key] = _maybe_json(key, _plain(value))
    return out


def _user_rows(conn, model, ids: list[str], skip: set[str], newest: str | None, cap: int | None) -> list[dict]:
    t = model.__table__
    stmt = select(t).where(t.c.user_id.in_(ids))
    if newest:
        stmt = stmt.order_by(desc(t.c[newest]))
    if cap:
        stmt = stmt.limit(cap)
    return [_row(r, skip) for r in conn.run(stmt).fetchall()]


def _linked_accounts(conn, ids: list[str]) -> tuple[list[dict], list[dict]]:
    """(unified accounts, provider links) for these ids. Profiles are scrubbed of anything secret."""
    L = UserProviderLink.__table__
    links = conn.run(select(L).where(or_(
        L.c.unified_user_id.in_(ids), L.c.provider_user_id.in_(ids), L.c.linked_discord_id.in_(ids),
    ))).fetchall()
    unified_ids = set(ids) | {r["unified_user_id"] for r in links}
    link_rows = []
    for r in links:
        row = _row(r, {"raw_profile_json"})
        raw = r.get("raw_profile_json")
        if raw:
            with contextlib.suppress(ValueError):
                row["provider_profile"] = _scrub(json.loads(raw))
        link_rows.append(row)

    A = UnifiedAccount.__table__
    accounts = [_row(r) for r in conn.run(select(A).where(A.c.unified_user_id.in_(sorted(unified_ids)))).fetchall()]
    return accounts, link_rows


def entitlements(auth_user: dict) -> dict:
    """What the session says this member can use: tiers, roles and staff flags."""
    keys = ("tiers", "sub_tiers", "subscription_tiers", "roles", "role_names", "is_admin", "is_mod",
            "is_booster", "membership", "connected_providers")
    return {k: _scrub(auth_user[k]) for k in keys if k in auth_user}


def build_export(conn, auth_user: dict, ids: list[str], *, friends: list[str] | None = None) -> dict:
    """The whole archive. `ids` are every id the account's rows can be stored under."""
    ids = [i for i in dict.fromkeys(str(i).strip() for i in ids) if i]
    accounts, links = _linked_accounts(conn, ids)
    out: dict[str, Any] = {
        "export_version": EXPORT_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "account": {
            "user_id": auth_user.get("user_id"),
            "username": auth_user.get("username"),
            "email": auth_user.get("email"),
            "sign_in_provider": auth_user.get("provider"),
            "linked_ids": ids,
            "accounts": accounts,
            "linked_sign_ins": links,
        },
        "entitlements": entitlements(auth_user),
    }
    for key, model, skip, newest, cap in _USER_TABLES:
        out[key] = _user_rows(conn, model, ids, skip, newest, cap)

    # Friends are other members: their names, never their account ids
    following = conn.run(select(UserFriend.created_at).where(UserFriend.user_id.in_(ids))).fetchall()
    out["friends"] = {"count": len(following), "names": sorted(friends or [])}
    return out


def delete_exported_user_data(conn, ids: list[str]) -> None:
    """Delete the account-owned rows from every table included in the member's export."""
    ids = [i for i in dict.fromkeys(str(i).strip() for i in ids) if i]
    if not ids:
        return
    for _key, model, _skip, _newest, _cap in _USER_TABLES:
        conn.run(delete(model).where(model.user_id.in_(ids)))
