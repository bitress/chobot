"""Patreon and Twitch sign-in: OAuth calls, the paid check, and re-checking linked tiers.

Who may sign in: any Patreon or Twitch account. Without a paid pledge / sub it is a free account
(no tier). PAID_SIGNIN_ONLY lists providers whose first sign-in needs one (none right now).
- Patreon tier: an active patron of our campaign whose entitled amount is above $0. Someone who
  wasn't a member at sign-in has no member ID to re-check: a later pledge shows up when they
  sign in with Patreon again (the site's "Check pledge" button).
- Twitch tier: any sub to our channel, Prime included, is ChoTato Club; a later sub shows up at
  the next re-check.

Re-checks run while the session is in use (api/flask_api.py _refresh_auth_user):
- Patreon by member ID with the creator token (PATREON_TOKEN), so no patron tokens are stored.
- Twitch only works with the viewer's own token, so its refresh token is stored encrypted:
  with TOKEN_ENC_KEY when set, otherwise with a key derived from FLASK_SECRET_KEY / DASHBOARD_SECRET.
"""

from __future__ import annotations

import logging
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Optional

import requests

from utils.config import Config
from utils.database import connect_db

logger = logging.getLogger("ProviderAuth")

TIMEOUT = 10
PATREON_AUTHORIZE_URL = "https://www.patreon.com/oauth2/authorize"
PATREON_TOKEN_URL = "https://www.patreon.com/api/oauth2/token"
PATREON_IDENTITY_URL = "https://www.patreon.com/api/oauth2/v2/identity"
TWITCH_AUTHORIZE_URL = "https://id.twitch.tv/oauth2/authorize"
TWITCH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
TWITCH_API = "https://api.twitch.tv/helix"

PATREON_SCOPES = "identity identity[email] identity.memberships"
TWITCH_SCOPES = "user:read:subscriptions user:read:email"

TWITCH_SUB_TIER = "ChoTato Club"
# Providers whose first sign-in needs a paid pledge / sub (else ?error=not_paid). Empty: every
# Patreon / Twitch account may sign in, as a free account until it pledges / subscribes.
PAID_SIGNIN_ONLY: frozenset[str] = frozenset()
# Patreon tiers map to these site tiers (through the tier's Discord role, else its title)
PATREON_TIER_NAMES = ("ChoSoup", "ChoColate", "ChoFries")


class ProviderError(Exception):
    """The provider rejected the request (bad code, revoked token...)."""


class ProviderUnavailable(ProviderError):
    """The provider could not be reached or answered 5xx / 429: nothing is known."""


class TokenRevoked(ProviderError):
    """The viewer's stored refresh token was rejected as invalid (they disconnected the app)."""


@dataclass
class ProviderIdentity:
    provider: str
    provider_user_id: str
    username: str
    avatar: str = ""
    email: Optional[str] = None  # only a verified email (it can link an existing account)
    tiers: list[str] = field(default_factory=list)
    paid: bool = False
    external_ref: Optional[str] = None  # Patreon member ID
    discord_id: Optional[str] = None  # Discord connected on Patreon
    refresh_token: Optional[str] = None  # Twitch
    raw: dict = field(default_factory=dict)


def configured(provider: str) -> bool:
    if provider == "patreon":
        return bool(Config.PATREON_CLIENT_ID and Config.PATREON_CLIENT_SECRET)
    if provider == "twitch":
        return bool(Config.TWITCH_CLIENT_ID and Config.TWITCH_CLIENT_SECRET and Config.TWITCH_BROADCASTER_ID)
    return False


def _http(method: str, url: str, **kwargs) -> requests.Response:
    try:
        resp = requests.request(method, url, timeout=TIMEOUT, **kwargs)
    except requests.RequestException as exc:
        raise ProviderUnavailable(f"{url.split('?')[0]}: {exc.__class__.__name__}") from exc
    if resp.status_code >= 500 or resp.status_code == 429:
        raise ProviderUnavailable(f"{url.split('?')[0]}: HTTP {resp.status_code}")
    return resp


