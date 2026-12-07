"""Restart-safe bearer tokens shared by API blueprints."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time

from sqlalchemy import delete, insert, select, update

from utils.config import Config
from utils.db_models import AuthToken, UserProviderLink

T = AuthToken.__table__
LINKS = UserProviderLink.__table__

logger = logging.getLogger("AuthTokens")

AUTH_TOKEN_TTL = max(int(Config.AUTH_TOKEN_TTL_DAYS or 30), 1) * 86400
_auth_tokens: dict[str, dict] = {}
_auth_tokens_lock = threading.Lock()
# How long this process trusts its in-memory copy of a session before asking the database again.
# Revocations happen in other processes too (the Discord bot ends a banned user's sessions); they
# only delete the row, so this bounds how long a revoked token keeps working here.
MEMORY_TRUST_SECONDS = 60


class _TokenStoreUnavailable(Exception):
    """The database could not be asked; distinct from "no such token"."""


def _remember(token: str, user: dict, expires_at: int) -> None:
    with _auth_tokens_lock:
        _auth_tokens[token] = {"user": user, "expires_at": expires_at, "seen_at": time.time()}


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# auth_tokens.user_id: the account a session belongs to (the payload's user_id), indexed, so
# revoking a user's sessions is one DELETE instead of parsing every row's user_json.


def _session_user_id(user_data: dict) -> str | None:
    uid = str((user_data or {}).get("user_id") or "").strip() if isinstance(user_data, dict) else ""
    return uid[:128] or None


def _delete_token(token: str):
    return delete(T).where(T.c.token_hash == _token_hash(token))


def _save_token(token: str, user_data: dict, expires_at: int) -> None:
    try:
        from utils.database import connect_db

        conn = connect_db()
        try:
            conn.run(_delete_token(token))
            conn.run(insert(T).values(
                token_hash=_token_hash(token),
                user_json=json.dumps(user_data, separators=(",", ":")),
                expires_at=expires_at,
                created_at=int(time.time()),
                user_id=_session_user_id(user_data),
            ))
            conn.run(delete(T).where(T.c.expires_at <= int(time.time())))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("Could not persist auth token; falling back to memory only: %s", exc)


def _load_token(token: str) -> dict | None:
    """The stored session, or None if there is none. Raises _TokenStoreUnavailable when the
    database can't be asked, so a caller can tell an outage from a revoked token."""
    try:
        from utils.database import connect_db

        conn = connect_db()
        try:
            row = conn.run(
                select(T.c.user_json, T.c.expires_at).where(T.c.token_hash == _token_hash(token))
            ).fetchone()
            if not row:
                return None
            expires_at = int(row["expires_at"])
            if time.time() > expires_at:
                conn.run(_delete_token(token))
                conn.commit()
                return None
            user = json.loads(row["user_json"])
            _remember(token, user, expires_at)
            return user
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("Could not load persisted auth token: %s", exc)
        raise _TokenStoreUnavailable(str(exc)) from exc


def make_auth_token(user_data: dict) -> str:
    """Create a restart-safe opaque token for a Discord-authenticated user."""
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    expires_at = now + AUTH_TOKEN_TTL
    with _auth_tokens_lock:
        # Expired tokens are otherwise only dropped when presented again, which most never are.
        for stale in [t for t, e in _auth_tokens.items() if int(e["expires_at"]) < now]:
            _auth_tokens.pop(stale, None)
    _remember(token, user_data, expires_at)
    _save_token(token, user_data, expires_at)
    return token


def get_auth_user(token: str) -> dict | None:
    """Return user dict if token is valid and not expired, else None."""
    if not token:
        return None
    now = time.time()
    with _auth_tokens_lock:
        entry = _auth_tokens.get(token)
    if entry and now > int(entry["expires_at"]):
        with _auth_tokens_lock:
            _auth_tokens.pop(token, None)
        entry = None
    if entry and now - float(entry.get("seen_at") or 0) < MEMORY_TRUST_SECONDS:
        return entry["user"]
    try:
        user = _load_token(token)
    except _TokenStoreUnavailable:
        # Database outage: keep a session this process already knew rather than sign everyone out
        return entry["user"] if entry else None
    if user is None:
        with _auth_tokens_lock:
            _auth_tokens.pop(token, None)  # revoked elsewhere (e.g. the bot ended it on a ban)
    return user


