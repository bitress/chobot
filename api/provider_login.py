"""Patreon and Twitch sign-in for the website (Discord's lives in api/flask_api.py).

    GET /api/auth/patreon            start (signed in: links Patreon to the current account)
    GET /api/auth/patreon/callback
    GET /api/auth/twitch             same for Twitch
    GET /api/auth/twitch/callback

The callback redirects to the site's /auth/callback with ?code=<one-time login code>, or
?error=<code>&provider=<patreon|twitch>:
    not_paid               provider in PAID_SIGNIN_ONLY (none right now) without a pledge/sub
    banned                 the Discord account tied to this login is banned from the server, or
                           the login is covered by another account's website ban (evasion)
    already_linked         linking: this Patreon/Twitch login belongs to another account
    link_session_expired   linking: the browser that started the link is not the one finishing it
    provider_unavailable   Patreon/Twitch could not be reached
    provider_auth_failed, invalid_state, missing_code, cancelled, not_configured

Rules (see utils/provider_auth.py): any Patreon or Twitch account may sign in; without a paid
pledge / sub it is a free account with no tier.
"""

from __future__ import annotations

import hmac
import logging
import time
import urllib.parse
from datetime import datetime

from flask import Blueprint, redirect, request, session, url_for

from utils import provider_auth
from utils.auth_tokens import get_auth_user, make_auth_token, revoke_auth_token
from utils.config import Config
from utils.unified_auth import (
    find_unified_user_id,
    get_account_links,
    get_provider_link,
    provision_or_link_unified_account,
)

logger = logging.getLogger("ProviderLogin")

provider_login_bp = Blueprint("provider_login", __name__)

DEFAULT_RETURN = "https://www.chopaeng.com/auth/callback"
_ALLOWED_RETURN_HOSTS = {"www.chopaeng.com", "chopaeng.com", "beta.chopaeng.com", "localhost"}


def _safe_return_to(raw: str) -> str:
    try:
        parsed = urllib.parse.urlparse(raw or "")
        if parsed.scheme in ("http", "https") and parsed.hostname in _ALLOWED_RETURN_HOSTS:
            return raw
    except Exception:
        pass
    return DEFAULT_RETURN


def _back(return_to: str, error: str, provider: str) -> "redirect":
    sep = "&" if "?" in return_to else "?"
    return redirect(f"{return_to}{sep}" + urllib.parse.urlencode({"error": error, "provider": provider}))


def _redirect_uri(provider: str) -> str:
    configured = Config.PATREON_REDIRECT_URI if provider == "patreon" else Config.TWITCH_REDIRECT_URI
    return configured or url_for(f"provider_login.{provider}_callback", _external=True)


def _signed_in_user() -> dict | None:
    from utils.auth_session import request_auth_token
    token = request_auth_token()
    return get_auth_user(token) if token else None


def _start(provider: str):
    from api.sub_islands import make_oauth_state

    return_to = _safe_return_to(request.args.get("return_to", ""))
    if not provider_auth.configured(provider):
        return _back(return_to, "not_configured", provider)

    current = _signed_in_user()
    active_uid = str(current.get("user_id")) if current and current.get("user_id") else None
    state = make_oauth_state(return_to, active_user_id=active_uid)
    # The callback only links into active_uid when this same browser finishes the flow
    session[f"oauth_state_{provider}"] = state
    session[f"oauth_return_{provider}"] = return_to

    redirect_uri = _redirect_uri(provider)
    if provider == "patreon":
        return redirect(provider_auth.patreon_authorize_url(state, redirect_uri))
    return redirect(provider_auth.twitch_authorize_url(state, redirect_uri))


def _fetch_identity(provider: str, code: str) -> provider_auth.ProviderIdentity:
    redirect_uri = _redirect_uri(provider)
    if provider == "patreon":
        return provider_auth.patreon_identity(provider_auth.patreon_exchange_code(code, redirect_uri))
    return provider_auth.twitch_identity(provider_auth.twitch_exchange_code(code, redirect_uri))


def _banned_on_discord(ident: provider_auth.ProviderIdentity, account_uid: str | None) -> bool:
    """True when a Discord account tied to this login is banned from the server: the one
    connected on Patreon, or the one already linked to the account it signs in to."""
    ids: set[str] = set()
    if ident.discord_id:
        ids.add(ident.discord_id)
    if account_uid:
        for link in get_account_links(account_uid):
            if str(link.get("provider") or "").lower() == "discord":
                ids.add(str(link.get("provider_user_id") or ""))
    from utils.discord_membership import is_guild_banned
    for did in ids:
        if did.isdigit() and is_guild_banned(did) is True:
            return True
    return False