def _json_or_error(resp: requests.Response, what: str) -> dict:
    if resp.status_code >= 400:
        raise ProviderError(f"{what}: HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError as exc:
        raise ProviderError(f"{what}: bad JSON") from exc


# ── Patreon ─────────────────────────────────────────────────────────────────────

def patreon_authorize_url(state: str, redirect_uri: str) -> str:
    return PATREON_AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "client_id": Config.PATREON_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": PATREON_SCOPES,
        "state": state,
    })


def patreon_exchange_code(code: str, redirect_uri: str) -> str:
    resp = _http("POST", PATREON_TOKEN_URL, data={
        "code": code,
        "grant_type": "authorization_code",
        "client_id": Config.PATREON_CLIENT_ID,
        "client_secret": Config.PATREON_CLIENT_SECRET,
        "redirect_uri": redirect_uri,
    })
    token = _json_or_error(resp, "Patreon token").get("access_token")
    if not token:
        raise ProviderError("Patreon token: no access_token")
    return token


def _campaign_id() -> str:
    cid = str(getattr(Config, "PATREON_CAMPAIGN_ID", "") or "").strip()
    if cid:
        return cid
    from utils.patreon import patreon
    return str(patreon.campaign_id())


def patreon_tier_names(tier_ids: list[str], titles: dict[str, str]) -> list[str]:
    """Site tiers for Patreon tier IDs: the tier's Discord role when Patreon gives one, else
    the old title match ("ChoSoup ..." -> ChoSoup)."""
    from utils.unified_auth import ROLE_ID_TO_TIER_NAME

    role_ids_by_tier: dict[str, list[str]] = {}
    try:
        from utils.patreon import patreon
        for t in patreon.tiers(published_only=False):
            role_ids_by_tier[str(t.get("id"))] = [str(r) for r in (t.get("discord_role_ids") or [])]
    except Exception as exc:
        logger.debug("Patreon tier list unavailable, matching by title: %s", exc)

    names: list[str] = []
    for tid in tier_ids:
        found = [ROLE_ID_TO_TIER_NAME[r] for r in role_ids_by_tier.get(str(tid), []) if r in ROLE_ID_TO_TIER_NAME]
        found = [n for n in found if n in PATREON_TIER_NAMES]
        if not found:
            title = (titles.get(str(tid)) or "").lower()
            found = [n for n in PATREON_TIER_NAMES if n.lower() in title]
        names.extend(found)
    names = list(dict.fromkeys(names))
    return names


def _patreon_paid(member_attrs: dict) -> bool:
    try:
        cents = int(member_attrs.get("currently_entitled_amount_cents") or 0)
    except (TypeError, ValueError):
        cents = 0
    return member_attrs.get("patron_status") == "active_patron" and cents > 0


def patreon_identity(access_token: str) -> ProviderIdentity:
    params = {
        "include": "memberships,memberships.campaign,memberships.currently_entitled_tiers",
        "fields[user]": "first_name,vanity,image_url,email,is_email_verified,social_connections",
        "fields[member]": "patron_status,currently_entitled_amount_cents,last_charge_status",
        "fields[tier]": "title,amount_cents",
    }
    resp = _http("GET", PATREON_IDENTITY_URL, params=params, headers={"Authorization": f"Bearer {access_token}"})
    body = _json_or_error(resp, "Patreon identity")
    data = body.get("data") or {}
    attrs = data.get("attributes") or {}
    pid = str(data.get("id") or "")
    if not pid:
        raise ProviderError("Patreon identity: no user id")

    included = body.get("included") or []
    titles = {str(i.get("id")): (i.get("attributes") or {}).get("title") or "" for i in included if i.get("type") == "tier"}
    campaign = _campaign_id()
    member = None
    for inc in included:
        if inc.get("type") != "member":
            continue
        camp = (((inc.get("relationships") or {}).get("campaign") or {}).get("data") or {}).get("id")
        if str(camp) == campaign:
            member = inc
            break

    tiers: list[str] = []
    paid = False
    member_id = None
    if member:
        member_id = str(member.get("id") or "") or None
        m_attrs = member.get("attributes") or {}
        paid = _patreon_paid(m_attrs)
        tier_refs = (((member.get("relationships") or {}).get("currently_entitled_tiers") or {}).get("data")) or []
        if paid:
            tiers = patreon_tier_names([str(t.get("id")) for t in tier_refs], titles)
            if not tiers:
                logger.warning("Patreon %s is a paid patron but no tier maps to a site tier", pid)

    discord = ((attrs.get("social_connections") or {}).get("discord") or {})
    discord_id = str(discord.get("user_id")) if discord.get("user_id") else None
    # Patreon's full name is usually a real name: show the vanity name or first name only
    name = (attrs.get("vanity") or attrs.get("first_name") or "").strip() or f"Patron {pid[-4:]}"
    return ProviderIdentity(
        provider="patreon",
        provider_user_id=pid,
        username=name[:64],
        avatar=attrs.get("image_url") or "",
        email=(attrs.get("email") or None) if attrs.get("is_email_verified") else None,
        tiers=tiers,
        paid=paid,
        external_ref=member_id,
        discord_id=discord_id,
        raw={"id": pid, "vanity": attrs.get("vanity"), "member_id": member_id, "discord_id": discord_id},
    )


