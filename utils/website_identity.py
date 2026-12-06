"""Travelers who use ChoPaeng through the website without being in the Discord server.

The website reveals sub-island Dodo codes to accounts with no Discord link (email,
Twitch, Patreon or YouTube logins). Their flights match a saved character or a Dodo
reveal, but there is no Discord member to resolve, so the Discord flight logger and the
web auto-check both check the account's subscription tier here instead of Discord roles.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

from sqlalchemy import func, insert, select

from utils.db_models import UserSavedCharacter
from utils.helpers import clean_text

logger = logging.getLogger("WebsiteIdentity")

# All saved characters: their IGNs are matched with clean_text, which SQL cannot reproduce.
SAVED_CHARACTERS_QUERY = (
    select(UserSavedCharacter.user_id, UserSavedCharacter.ign, UserSavedCharacter.island_name)
    .where(func.trim(UserSavedCharacter.ign) != "")
    .order_by(UserSavedCharacter.is_default.desc(), UserSavedCharacter.updated_at.desc())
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


def _characters_of(ids: list[str]):
    C = UserSavedCharacter
    return select(C.ign, C.island_name).where(C.user_id.in_(ids))


def _saved_character_pairs(user_or_id: Any) -> list[tuple[str, str]] | None:
    """(ign, island) of every saved character on the account (all linked IDs), cleaned.
    None when the lookup failed."""
    try:
        from utils.database import connect_db
        from utils.unified_auth import resolve_all_user_ids

        ids = [str(i) for i in resolve_all_user_ids(user_or_id) if i]
        if not ids:
            return []
        with connect_db() as conn:
            rows = conn.run(_characters_of(ids)).fetchall()
    except Exception as exc:
        logger.debug("Saved character lookup failed for %s: %s", user_or_id, exc)
        return None
    return [(clean_text(r[0]), clean_text(r[1])) for r in rows]


def saved_island_confirmed(user_or_id: Any, ign: str, origin: str) -> bool:
    """Whether one of the account's saved characters has this IGN *and* this island.

    Saved-character matching falls back to the IGN alone, so "junk" from any island matches a
    saved "junk from Junk". Such a match is the account's only on its name: flag it for a mod.
    """
    ign_clean, origin_clean = clean_text(ign), clean_text(origin)
    if not ign_clean or not origin_clean:
        return True  # nothing to compare against
    pairs = _saved_character_pairs(user_or_id)
    if pairs is None:
        return True  # don't flag on a lookup failure
    return (ign_clean, origin_clean) in pairs


MAX_SAVED_CHARACTERS = 3  # the passport's character slots (api/flask_api.py api_user_characters)


def save_admitted_character(user_or_id: Any, ign: str, origin: str, conn=None) -> str:
    """Add "IGN from island" to an account's passport characters after a mod admitted that
    flight as them, so their next flight matches without another alert. With `conn`, runs in
    the caller's transaction (no commit).

    Returns "saved", "exists" (already one of theirs), "full" (no free slot) or "failed"."""
    import datetime as _dt
    import time as _time

    ign, origin = (ign or "").strip()[:10], (origin or "").strip()[:10]
    if not ign or not origin:
        return "failed"
    if conn is not None:
        from utils.unified_auth import resolve_all_user_ids
        ids = [str(i) for i in resolve_all_user_ids(user_or_id) if i]
        if not ids:
            return "failed"
        rows = conn.run(_characters_of(ids)).fetchall()
        pairs = [(clean_text(r[0]), clean_text(r[1])) for r in rows]
    else:
        pairs = _saved_character_pairs(user_or_id)
    if pairs is None:
        return "failed"
    if (clean_text(ign), clean_text(origin)) in pairs:
        return "exists"
    if len(pairs) >= MAX_SAVED_CHARACTERS:
        return "full"
    account = user_or_id if isinstance(user_or_id, dict) else load_website_account(user_or_id)
    owner = str((account or {}).get("user_id") or (user_or_id if not isinstance(user_or_id, dict) else "") or "")
    if not owner:
        return "failed"
    now_iso = _dt.datetime.utcnow().isoformat()
    stmt = insert(UserSavedCharacter).values(
        user_id=owner, id=f"char_admit_{int(_time.time() * 1000)}", ign=ign, island_name=origin,
        title="Island Resident", icon="fa-leaf", is_default=0 if pairs else 1, created_at=now_iso, updated_at=now_iso,
    )
    try:
        if conn is not None:
            conn.run(stmt)
        else:
            from utils.database import connect_db
            with connect_db() as own:
                own.run(stmt)
    except Exception as exc:
        logger.warning("Could not save admitted character %s/%s for %s: %s", ign, origin, owner, exc)
        return "failed"
    return "saved"


def saved_characters_contradict(user_or_id: Any, ign: str, origin: str) -> bool:
    """True when the account has saved characters and none is this IGN from this island.

    A Dodo reveal is matched to a flight by a loose name check ("junk" ~ "junkie"); an account
    whose saved characters name someone else ("junk from Junk") didn't make this flight.
    No saved characters, or a failed lookup, says nothing."""
    ign_clean, origin_clean = clean_text(ign), clean_text(origin)
    if not ign_clean or not origin_clean:
        return False
    pairs = _saved_character_pairs(user_or_id)
    if not pairs:
        return False
    return (ign_clean, origin_clean) not in pairs


def flight_restriction(user_or_id: Any, flight_ts: int | None = None) -> dict | None:
    """An active timeout/ban (chobot's, or a Discord timeout the logger mirrored) that had
    already started when the flight landed. One a mod gives for this very flight doesn't count."""
    from utils.island_access_block import check_user_active_restriction

    if isinstance(user_or_id, dict):
        uid, did = user_or_id.get("user_id"), user_or_id.get("discord_id")
    else:
        uid, did = str(user_or_id or ""), (str(user_or_id) if str(user_or_id or "").isdigit() else None)
    try:
        restriction = check_user_active_restriction(uid or None, did or None)
    except Exception as exc:
        logger.debug("Restriction check failed for %s: %s", uid, exc)
        return None
    if not restriction:
        return None
    if flight_ts and int(restriction.get("created_at") or 0) > int(flight_ts):
        return None
    return restriction


def member_flight_flag(
    user_or_id: Any,
    ign: str,
    origin: str | None,
    found_via: str | None,
    *,
    member: dict | None = None,
    flight_ts: int | None = None,
    destination: str | None = None,
    check_reveal: bool = False,
) -> tuple[str, dict] | None:
    """Flags that apply to any matched traveler (Discord member or website account), in order:
    - banned_identity: the IGN belongs to someone else's active ban;
    - restricted_member: they flew in during an active timeout or ban;
    - island_unconfirmed: matched by a saved character's IGN only, the island differs;
    - dodo_not_revealed (check_reveal, for Discord members): their "IGN | Island" nickname
      didn't match the flight (found by saved character or an earlier authorization) and
      they didn't reveal this island's Dodo code themselves.
    None when none applies, so the usual subscription checks decide."""
    exclude = user_or_id
    try:
        from utils.ban_identifiers import banned_identity_detail, banned_ign_hit
        hit = banned_ign_hit(ign, exclude=exclude)
    except Exception as exc:
        logger.debug("Banned IGN check failed for %s: %s", ign, exc)
        hit = None
    if hit:
        return "banned_identity", banned_identity_detail(hit, ign, member=member, found_via=found_via)

    restriction = flight_restriction(user_or_id, flight_ts)
    if restriction:
        kind = str(restriction.get("action_type") or "restriction").lower()
        until = restriction.get("expires_at")
        return "restricted_member", {
            "reason": f"Flew in during an active {kind}" + ("" if until else " (permanent)")
                      + (f": {restriction.get('reason')}" if restriction.get("reason") else ""),
            "member": member,
            "found_via": found_via,
            "restriction": {
                "action_type": restriction.get("action_type"),
                "expires_at": until,
                "reason": restriction.get("reason"),
                "source": restriction.get("source") or "chobot",
            },
        }

    if found_via == "saved_character" and origin and not saved_island_confirmed(user_or_id, ign, origin):
        return "island_unconfirmed", {
            "reason": f"Matched a saved character by IGN only: {ign} from {origin} isn't a saved character of this member",
            "member": member,
            "found_via": found_via,
        }

    if check_reveal and destination and found_via in NICKNAME_MISMATCH_SOURCES:
        from utils.dodo_reveals import reveal_status
        member_id = user_or_id.get("user_id") if isinstance(user_or_id, dict) else user_or_id
        status = reveal_status(destination, flight_ts, member_id=member_id, ign=ign)
        if status["checked"] and not status["by_traveler"]:
            others = status["by_others"]
            return "dodo_not_revealed", {
                "reason": (
                    f"{ign} from {origin} doesn't match their nickname and they didn't reveal "
                    f"{destination}'s Dodo code"
                    + (f"; revealed by {', '.join(o['name'] for o in others)}" if others else "")
                ),
                "member": member,
                "found_via": found_via,
                "dodo_reveal": status,
            }
    return None


# How a Discord member was matched when their "IGN | Island" nickname didn't match the flight
NICKNAME_MISMATCH_SOURCES = ("saved_character", "recent_authorization")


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


def paid_provider_tiers(user_or_id: Any) -> dict[str, list[str]]:
    """{"patreon": ["ChoSoup"], ...}: tiers the website account behind this ID holds through a
    linked Patreon / Twitch login. The website counts these for Dodo reveals even when the
    Discord member has no tier role. Only recently confirmed tiers (unified_auth drops stale
    ones); never the Discord link's saved roles, which the bot reads live instead."""
    account = load_website_account(user_or_id)
    if not account:
        return {}
    from utils.unified_auth import PAID_PROVIDERS, TIER_PRIORITY

    out: dict[str, list[str]] = {}
    for provider, linked in (account.get("connected_accounts") or {}).items():
        if provider in PAID_PROVIDERS and isinstance(linked, dict):
            tiers = sorted({str(r) for r in linked.get("roles") or [] if str(r) in TIER_PRIORITY})
            if tiers:
                out[provider] = tiers
    return out


def paid_tiers_opening(tiers_by_provider: dict[str, list[str]], required_role_ids: Iterable[Any]) -> list[str]:
    """'ChoSoup (Patreon)' for each linked tier that is one of the island's required roles."""
    from utils.island_access import normalize_roles

    required = {str(r) for r in required_role_ids}
    return [f"{tier} ({provider.title()})"
            for provider, tiers in sorted(tiers_by_provider.items())
            for tier in tiers if normalize_roles([tier]) & required]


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


def website_verdict(
    account: dict,
    destination: str,
    found_via: str | None,
    ign: str | None = None,
    origin: str | None = None,
    flight_ts: int | None = None,
) -> tuple[str, dict]:
    """Verdict for a flight matched to a website account, using the website's own access rule.

    Before the tier check, the shared flight flags (member_flight_flag): an IGN from someone
    else's ban, an active timeout/ban on the account, a saved character matched by IGN only.
    """
    from utils import island_access

    member = website_member(account)
    if ign:
        flagged = member_flight_flag(account, ign, origin, found_via, member=member, flight_ts=flight_ts)
        if flagged:
            return flagged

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