def _covered_by_other_ban(ident: provider_auth.ProviderIdentity, account_uid: str | None) -> dict | None:
    """The active website ban on a different account that this login's ID, verified email or
    connected Discord belongs to (utils/ban_identifiers.py), or None. Signing in to the banned
    account itself is allowed: it shows the ban notice."""
    from utils import ban_identifiers

    pairs = [(ident.provider, ident.provider_user_id)]
    if ident.email:
        pairs.append(("email", ident.email))
    if ident.discord_id:
        pairs.append(("discord", ident.discord_id))
    exclude = ban_identifiers.account_ids(account_uid) if account_uid else ()
    return ban_identifiers.active_match(pairs, exclude)


def _report_refused_sign_in(ident: provider_auth.ProviderIdentity, why: str, *, linking_into: str | None = None,
                            hit: dict | None = None) -> None:
    """Tell mods in #xlog-verbose: a refused Patreon/Twitch sign-in is usually ban evasion."""
    try:
        from utils.xlog_sync import post_xlog_event_async
        provider = ident.provider.title()
        banned = (hit or {}).get("account_id") or (hit or {}).get("user_id") or (hit or {}).get("discord_id")
        lines = [f"{provider} account **{ident.username}** (`{ident.provider_user_id}`) was refused: {why}."]
        if linking_into:
            lines.append(f"It was being linked into account `{linking_into}`.")
        if banned:
            matched = {"discord": "connected Discord", "email": "verified email", "ign": "in-game name"}.get(
                str(hit.get("kind")), f"{provider} ID")
            lines.append(f"Matched the ban on `{banned}` by its {matched}. Ban reason: {hit.get('reason') or 'not given'}")
        if ident.discord_id:
            lines.append(f"Discord connected on {provider}: <@{ident.discord_id}> (`{ident.discord_id}`)")
        post_xlog_event_async(
            "SIGNIN_BLOCKED", "ChoBot", "\n".join(lines),
            discord_id=ident.discord_id, user_id=f"{ident.provider}:{ident.provider_user_id}",
            source=f"Website sign-in ({provider})",
        )
    except Exception as exc:
        logger.debug("Refused sign-in not reported: %s", exc)


