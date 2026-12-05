"""Restart-safe bearer tokens shared by API blueprints."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time

from utils.config import Config

logger = logging.getLogger("AuthTokens")

AUTH_TOKEN_TTL = max(int(Config.AUTH_TOKEN_TTL_DAYS or 30), 1) * 86400
_auth_tokens: dict[str, dict] = {}
_auth_tokens_lock = threading.Lock()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# auth_tokens.user_id: the account a session belongs to (the payload's user_id), indexed, so
# revoking a user's sessions is one DELETE instead of parsing every row's user_json.
# Added to existing databases once per process; a failed ALTER (e.g. no privilege) is retried
# at most every 10 minutes, and until then revocation scans user_json as before.
_user_id_column_ready = False
_user_id_column_retry_at = 0.0


def _create_index(conn, name: str, columns: str) -> None:
    """IF NOT EXISTS is SQLite syntax; MySQL rejects it, and rejects a plain CREATE INDEX
    when the index is already there. Either way, one of the two leaves the index in place."""
    for sql in (f"CREATE INDEX IF NOT EXISTS {name} ON auth_tokens ({columns})",
                f"CREATE INDEX {name} ON auth_tokens ({columns})"):
        try:
            conn.execute(sql)
            conn.commit()
            return
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass


def _session_user_id(user_data: dict) -> str | None:
    uid = str((user_data or {}).get("user_id") or "").strip() if isinstance(user_data, dict) else ""
    return uid[:128] or None


def _ensure_auth_token_table(conn) -> None:
    global _user_id_column_ready, _user_id_column_retry_at
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS auth_tokens (
            token_hash VARCHAR(64) PRIMARY KEY,
            user_json TEXT NOT NULL,
            expires_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            user_id VARCHAR(128) DEFAULT NULL
        )
        """
    )
    if _user_id_column_ready or time.time() < _user_id_column_retry_at:
        return
    _user_id_column_retry_at = time.time() + 600
    try:
        conn.execute("SELECT user_id FROM auth_tokens LIMIT 0").fetchall()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE auth_tokens ADD COLUMN user_id VARCHAR(128) DEFAULT NULL")
            conn.commit()
            logger.info("Added auth_tokens.user_id")
        except Exception as exc:
            logger.warning("Could not add auth_tokens.user_id; revocation keeps scanning: %s", exc)
            return
    _create_index(conn, "ix_auth_tokens_expires_at", "expires_at")
    _create_index(conn, "ix_auth_tokens_user_id", "user_id")
    _backfill_user_ids(conn)
    _user_id_column_ready = True


def _backfill_user_ids(conn) -> None:
    """Fill user_id on sessions saved before the column existed."""
    try:
        rows = conn.execute("SELECT token_hash, user_json FROM auth_tokens WHERE user_id IS NULL").fetchall()
        filled = 0
        for row in rows:
            try:
                uid = _session_user_id(json.loads(row["user_json"]))
            except Exception:
                continue
            if uid:
                conn.execute("UPDATE auth_tokens SET user_id = ? WHERE token_hash = ?", (uid, row["token_hash"]))
                filled += 1
        conn.commit()
        if filled:
            logger.info("Backfilled auth_tokens.user_id on %d session(s)", filled)
    except Exception as exc:
        logger.warning("Could not backfill auth_tokens.user_id: %s", exc)


def _save_token(token: str, user_data: dict, expires_at: int) -> None:
    try:
        from utils.database import connect_db

        conn = connect_db()
        try:
            _ensure_auth_token_table(conn)
            conn.execute("DELETE FROM auth_tokens WHERE token_hash = ?", (_token_hash(token),))
            values = (
                _token_hash(token),
                json.dumps(user_data, separators=(",", ":")),
                expires_at,
                int(time.time()),
            )
            if _user_id_column_ready:
                conn.execute(
                    "INSERT INTO auth_tokens (token_hash, user_json, expires_at, created_at, user_id) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (*values, _session_user_id(user_data)),
                )
            else:
                conn.execute(
                    "INSERT INTO auth_tokens (token_hash, user_json, expires_at, created_at) VALUES (?, ?, ?, ?)",
                    values,
                )
            conn.execute("DELETE FROM auth_tokens WHERE expires_at <= ?", (int(time.time()),))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("Could not persist auth token; falling back to memory only: %s", exc)


