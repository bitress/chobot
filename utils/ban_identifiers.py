"""What a ban covers besides the banned account, so a new account can't walk around it.

A website Ban (user_moderation_status, action_type BAN) records the banned person's
identifiers here: their Discord, Patreon and Twitch IDs, verified emails, and in-game names
(saved characters + the flight's IGN). While the ban is active (is_active, not expired; Undo
and Pardon end it), the identifiers are used to:

- refuse a Patreon/Twitch sign-in into any *other* account (api/provider_login.py);
- flag a flight whose IGN belongs to a banned person but matched someone else
  (verdict "banned_identity", bots/flight_logger.py and the web auto-check);
- flag saving a banned IGN to a passport (api/flask_api.py user characters).

The banned account itself can still sign in: it sees its ban notice, and the ban already
blocks its Dodo reveals.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Iterable, Optional

from utils.database import connect_db
from utils.helpers import clean_text

logger = logging.getLogger("BanIdentifiers")

KINDS = ("discord", "patreon", "twitch", "email", "ign")
_table_ready = False


def _ensure_table(conn) -> None:
    global _table_ready
    if _table_ready:
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS moderation_ban_identifiers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            status_id BIGINT NOT NULL,
            account_id VARCHAR(128) NOT NULL DEFAULT '',
            kind VARCHAR(16) NOT NULL,
            value VARCHAR(255) NOT NULL,
            created_at BIGINT NOT NULL
        )
        """
    )
    for ddl in (
        "CREATE INDEX IF NOT EXISTS ix_ban_ident_kind_value ON moderation_ban_identifiers (kind, value)",
        "CREATE INDEX IF NOT EXISTS ix_ban_ident_status ON moderation_ban_identifiers (status_id)",
    ):
        try:
            conn.execute(ddl)
        except Exception:
            pass  # MySQL has no IF NOT EXISTS for indexes: already there
    conn.commit()
    _table_ready = True


def ensure_ready() -> None:
    """Create the table on a connection of its own. Call before opening a write transaction
    that will record identifiers: on SQLite, creating it while that transaction holds the
    write lock would wait out the busy timeout and fail."""
    if _table_ready:
        return
    try:
        with connect_db() as conn:
            _ensure_table(conn)
    except Exception as exc:
        logger.warning("Could not create moderation_ban_identifiers: %s", exc)


def normalize(kind: str, value: Any) -> str:
    s = str(value or "").strip()
    if kind == "email":
        return s.lower()
    if kind == "ign":
        return clean_text(s)
    return s