def update_auth_user(token: str, user_data: dict) -> None:
    """Replace the user payload of an existing, still-stored token.

    Updates the row in place and never re-creates it: a token another process revoked (deleted)
    must stay revoked, even if this process still holds a copy in memory."""
    if not token:
        return
    with _auth_tokens_lock:
        entry = _auth_tokens.get(token)
    if entry and time.time() > int(entry["expires_at"]):
        with _auth_tokens_lock:
            _auth_tokens.pop(token, None)
        return
    try:
        from utils.database import connect_db

        conn = connect_db()
        try:
            row = conn.run(select(T.c.expires_at).where(T.c.token_hash == _token_hash(token))).fetchone()
            if not row or time.time() > int(row["expires_at"]):
                if row:
                    conn.run(_delete_token(token))
                    conn.commit()
                with _auth_tokens_lock:
                    _auth_tokens.pop(token, None)
                return
            conn.run(update(T).where(T.c.token_hash == _token_hash(token)).values(
                user_json=json.dumps(user_data, separators=(",", ":")),
                user_id=_session_user_id(user_data),
            ))
            conn.commit()
            _remember(token, user_data, int(row["expires_at"]))
        finally:
            conn.close()
    except Exception as exc:
        # Database outage: update the copy this process holds, if any; the row catches up later
        logger.debug("Could not persist auth user update: %s", exc)
        if entry:
            _remember(token, user_data, int(entry["expires_at"]))


def _payload_matches_discord_id(user: dict, discord_id: str) -> bool:
    if not isinstance(user, dict):
        return False
    discord_acc = (user.get("connected_accounts") or {}).get("discord") or {}
    candidates = (
        user.get("discord_id"),
        user.get("user_id"),
        user.get("id"),
        discord_acc.get("id") if isinstance(discord_acc, dict) else None,
    )
    return any(str(c or "").strip() == discord_id for c in candidates)


def _account_ids_for(conn, user_or_discord_id: str) -> set[str]:
    """The id itself (an account id, or a Discord-first account's snowflake) plus the account
    its Discord link belongs to, which differs when the account began on Patreon or Twitch."""
    ids = {user_or_discord_id}
    try:
        row = conn.run(
            select(LINKS.c.unified_user_id)
            .where(LINKS.c.provider == "discord", LINKS.c.provider_user_id == user_or_discord_id)
        ).fetchone()
        if row and row["unified_user_id"]:
            ids.add(str(row["unified_user_id"]))
    except Exception:
        try:
            conn.rollback()  # no links table yet: the id alone
        except Exception:
            pass
    return ids


def revoke_user_auth_tokens(discord_id: int | str) -> int:
    """Revoke every website session of this account, given its account id or its Discord id.
    Returns the count."""
    did = str(discord_id or "").strip()
    if not did:
        return 0
    revoked_in_db = 0
    account_ids = {did}
    try:
        from utils.database import connect_db

        conn = connect_db()
        try:
            account_ids = _account_ids_for(conn, did)
            hashes = [r["token_hash"] for r in conn.run(
                select(T.c.token_hash).where(T.c.user_id.in_(account_ids))).fetchall()]
            if hashes:
                conn.run(delete(T).where(T.c.token_hash.in_(hashes)))
                conn.commit()
            revoked_in_db = len(hashes)
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("Could not revoke persisted auth tokens for %s: %s", did, exc)
    # The in-process cache goes too, even when the database could not be reached
    revoked_in_memory = 0
    with _auth_tokens_lock:
        for tok in [t for t, e in _auth_tokens.items()
                    if _session_user_id(e.get("user")) in account_ids
                    or _payload_matches_discord_id(e.get("user"), did)]:
            _auth_tokens.pop(tok, None)
            revoked_in_memory += 1
    return max(revoked_in_db, revoked_in_memory)


def revoke_auth_token(token: str) -> None:
    """Remove a token from memory and persistent storage."""
    if not token:
        return
    with _auth_tokens_lock:
        _auth_tokens.pop(token, None)
    try:
        from utils.database import connect_db

        conn = connect_db()
        try:
            conn.run(_delete_token(token))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("Could not revoke persisted auth token: %s", exc)