def _callback(provider: str):
    from api.sub_islands import verify_oauth_state

    saved_state = session.pop(f"oauth_state_{provider}", None)
    sess_return = session.pop(f"oauth_return_{provider}", DEFAULT_RETURN)
    if request.args.get("error"):
        # The user pressed Cancel / Deny on the provider's page
        return _back(sess_return, "cancelled", provider)

    state = request.args.get("state", "")
    is_valid, return_to, state_uid, _ = verify_oauth_state(state, fallback_return=sess_return, saved_state=saved_state)
    return_to = _safe_return_to(return_to)
    if not is_valid:
        return _back(return_to, "invalid_state", provider)
    bound = bool(saved_state) and hmac.compare_digest(str(state), str(saved_state))
    if state_uid and not bound:
        # A state naming an account must come back to the browser that made it, or anyone could
        # send a victim a link that attaches the victim's Patreon/Twitch to their own account.
        logger.warning("%s link for %s rejected: state not from this browser", provider, state_uid)
        return _back(return_to, "link_session_expired", provider)

    code = request.args.get("code", "")
    if not code:
        return _back(return_to, "missing_code", provider)

    try:
        ident = _fetch_identity(provider, code)
    except provider_auth.ProviderUnavailable as exc:
        logger.warning("%s sign-in: provider unavailable: %s", provider, exc)
        return _back(return_to, "provider_unavailable", provider)
    except Exception as exc:
        logger.warning("%s sign-in failed: %s", provider, exc)
        return _back(return_to, "provider_auth_failed", provider)

    existing_link = get_provider_link(provider, ident.provider_user_id)
    now = int(time.time())

    if state_uid:
        # Linking to the signed-in account
        if existing_link and str(existing_link.get("unified_user_id")) != state_uid:
            return _back(return_to, "already_linked", provider)
        hit = _covered_by_other_ban(ident, state_uid)
        if hit:
            logger.info("Rejecting %s link for %s into %s: covered by another account's ban",
                        provider, ident.provider_user_id, state_uid)
            _report_refused_sign_in(ident, "it belongs to a banned member", linking_into=state_uid, hit=hit)
            return _back(return_to, "banned", provider)
        target_uid = None
    else:
        target_uid = find_unified_user_id(
            provider=provider,
            provider_user_id=ident.provider_user_id,
            email=ident.email,
            discord_id_hint=ident.discord_id,
        )
        if _banned_on_discord(ident, target_uid):
            logger.info("Rejecting %s sign-in for %s: Discord account banned", provider, ident.provider_user_id)
            _report_refused_sign_in(ident, "its Discord account is banned from the server")
            return _back(return_to, "banned", provider)
        hit = _covered_by_other_ban(ident, target_uid)
        if hit:
            logger.info("Rejecting %s sign-in for %s: covered by another account's ban", provider, ident.provider_user_id)
            _report_refused_sign_in(ident, "it belongs to a banned member", hit=hit)
            return _back(return_to, "banned", provider)
        if not ident.paid and not existing_link and provider in provider_auth.PAID_SIGNIN_ONLY:
            return _back(return_to, "not_paid", provider)

    try:
        account = provision_or_link_unified_account(
            provider=provider,
            provider_user_id=ident.provider_user_id,
            username=ident.username,
            avatar=ident.avatar,
            email=ident.email,
            roles=ident.tiers,
            sub_tier=ident.tiers[0] if ident.tiers else None,
            raw_profile=ident.raw,
            active_user_id=state_uid,
            discord_id_hint=ident.discord_id,
            tier_checked_at=now,
            external_ref=ident.external_ref,
            unified_user_id=target_uid,
        )
    except Exception as exc:
        logger.exception("%s sign-in: account provisioning failed: %s", provider, exc)
        return _back(return_to, "provider_auth_failed", provider)

    if provider == "twitch" and ident.refresh_token:
        try:
            provider_auth.save_refresh_token("twitch", ident.provider_user_id, ident.refresh_token)
        except Exception as exc:
            logger.warning("Could not store Twitch token for %s: %s", ident.provider_user_id, exc)

    payload = dict(account)
    # The account payload carries the Discord roles saved at its last Discord login, and the staff
    # flags derived from them. Those are only trusted once Discord confirms them live: until the
    # first refresh (which runs on the first request), the session holds just the Patreon/Twitch
    # tiers. Otherwise requests racing that refresh could act as a mod who has since left.
    from utils.unified_auth import PAID_PROVIDERS, resolve_subscription
    provider_roles = [
        r for p_name, acc in (payload.get("connected_accounts") or {}).items()
        if p_name in PAID_PROVIDERS and isinstance(acc, dict)
        for r in (acc.get("roles") or [])
    ]
    payload.update(resolve_subscription(provider_roles))
    payload["provider_roles"] = provider_roles
    payload["discord_roles"] = []
    payload["is_admin"] = False
    payload["is_mod"] = False
    payload["auth_checked_at"] = 0
    payload.pop("discord_checked_at", None)
    token = make_auth_token(payload)

    if state_uid:
        # The browser swaps its session for this one; the old one has no reason to live on
        from utils.auth_session import request_auth_token
        old = request_auth_token()
        if old:
            revoke_auth_token(old)

    try:
        from api.flask_api import _client_ip, _record_website_login
        _record_website_login({
            "user_id": payload.get("user_id"),
            "username": payload.get("username"),
            "account_name": f"{provider}:{ident.username}",
            "avatar": payload.get("avatar"),
            "roles": payload.get("roles") or [],
            "role_count": len(payload.get("roles") or []),
            "is_admin": payload.get("is_admin"),
            "is_mod": payload.get("is_mod"),
            "ip_address": _client_ip(),
            "user_agent": request.headers.get("User-Agent", ""),
            "return_to": return_to,
            "created_at": datetime.utcnow().isoformat() + "Z",
        })
    except Exception as exc:
        logger.debug("Login event not recorded: %s", exc)

    logger.info("Website %s %s: account=%s paid=%s tiers=%s", provider,
                "link" if state_uid else "login", payload.get("user_id"), ident.paid, ident.tiers)
    from utils.auth_session import make_login_code
    sep = "&" if "?" in return_to else "?"
    return redirect(f"{return_to}{sep}code={urllib.parse.quote(make_login_code(token))}")


@provider_login_bp.route("/api/auth/patreon")
def patreon_login():
    return _start("patreon")


@provider_login_bp.route("/api/auth/patreon/callback")
def patreon_callback():
    return _callback("patreon")


@provider_login_bp.route("/api/auth/twitch")
def twitch_login():
    return _start("twitch")


@provider_login_bp.route("/api/auth/twitch/callback")
def twitch_callback():
    return _callback("twitch")
