"""Moderation notices in a member's website bell (user_in_app_notifications).

Every warn / timeout / kick / ban, and every reversal of one, lands in the bell, whether the
member uses Discord or only a website login. Discord members still get their DM as well; the
bell is the copy they can find again later.

Notices are stored under the member's website account ID when they have one, otherwise under
their Discord ID. The bell reads every ID linked to the signed-in account
(api/flask_api.api_user_notifications), so a member who first logs in after being warned
still sees it.
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

# Notice types the site styles differently (src/components/nav/NotificationsMenu.tsx)
MODERATION = "moderation"   # a warning, timeout, kick or ban
PARDON = "pardon"           # one of those reversed or lifted

_ACTION_ALIASES = {"r1": "warn"}


def notice_owner_id(*ids: Any) -> str:
    """The ID to store a member's notice under: their website account, else the first ID given."""
    candidates = [str(i).strip() for i in ids if i is not None and str(i).strip()]
    if not candidates:
        return ""
    try:
        from utils.website_identity import load_website_account

        for cid in candidates:
            account = load_website_account(cid)
            if account and account.get("user_id"):
                return str(account["user_id"])
    except Exception as exc:
        logger.debug("Website account lookup failed for %s: %s", candidates, exc)
    # No website account (yet): a Discord ID is what their account will link to
    return next((c for c in candidates if c.isdigit()), candidates[0])


def notify_member(*ids: Any, title: str, body: str = "", ntype: str = MODERATION) -> bool:
    """Put a notice in the member's bell. Never raises: a notice must not break the action."""
    try:
        owner = notice_owner_id(*ids)
        if not owner:
            return False
        from utils.ban_identifiers import notify_account

        return notify_account(owner, title, body, ntype)
    except Exception as exc:
        logger.warning("Could not add bell notice for %s: %s", ids, exc)
        return False


def _plain(reason: str | None) -> str:
    try:
        from utils.helpers import discord_to_plain_text

        text = discord_to_plain_text(reason or "")
    except Exception:
        text = reason or ""
    return " ".join(str(text).split())[:500] or "No reason given"


def action_notice(action: str, reason: str | None, expires_at: int | None = None,
                  converted_from: str | None = None) -> tuple[str, str] | None:
    """(title, body) for a punishment, or None for actions members aren't told about (notes, flags)."""
    action = _ACTION_ALIASES.get(str(action or "").lower(), str(action or "").lower())
    reason = _plain(reason)
    if action == "warn":
        return "You received an official warning", f"Reason: {reason}"
    if action == "timeout":
        title = "You were removed from the island" if converted_from == "kick" else "Your island access is paused"
        if expires_at:
            hours = max(1, round((int(expires_at) - time.time()) / 3600))
            return title, f"You can't fly to ChoPaeng islands for {hours} hour{'s' if hours != 1 else ''}. Reason: {reason}"
        return title, f"You can't fly to ChoPaeng islands for now. Reason: {reason}"
    if action == "kick":
        return "You were kicked from the Discord server", f"Reason: {reason}"
    if action == "ban":
        return "You are banned from ChoPaeng islands", f"Reason: {reason}. Contact the moderators if you think this is a mistake."
    return None


def notify_action(*ids: Any, action: str, reason: str | None, expires_at: int | None = None,
                  converted_from: str | None = None) -> bool:
    """Bell notice for a punishment. Does nothing for notes, flags, admits and dismissals."""
    notice = action_notice(action, reason, expires_at, converted_from)
    if not notice:
        return False
    return notify_member(*ids, title=notice[0], body=notice[1], ntype=MODERATION)