def _load_token(token: str) -> dict | None:
    try:
        from utils.database import connect_db

        conn = connect_db()
        try:
            _ensure_auth_token_table(conn)
            row = conn.execute(
                "SELECT user_json, expires_at FROM auth_tokens WHERE token_hash = ?",
                (_token_hash(token),),
            ).fetchone()
            if not row:
                return None
            expires_at = int(row["expires_at"])
            if time.time() > expires_at:
                conn.execute("DELETE FROM auth_tokens WHERE token_hash = ?", (_token_hash(token),))
                conn.commit()
                return None
            user = json.loads(row["user_json"])
            with _auth_tokens_lock:
                _auth_tokens[token] = {"user": user, "expires_at": expires_at}
            return user
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("Could not load persisted auth token: %s", exc)
        return None


def make_auth_token(user_data: dict) -> str:
    """Create a restart-safe opaque token for a Discord-authenticated user."""
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    expires_at = now + AUTH_TOKEN_TTL
    with _auth_tokens_lock:
        # Expired tokens are otherwise only dropped when presented again, which most never are.
        for stale in [t for t, e in _auth_tokens.items() if int(e["expires_at"]) < now]:
            _auth_tokens.pop(stale, None)
        _auth_tokens[token] = {"user": user_data, "expires_at": expires_at}
    _save_token(token, user_data, expires_at)
    return token


def get_auth_user(token: str) -> dict | None:
    """Return user dict if token is valid and not expired, else None."""
    if not token:
        return None
    with _auth_tokens_lock:
        entry = _auth_tokens.get(token)
    if entry:
        if time.time() <= int(entry["expires_at"]):
            return entry["user"]
        with _auth_tokens_lock:
            _auth_tokens.pop(token, None)
    return _load_token(token)


def update_auth_user(token: str, user_data: dict) -> None:
    """Replace the user payload for an existing valid token."""
    if not token:
        return
    expires_at: int | None = None
    with _auth_tokens_lock:
        entry = _auth_tokens.get(token)
        if entry and time.time() <= int(entry["expires_at"]):
            expires_at = int(entry["expires_at"])
            entry["user"] = user_data
        elif entry:
            _auth_tokens.pop(token, None)
            return

    if expires_at is None:
        try:
            from utils.database import connect_db

            conn = connect_db()
            try:
                _ensure_auth_token_table(conn)
                row = conn.execute(
                    "SELECT expires_at FROM auth_tokens WHERE token_hash = ?",
                    (_token_hash(token),),
                ).fetchone()
                if not row:
                    return
                expires_at = int(row["expires_at"])
                if time.time() > expires_at:
                    conn.execute("DELETE FROM auth_tokens WHERE token_hash = ?", (_token_hash(token),))
                    conn.commit()
                    return
                with _auth_tokens_lock:
                    _auth_tokens[token] = {"user": user_data, "expires_at": expires_at}
            finally:
                conn.close()
        except Exception as exc:
            logger.debug("Could not load token expiry for auth user update: %s", exc)
            return

    _save_token(token, user_data, expires_at)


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
        row = conn.execute(
            "SELECT unified_user_id FROM user_provider_links WHERE provider = 'discord' AND provider_user_id = ?",
            (user_or_discord_id,),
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
            _ensure_auth_token_table(conn)
            account_ids = _account_ids_for(conn, did)
            if _user_id_column_ready:
                ph = ",".join("?" * len(account_ids))
                hashes = [r["token_hash"] for r in conn.execute(
                    f"SELECT token_hash FROM auth_tokens WHERE user_id IN ({ph})", tuple(account_ids)).fetchall()]
            else:
                hashes = []
                for row in conn.execute("SELECT token_hash, user_json FROM auth_tokens").fetchall():
                    try:
                        if _payload_matches_discord_id(json.loads(row["user_json"]), did):
                            hashes.append(row["token_hash"])
                    except Exception:
                        continue
            for h in hashes:
                conn.execute("DELETE FROM auth_tokens WHERE token_hash = ?", (h,))
            if hashes:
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
            _ensure_auth_token_table(conn)
            conn.execute("DELETE FROM auth_tokens WHERE token_hash = ?", (_token_hash(token),))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("Could not revoke persisted auth token: %s", exc)
