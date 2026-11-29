"""Travelers who use ChoPaeng through the website without being in the Discord server.

The website reveals sub-island Dodo codes to accounts with no Discord link (email,
Twitch, Patreon or YouTube logins). Their flights match a saved character or a Dodo
reveal, but there is no Discord member to resolve, so the Discord flight logger and the
web auto-check both check the account's subscription tier here instead of Discord roles.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

from utils.helpers import clean_text

logger = logging.getLogger("WebsiteIdentity")

# All saved characters: their IGNs are matched with clean_text, which SQL cannot reproduce.
SAVED_CHARACTERS_SQL = (
    "SELECT user_id, ign, island_name FROM user_saved_characters WHERE TRIM(ign) != '' "
    "ORDER BY is_default DESC, updated_at DESC"
)


def saved_character_owners(rows: Iterable[Any], ign: str, origin: str) -> list[str]:
    """Owners of saved characters matching the flight: IGN + island first, else IGN only."""
    ign_clean, origin_clean = clean_text(ign), clean_text(origin)
    if not ign_clean:
        return []
    exact: list[str] = []
    loose: list[str] = []
    for user_id, c_ign, c_island in rows:
        if not user_id or clean_text(c_ign) != ign_clean:
            continue
        if origin_clean and clean_text(c_island) == origin_clean:
            exact.append(str(user_id))
        else:
            loose.append(str(user_id))
    return list(dict.fromkeys(exact or loose))


def load_website_account(user_id: Any) -> dict | None:
    """The unified website account (roles, tiers, linked providers) behind a user ID."""
    uid = str(user_id or "").strip()
    if not uid:
        return None
    try:
        from utils.unified_auth import get_unified_account_by_id, resolve_all_user_ids

        for candidate in dict.fromkeys([uid, *resolve_all_user_ids(uid)]):
            account = get_unified_account_by_id(candidate)
            if account:
                return account
    except Exception as exc:
        logger.debug("Website account lookup failed for %s: %s", uid, exc)
    return None


def is_website_only(account: dict | None) -> bool:
    """True for accounts with no Discord link: they can never be resolved to a member."""
    if not account:
        return False
    providers = {str(p).lower() for p in account.get("connected_providers") or []}
    return not account.get("discord_id") and "discord" not in providers and account.get("provider") != "discord"


def website_only_account(user_id: Any) -> dict | None:
    """The website account behind a user ID, when it has no Discord link."""
    account = load_website_account(user_id)
    return account if is_website_only(account) else None


def website_traveler_account(user_id: Any) -> dict | None:
    """The account behind a flight matched by saved character or Dodo reveal, when the website
    (not a Discord member) has to decide: website-only accounts, and accounts with a Patreon /
    Twitch login whose Discord link didn't resolve to a member (they left the server but can
    still sign in and reveal codes). Members still in the server are matched by Discord first."""
    account = load_website_account(user_id)
    if not account:
        return None
    if is_website_only(account):
        return account
    from utils.unified_auth import PAID_PROVIDERS
    linked = {str(p).lower() for p in account.get("connected_providers") or []}
    if not linked & set(PAID_PROVIDERS):
        return None
    # Only once Discord confirms the linked member is gone: a member still in the server is
    # checked by their live roles, and when Discord can't be reached nothing changes either.
    discord_id = str(account.get("discord_id") or ((account.get("connected_accounts") or {}).get("discord") or {}).get("id") or "")
    if not discord_id.isdigit():
        return None
    try:
        from utils.discord_membership import DiscordNotGuildMember, fetch_guild_member_snapshot
        fetch_guild_member_snapshot(discord_id)
    except DiscordNotGuildMember:
        # Their saved Discord roles no longer apply: only Patreon / Twitch tiers decide
        from utils.unified_auth import resolve_subscription
        provider_roles = [
            r for p, acc in (account.get("connected_accounts") or {}).items()
            if p in PAID_PROVIDERS and isinstance(acc, dict) for r in (acc.get("roles") or [])
        ]
        out = dict(account)
        out.update(resolve_subscription(provider_roles))
        out["connected_accounts"] = {
            p: acc for p, acc in (account.get("connected_accounts") or {}).items() if p != "discord"
        }
        out["is_admin"] = out["is_mod"] = False
        return out
    except Exception:
        return None
    return None


def account_label(account: dict) -> str:
    return str(account.get("username") or account.get("discord_name") or account.get("user_id") or "Website account")


def sign_in_providers(account: dict | None) -> list[str]:
    """How an account signs in (discord / patreon / twitch), Discord first: the dashboard badge."""
    if not account:
        return []
    linked = {str(p).lower() for p in account.get("connected_providers") or []}
    linked |= {str(p).lower() for p in (account.get("connected_accounts") or {})}
    if account.get("discord_id") or account.get("provider") == "discord":
        linked.add("discord")
    return [p for p in ("discord", "patreon", "twitch") if p in linked]


def website_member(account: dict) -> dict:
    """How a website account is stored as the traveler in a flight verdict."""
    return {
        "id": str(account.get("user_id") or ""),
        "name": account_label(account),
        "kind": "website",
        "providers": sign_in_providers(account),
    }


def account_tiers(account: dict) -> list[str]:
    """Subscription tier names an account holds through any linked platform."""
    from utils.island_access import ROLE_ID_TO_TIER_NAME, TIER_NAME_TO_ROLE_ID, normalize_roles

    raw = list(account.get("roles") or [])
    if account.get("sub_tier"):
        raw.append(account["sub_tier"])
    for linked in (account.get("connected_accounts") or {}).values():
        if isinstance(linked, dict):
            raw.extend(linked.get("roles") or [])
            if linked.get("sub_tier"):
                raw.append(linked["sub_tier"])
    tiers = {ROLE_ID_TO_TIER_NAME.get(r, r) for r in normalize_roles(raw)}
    return sorted(t for t in tiers if t in TIER_NAME_TO_ROLE_ID)


def website_verdict(account: dict, destination: str, found_via: str | None, ign: str | None = None) -> tuple[str, dict]:
    """Verdict for a flight matched to a website account, using the website's own access rule.

    With ign: an IGN that belongs to someone else's active ban flags the flight
    ("banned_identity"), since a new Patreon/Twitch account is the easy way around a ban.
    """
    from utils import island_access

    member = website_member(account)
    if ign:
        try:
            from utils.ban_identifiers import banned_ign_hit, banned_identity_detail
            hit = banned_ign_hit(ign, exclude=account)
        except Exception as exc:
            logger.debug("Banned IGN check failed for %s: %s", ign, exc)
            hit = None
        if hit:
            return "banned_identity", banned_identity_detail(hit, ign, member=member, found_via=found_via)

    required = island_access.effective_island_required_roles("member", None, "VIP", destination)
    tiers = account_tiers(account)
    if island_access.has_island_access(account.get("roles") or [], required, island_name=destination, user=account):
        return "verified", {
            "reason": "Matched a website account (not in the Discord server)",
            "member": member,
            "found_via": found_via,
            "subs": tiers,
        }
    need = sorted({island_access.ROLE_ID_TO_TIER_NAME.get(str(r), str(r)) for r in required} & set(island_access.TIER_NAME_TO_ROLE_ID))
    return "island_access_mismatch", {
        "reason": (
            "Website account has no subscription for destination island "
            f"(has: {', '.join(tiers) or 'none'}; needs: {', '.join(need) or 'unknown'})"
        ),
        "member": member,
        "found_via": found_via,
        "subs": tiers,
        "required_roles": need,
    }