def patreon_recheck(member_id: str) -> list[str]:
    """Current site tiers of a campaign member ([] = not paid). Raises ProviderUnavailable."""
    from utils.patreon import PatreonError, patreon
    try:
        m = patreon.member(str(member_id))
    except PatreonError as exc:
        if exc.status in (404, 410):
            return []  # left the campaign
        raise ProviderUnavailable(f"Patreon member: {exc.status}") from exc
    except requests.RequestException as exc:
        raise ProviderUnavailable(f"Patreon member: {exc.__class__.__name__}") from exc
    if not _patreon_paid(m):
        return []
    tiers = m.get("tiers") or []
    return patreon_tier_names(
        [str(t.get("id")) for t in tiers],
        {str(t.get("id")): t.get("title") or "" for t in tiers},
    )


# ── Twitch ──────────────────────────────────────────────────────────────────────

def twitch_authorize_url(state: str, redirect_uri: str) -> str:
    return TWITCH_AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "client_id": Config.TWITCH_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": TWITCH_SCOPES,
        "state": state,
    })


def _twitch_token(data: dict) -> dict:
    resp = _http("POST", TWITCH_TOKEN_URL, data={
        "client_id": Config.TWITCH_CLIENT_ID,
        "client_secret": Config.TWITCH_CLIENT_SECRET,
        **data,
    })
    if data.get("grant_type") == "refresh_token" and resp.status_code >= 400:
        try:
            message = str((resp.json() or {}).get("message") or "")
        except ValueError:
            message = ""
        if resp.status_code == 400 and "refresh token" in message.lower():
            raise TokenRevoked(f"Twitch token: {message}")
        # Anything else (bad client id/secret, Twitch-side trouble) says nothing about the
        # viewer: never drop their tier or token over it
        raise ProviderUnavailable(f"Twitch token refresh: HTTP {resp.status_code} {message[:80]}")
    body = _json_or_error(resp, "Twitch token")
    if not body.get("access_token"):
        raise ProviderError("Twitch token: no access_token")
    return body


def twitch_exchange_code(code: str, redirect_uri: str) -> dict:
    return _twitch_token({"code": code, "grant_type": "authorization_code", "redirect_uri": redirect_uri})


def _twitch_headers(access_token: str) -> dict:
    return {"Authorization": f"Bearer {access_token}", "Client-Id": Config.TWITCH_CLIENT_ID}


def twitch_is_subscribed(access_token: str, twitch_user_id: str) -> bool:
    resp = _http(
        "GET", f"{TWITCH_API}/subscriptions/user",
        params={"broadcaster_id": Config.TWITCH_BROADCASTER_ID, "user_id": twitch_user_id},
        headers=_twitch_headers(access_token),
    )
    if resp.status_code == 404:
        return False  # "has no subscription to the broadcaster"
    body = _json_or_error(resp, "Twitch subscription")
    return bool(body.get("data"))


