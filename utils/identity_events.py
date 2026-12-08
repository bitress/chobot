"""Event types for member_identity_events, and the diff that turns a website character save into them.

The Discord bot records nickname changes and server joins. The website records changes to a member's
saved characters (IGN + island): which were added, renamed or removed, and which one is the default.
"""
from __future__ import annotations

from utils.helpers import clean_text

NICKNAME_CHANGE = "nickname_change"
MEMBER_JOIN = "member_join"
WEBSITE_IGN_ADDED = "website_ign_added"
WEBSITE_IGN_CHANGED = "website_ign_changed"
WEBSITE_IGN_REMOVED = "website_ign_removed"
WEBSITE_DEFAULT_CHANGED = "website_default_changed"
# The account's first characters ever: setting up, not changing identity, so never flagged
WEBSITE_IGN_SETUP = "website_ign_setup"

WEBSITE_EVENT_TYPES = frozenset({
    WEBSITE_IGN_ADDED, WEBSITE_IGN_CHANGED, WEBSITE_IGN_REMOVED, WEBSITE_DEFAULT_CHANGED, WEBSITE_IGN_SETUP,
})

# The website sets the Discord nickname right after a save; the bot sees that change seconds later
SETUP_NICKNAME_WINDOW_SECONDS = 10 * 60


def character_label(ign: str | None, island: str | None) -> str:
    """"Bit | Chopaeng", or just "Bit" when the character has no island."""
    ign = str(ign or "").strip()
    island = str(island or "").strip()
    return f"{ign} | {island}" if island else ign


def _key(char: dict) -> tuple[str, str]:
    return clean_text(char.get("ign") or ""), clean_text(char.get("island") or "")


def diff_saved_characters(old: list[dict], new: list[dict]) -> list[tuple[str, str | None, str | None]]:
    """Return (event_type, old_label, new_label) for what changed between two character lists.

    Each character is {"id", "ign", "island", "is_default"}. Characters are matched by IGN and
    island first, so a list rebuilt with fresh ids (sync from Discord) is not a change; what is
    left is paired by id, which makes a rename one change instead of a removal and an addition.
    """
    old_left = list(old)
    new_left = []
    for char in new:
        match = next((o for o in old_left if _key(o) == _key(char)), None)
        if match is not None:
            old_left.remove(match)
        else:
            new_left.append(char)

    events: list[tuple[str, str | None, str | None]] = []
    renamed_to: dict[int, dict] = {}
    for char in list(new_left):
        match = next((o for o in old_left if char.get("id") and o.get("id") == char.get("id")), None)
        if match is None:
            continue
        old_left.remove(match)
        new_left.remove(char)
        renamed_to[id(match)] = char
        events.append((WEBSITE_IGN_CHANGED,
                       character_label(match.get("ign"), match.get("island")),
                       character_label(char.get("ign"), char.get("island"))))
    events += [(WEBSITE_IGN_ADDED, None, character_label(c.get("ign"), c.get("island"))) for c in new_left]
    events += [(WEBSITE_IGN_REMOVED, character_label(c.get("ign"), c.get("island")), None) for c in old_left]

    old_default = next((c for c in old if c.get("is_default")), None)
    new_default = next((c for c in new if c.get("is_default")), None)
    if old_default is not None and new_default is not None:
        # A renamed default is still the same default: the rename already says what changed
        carried = renamed_to.get(id(old_default), old_default)
        if _key(carried) != _key(new_default):
            events.append((WEBSITE_DEFAULT_CHANGED,
                           character_label(old_default.get("ign"), old_default.get("island")),
                           character_label(new_default.get("ign"), new_default.get("island"))))
    return events


def _ign_of(label: str | None) -> str:
    return clean_text(str(label or "").split("|", 1)[0])


def drop_first_setup(events: list, get=None) -> list:
    """The events that should flag a flight: without first-time setup on the website.

    Drops website_ign_setup events, and the Discord nickname change the website's nickname sync
    made from them: a nickname_change shortly after a setup whose nickname names only IGNs that
    were just set up. Any other nickname change stays. Events are dicts with event_type,
    new_display_name, created_at and (when several members are mixed) user_id; pass get(event, key)
    to read database rows instead.
    """
    if get is None:
        def get(ev, key):
            return ev.get(key)
    from utils.flight_matching import parse_member_nick

    setups: dict = {}
    for ev in events:
        if get(ev, "event_type") == WEBSITE_IGN_SETUP:
            setups.setdefault(get(ev, "user_id"), []).append(ev)

    def from_setup(ev: dict) -> bool:
        if get(ev, "event_type") != NICKNAME_CHANGE:
            return False
        at = int(get(ev, "created_at") or 0)
        recent = [s for s in setups.get(get(ev, "user_id"), [])
                  if 0 <= at - int(get(s, "created_at") or 0) <= SETUP_NICKNAME_WINDOW_SECONDS]
        if not recent:
            return False
        igns, _islands = parse_member_nick(get(ev, "new_display_name") or "")
        return bool(igns) and set(igns) <= {_ign_of(get(s, "new_display_name")) for s in recent}

    return [ev for ev in events if get(ev, "event_type") != WEBSITE_IGN_SETUP and not from_setup(ev)]