def _pairs(pairs: Iterable[tuple[str, Any]]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for kind, value in pairs:
        v = normalize(kind, value)
        if kind in KINDS and v and (kind, v) not in out:
            out.append((kind, v))
    return out


def account_ids(user_or_id: Any) -> list[str]:
    """Every ID of an account (unified ID, Discord/Patreon/Twitch IDs), for 'same person' checks."""
    from utils.unified_auth import resolve_all_user_ids
    try:
        return [str(i) for i in resolve_all_user_ids(user_or_id) if i]
    except Exception:
        return [str(user_or_id)] if user_or_id and not isinstance(user_or_id, dict) else []


def collect(user_id: Any = None, discord_id: Any = None, ign: Optional[str] = None) -> tuple[str, list[tuple[str, str]]]:
    """(account_id, identifiers) of the person behind a ban target."""
    from utils.website_identity import load_website_account

    pairs: list[tuple[str, Any]] = []
    account = None
    for candidate in (user_id, discord_id):
        if candidate:
            account = load_website_account(candidate)
            if account:
                break
    account_id = str((account or {}).get("user_id") or user_id or discord_id or "")
    if discord_id:
        pairs.append(("discord", discord_id))
    if str(user_id or "").isdigit():
        pairs.append(("discord", user_id))
    if account:
        if account.get("email"):
            pairs.append(("email", account["email"]))
        for provider, acc in (account.get("connected_accounts") or {}).items():
            if not isinstance(acc, dict):
                continue
            if provider in ("discord", "patreon", "twitch") and acc.get("id"):
                pairs.append((provider, acc["id"]))
            if acc.get("email"):
                pairs.append(("email", acc["email"]))
    if ign:
        pairs.append(("ign", ign))

    ids = account_ids(account or account_id) if (account or account_id) else []
    if ids:
        try:
            with connect_db() as conn:
                ph = ",".join("?" for _ in ids)
                for row in conn.execute(
                    f"SELECT ign FROM user_saved_characters WHERE user_id IN ({ph}) AND TRIM(ign) != ''", ids,
                ).fetchall():
                    pairs.append(("ign", row[0]))
        except Exception as exc:
            logger.debug("Saved characters lookup failed for %s: %s", account_id, exc)
    return account_id, _pairs(pairs)


def record(conn, status_id: Any, user_id: Any = None, discord_id: Any = None, ign: Optional[str] = None) -> int:
    """Store the identifiers of a new BAN row. Uses the caller's connection (same transaction)."""
    if not status_id:
        return 0
    if not _table_ready:
        return 0  # callers run ensure_ready() before their transaction (see there)
    account_id, pairs = collect(user_id, discord_id, ign)
    now = int(time.time())
    for kind, value in pairs:
        conn.execute(
            "INSERT INTO moderation_ban_identifiers (status_id, account_id, kind, value, created_at) VALUES (?, ?, ?, ?, ?)",
            (int(status_id), account_id, kind, value[:255], now),
        )
    return len(pairs)


def active_match(pairs: Iterable[tuple[str, Any]], exclude_ids: Iterable[str] = ()) -> Optional[dict]:
    """The active ban one of these identifiers belongs to, unless that ban is on one of
    exclude_ids (the account being checked: its own ban is not evasion)."""
    norm = _pairs(pairs)
    if not norm:
        return None
    excluded = {str(i) for i in exclude_ids if i}
    where = " OR ".join("(b.kind = ? AND b.value = ?)" for _ in norm)
    params: list[Any] = [v for pair in norm for v in pair]
    try:
        with connect_db() as conn:
            _ensure_table(conn)
            rows = conn.execute(
                f"""
                SELECT b.status_id, b.account_id, b.kind, b.value, s.user_id, s.discord_id, s.reason, s.created_at
                FROM moderation_ban_identifiers b
                JOIN user_moderation_status s ON s.id = b.status_id
                WHERE s.is_active = 1 AND s.action_type = 'BAN'
                  AND (s.expires_at IS NULL OR s.expires_at > ?)
                  AND ({where})
                ORDER BY s.created_at DESC
                """,
                [int(time.time()), *params],
            ).fetchall()
    except Exception as exc:
        logger.warning("Ban identifier lookup failed: %s", exc)
        return None
    for r in rows:
        owners = {str(r[1] or ""), str(r[4] or ""), str(r[5] or "")} - {""}
        if owners & excluded:
            continue
        return {
            "status_id": r[0], "account_id": r[1], "kind": r[2], "value": r[3],
            "user_id": r[4], "discord_id": r[5], "reason": r[6], "banned_at": r[7],
        }
    return None


def banned_ign_hit(ign: str, exclude: Any = None) -> Optional[dict]:
    """The active ban of someone else whose in-game names include this IGN."""
    return active_match([("ign", ign)], account_ids(exclude) if exclude else ())


def banned_identity_detail(hit: dict, ign: str, member: Optional[dict] = None, found_via: Optional[str] = None) -> dict:
    """Flight verdict detail for a flight whose IGN belongs to a banned person."""
    banned = hit.get("account_id") or hit.get("user_id") or hit.get("discord_id") or "unknown"
    detail = {
        "reason": f"IGN {ign!r} belongs to a banned member ({banned}); this may be ban evasion",
        "banned_account": banned,
        "ban_status_id": hit.get("status_id"),
        "ban_reason": hit.get("reason"),
        "found_via": found_via,
    }
    if member:
        detail["member"] = member
    return detail


# ── On-site notices (members without Discord get no DM) ─────────────────────────────

def notify_account(user_id: Any, title: str, body: str = "", ntype: str = "info") -> bool:
    """Add a notice to the account's bell (user_in_app_notifications; the site syncs it)."""
    import secrets

    uid = str(user_id or "").strip()
    if not uid:
        return False
    try:
        with connect_db() as conn:
            conn.execute(
                "INSERT INTO user_in_app_notifications (id, user_id, title, body, type, is_read, timestamp) "
                "VALUES (?, ?, ?, ?, ?, 0, ?)",
                (f"notif_{int(time.time() * 1000)}_{secrets.token_hex(4)}", uid, title[:255], body, ntype[:32],
                 int(time.time() * 1000)),
            )
            conn.commit()
        return True
    except Exception as exc:
        logger.warning("Could not add notice for %s: %s", uid, exc)
        return False