def twitch_identity(token_body: dict) -> ProviderIdentity:
    access_token = token_body["access_token"]
    resp = _http("GET", f"{TWITCH_API}/users", headers=_twitch_headers(access_token))
    items = _json_or_error(resp, "Twitch user").get("data") or []
    if not items:
        raise ProviderError("Twitch user: empty")
    item = items[0]
    tid = str(item.get("id") or "")
    if not tid:
        raise ProviderError("Twitch user: no id")
    paid = twitch_is_subscribed(access_token, tid)
    return ProviderIdentity(
        provider="twitch",
        provider_user_id=tid,
        username=(item.get("display_name") or item.get("login") or f"Twitch {tid[-4:]}")[:64],
        avatar=item.get("profile_image_url") or "",
        # Twitch does not say whether the email is verified, so it never links accounts
        email=None,
        tiers=[TWITCH_SUB_TIER] if paid else [],
        paid=paid,
        refresh_token=token_body.get("refresh_token"),
        raw={"id": tid, "login": item.get("login")},
    )


class TokenUnavailable(Exception):
    """No stored token to re-check with (TOKEN_ENC_KEY unset, or never stored)."""


def twitch_recheck(twitch_user_id: str) -> list[str]:
    """Current site tier of a linked Twitch account. Raises TokenUnavailable / ProviderUnavailable."""
    refresh = load_refresh_token("twitch", twitch_user_id)
    if not refresh:
        raise TokenUnavailable("no stored Twitch token")
    try:
        body = _twitch_token({"grant_type": "refresh_token", "refresh_token": refresh})
    except TokenRevoked:
        # The viewer disconnected the app on Twitch: the sub can't be confirmed any more
        delete_refresh_token("twitch", twitch_user_id)
        logger.info("Twitch %s refresh token rejected; dropping its tier", twitch_user_id)
        return []
    if body.get("refresh_token") and body["refresh_token"] != refresh:
        save_refresh_token("twitch", twitch_user_id, body["refresh_token"])
    return [TWITCH_SUB_TIER] if twitch_is_subscribed(body["access_token"], twitch_user_id) else []


# ── Re-checking linked tiers ─────────────────────────────────────────────────────

@dataclass
class TierRefresh:
    # Providers that could not be re-checked (unreachable): their stored tier is left as it was
    failed: set[str] = field(default_factory=set)
    # Oldest confirmation among the links that can be re-checked; None when none can be
    # (Twitch without TOKEN_ENC_KEY, Patreon login that was never a campaign member)
    confirmed_at: Optional[int] = None


def _recheckable(provider: str, link: dict) -> bool:
    if provider == "patreon":
        return bool(link.get("external_ref"))
    return bool(load_refresh_token(provider, str(link.get("provider_user_id") or "")))


def refresh_linked_tiers(unified_user_id: str, *, force: bool = False) -> TierRefresh:
    """Re-check the account's Patreon/Twitch links whose tier is due (all of them with force),
    and write the result onto each link."""
    from utils.unified_auth import PAID_PROVIDERS, get_account_links, set_link_tiers

    result = TierRefresh()
    confirmations: list[int] = []
    every = int(getattr(Config, "PROVIDER_TIER_REFRESH_SECONDS", 1800) or 1800)
    now = int(time.time())
    for link in get_account_links(unified_user_id):
        provider = str(link.get("provider") or "").lower()
        if provider not in PAID_PROVIDERS or not _recheckable(provider, link):
            continue
        pid = str(link.get("provider_user_id") or "")
        last = int(link.get("tier_checked_at") or 0)
        if not force and now - last < every:
            confirmations.append(last)
            continue
        try:
            if provider == "patreon":
                tiers = patreon_recheck(str(link["external_ref"]))
            else:
                tiers = twitch_recheck(pid)
        except TokenUnavailable:
            continue
        except Exception as exc:
            logger.warning("Could not re-check %s link %s: %s", provider, pid, exc)
            result.failed.add(provider)
            confirmations.append(last)
            continue
        set_link_tiers(provider, pid, tiers, checked_at=now)
        confirmations.append(now)
    result.confirmed_at = min(confirmations) if confirmations else None
    return result


# ── Encrypted refresh tokens ─────────────────────────────────────────────────────

_tables_ready = False


_fernet_cache: dict[str, Any] = {}
_HKDF_INFO = b"chobot provider refresh tokens v1"


def _derived_key() -> Optional[bytes]:
    """A Fernet key derived from the server secret chobot already has, so TOKEN_ENC_KEY needs no
    setup. Only from a configured secret (FLASK_SECRET_KEY, else DASHBOARD_SECRET): Config's
    random per-process fallback would change the key on every restart. Changing that secret
    makes stored tokens unreadable: those Twitch tiers then last until the next sign-in."""
    import base64
    secret = (getattr(Config, "_FLASK_SECRET_ENV", "") or getattr(Config, "DASHBOARD_SECRET", "") or "").strip()
    if not secret:
        return None
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    raw = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO).derive(secret.encode("utf-8"))
    return base64.urlsafe_b64encode(raw)


def _fernet():
    """Fernet for stored refresh tokens: TOKEN_ENC_KEY when set, else derived from the server secret."""
    explicit = (getattr(Config, "TOKEN_ENC_KEY", "") or "").strip()
    cache_key = f"explicit:{explicit}" if explicit else "derived"
    if cache_key in _fernet_cache:
        return _fernet_cache[cache_key]
    f = None
    try:
        from cryptography.fernet import Fernet
        if explicit:
            f = Fernet(explicit.encode("utf-8"))
        else:
            key = _derived_key()
            f = Fernet(key) if key else None
            if f is None:
                logger.warning("No TOKEN_ENC_KEY or server secret: Twitch tokens are not stored")
    except Exception as exc:
        logger.error("Token encryption key unusable (%s): Twitch tokens are not stored", exc)
        f = None
    _fernet_cache[cache_key] = f
    return f


def _ensure_token_table(conn) -> None:
    global _tables_ready
    if _tables_ready:
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS provider_tokens (
            provider VARCHAR(32) NOT NULL,
            provider_user_id VARCHAR(128) NOT NULL,
            token_enc TEXT NOT NULL,
            updated_at BIGINT NOT NULL,
            PRIMARY KEY (provider, provider_user_id)
        )
        """
    )
    conn.commit()
    _tables_ready = True


def save_refresh_token(provider: str, provider_user_id: str, token: Optional[str]) -> bool:
    f = _fernet()
    if not f or not token:
        return False
    enc = f.encrypt(token.encode("utf-8")).decode("ascii")
    with connect_db() as conn:
        _ensure_token_table(conn)
        conn.execute(
            """
            INSERT INTO provider_tokens (provider, provider_user_id, token_enc, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(provider, provider_user_id) DO UPDATE SET
                token_enc = excluded.token_enc,
                updated_at = excluded.updated_at
            """,
            (provider, str(provider_user_id), enc, int(time.time())),
        )
        conn.commit()
    return True


def load_refresh_token(provider: str, provider_user_id: str) -> Optional[str]:
    f = _fernet()
    if not f:
        return None
    with connect_db() as conn:
        _ensure_token_table(conn)
        row = conn.execute(
            "SELECT token_enc FROM provider_tokens WHERE provider = ? AND provider_user_id = ?",
            (provider, str(provider_user_id)),
        ).fetchone()
    if not row:
        return None
    try:
        return f.decrypt(str(row[0]).encode("ascii")).decode("utf-8")
    except Exception:
        logger.warning("Stored %s token for %s could not be decrypted (key changed?)", provider, provider_user_id)
        return None


def delete_refresh_token(provider: str, provider_user_id: str) -> None:
    try:
        with connect_db() as conn:
            _ensure_token_table(conn)
            conn.execute(
                "DELETE FROM provider_tokens WHERE provider = ? AND provider_user_id = ?",
                (provider, str(provider_user_id)),
            )
            conn.commit()
    except Exception as exc:
        logger.warning("Could not delete %s token for %s: %s", provider, provider_user_id, exc)


def link_summary(user: dict[str, Any]) -> set[str]:
    """Paid providers linked on a session payload."""
    from utils.unified_auth import PAID_PROVIDERS
    linked = set(user.get("connected_providers") or []) | set((user.get("connected_accounts") or {}).keys())
    return {p for p in linked if p in PAID_PROVIDERS}
