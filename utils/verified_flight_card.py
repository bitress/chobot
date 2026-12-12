"""The "Verified Flight" match-log card in #xlog-verbose, as a Components V2 card.

One builder for both senders: bots/flight_logger.py (discord.py: the card goes through
bots/cogs/dropbot/ui_base._card_container with the persistent Flag button inside it) and
utils/flight_discord.py (the web check, over REST: card_payload() is the raw JSON).

    ### ✅ Verified Flight · via nickname
    ───
    **Discord member** Khervie | JaYvEL (<@id>)
    **Subscriptions** <@&role> · other <@&role> · multiple
    IGN `Khervie`  Island `Jayvel`  → <#diwa>
    Dodo: revealed by them 37 min before flight · [view](…) · requested ✓
    [Flag] [View Flight Standing]
    -# #1183642 · Match Log · <t:…:t>

The Flag button reads the card back (card_state) after a restart, so the line formats here are
also what card_state parses: keep the two in step.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Same look as bots/flight_logger.py
COLOR_SUCCESS = 0x2ECC71
COLOR_INVESTIGATION = 0xF1C40F
EMOJI_CHECK = "<:Cho_Check:1456715827213504593>"
EMOJI_FLAG = "\U0001f6a9"
EMOJI_WARN = "⚠️"

FLAG_CUSTOM_ID = "fl_flag_verified"   # bots/flight_logger.VerifiedFlightFlagView: never rename
FLAG_LABEL = "Flag"
STANDING_LABEL = "View Flight Standing"
ALERT_LABEL = "View Alert"

# How the traveler was linked to the flight (log_result's match_source / a verdict's found_via)
VIA_LABELS = {
    "discord_nickname": "nickname",
    "saved_character": "saved character",
    "dodo_reveal": "Dodo reveal",
    "recent_authorization": "previous authorization",
}

COMPONENTS_V2_FLAG = 1 << 15


def via_label(source: str | None) -> str:
    """'nickname' for a nickname match (or no source given), else the fallback that matched."""
    if not source:
        return "nickname"
    return VIA_LABELS.get(source, str(source).replace("_", " "))


def code(text: object) -> str:
    """Inline code that a backtick in the name can't break."""
    value = str(text if text is not None else "").strip().replace("`", "ˋ") or "?"
    return f"`{value}`"


def gap_text(seconds: int) -> str:
    """A fixed gap: 'under a minute', '37 min', '1 h 5 min'."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "under a minute"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def reveal_timing(status: dict | None, flight_ts: int) -> str | None:
    """'revealed by them 37 min before flight · [view](…)' for the traveler's own reveal, else None."""
    mine = (status or {}).get("by_traveler") if (status or {}).get("checked") else None
    if not mine:
        return None
    where = " on the website" if mine.get("source") == "website" else ""
    gap = int(flight_ts) - int(mine.get("created_at") or 0)
    when = "at flight time" if gap <= 0 else f"{gap_text(gap)} before flight"
    link = f" · [view]({mine['message_url']})" if mine.get("message_url") else ""
    return f"revealed by them{where} {when}{link}"


def dodo_lines(
    status: dict | None,
    flight_ts: int,
    *,
    traveler_known: bool = True,
    requested_channel_id: int | str | None = None,
    destination_channel_id: int | str | None = None,
    request_url: str | None = None,
) -> list[str]:
    """
    The card's Dodo line(s). A Dodo request in the destination's own channel folds into the reveal
    line as 'requested ✓'; one in another channel gets its own line.
    """
    requested = requested_channel_id is not None
    folded = requested and destination_channel_id is not None and str(requested_channel_id) == str(destination_channel_id)
    tick = f"[requested ✓]({request_url})" if request_url else "requested ✓"

    text = reveal_timing(status, flight_ts)
    if text is None and status and status.get("checked"):
        from utils.dodo_reveals import reveal_line
        text = reveal_line(status, traveler_known=traveler_known)
    lines: list[str] = []
    if text:
        lines.append(f"Dodo: {text}" + (f" · {tick}" if folded else ""))
    elif folded:
        lines.append(f"Dodo {tick}")
    if requested and not folded:
        lines.append(f"Dodo requested in <#{requested_channel_id}>" + (f" · [view]({request_url})" if request_url else ""))
    return lines


def member_who(name: str | None, user_id: int | str | None) -> str:
    """'**Discord member** Name (<@id>)'."""
    label = str(name or "Unknown").replace("`", "'").strip() or "Unknown"
    if len(label) > 80:
        label = label[:77].rstrip() + "..."
    return f"**Discord member** {label} (<@{user_id}>)" if user_id else f"**Discord member** {label}"


def website_who(name: str | None, providers: list[str] | None = None) -> str:
    """'**Website account** Name (Patreon login, not in server)'."""
    signs_in = " / ".join(str(p).capitalize() for p in providers or []) or "website"
    return f"**Website account** {name or 'Unknown'} ({signs_in} login, not in server)"


def subs_line(
    subs: list[str],
    *,
    other: list[str] = (),
    multiple: bool = False,
    linked: bool = False,
    none_note: str = "none",
) -> str:
    """'**Subscriptions** A, B · other C · multiple' (the island's subs first, then the rest)."""
    text = ", ".join(subs) if subs else none_note
    if linked and subs:
        text += " (linked on the website)"
    parts = [f"**Subscriptions** {text}"]
    if other:
        parts.append("other " + ", ".join(other))
    if multiple:
        parts.append("multiple")
    return " · ".join(parts)


def flight_line(ign: str, island: str, destination: str) -> str:
    """IGN and origin island as the log spelled them, then the destination channel."""
    return f"IGN {code(ign)}  Island {code(island)}  → {destination}"


def authorized_line(ign: str, island: str, target: str, matched_from: int | str) -> str:
    """The 'previously authorised' variant: Visitor, Target, Cleared By and Matched From on one line."""
    return (f"**Visitor** {code(f'{ign} from {island}')} · **Target** {target} · "
            f"**Cleared By** previous authorization · **Matched From** `#{matched_from}`")


def footer_line(visit_id: int | None, flight_ts: int, label: str = "Match Log") -> str:
    """'#1183642 · Match Log · <t:…:t>' (the card shows it as a small line)."""
    parts = [f"#{visit_id}"] if visit_id else []
    return " · ".join([*parts, label, f"<t:{int(flight_ts)}:t>"])


@dataclass
class FlightCard:
    """What the card shows. `blocks` follow the header; `links` are (label, url) link buttons."""

    header: str
    blocks: list[str]
    footer: str
    color: int = COLOR_SUCCESS
    flag: bool = True
    links: list[tuple[str, str]] = field(default_factory=list)


def build_card(
    *,
    who: str,
    subs: str | None,
    ign: str,
    island: str,
    destination: str,
    flight_ts: int,
    visit_id: int | None = None,
    via: str | None = None,
    verified: bool = True,
    dodo: list[str] = (),
    access_warning: str | None = None,
    authorized: str | None = None,
    auto_flag_reason: str | None = None,
    footer_label: str = "Match Log",
    message_url: str | None = None,
    alert_url: str | None = None,
) -> FlightCard:
    """The card for a matched flight. Not verified: the flagged variant (investigation colour,
    the auto-flag reason, a link to the alert and no Flag button)."""
    title = f"{EMOJI_CHECK} Verified Flight" if verified else f"{EMOJI_FLAG} Flagged Flight"
    blocks = [
        "\n".join(line for line in (who, subs, access_warning) if line),
        "\n".join([flight_line(ign, island, destination), *(authorized and [authorized] or []), *dodo]),
    ]
    if auto_flag_reason:
        blocks.append(f"**Auto-Flag:** {auto_flag_reason}")
    links = [(STANDING_LABEL, message_url)] if message_url else []
    if alert_url:
        links.append((ALERT_LABEL, alert_url))
    return FlightCard(
        header=f"### {title} · via {via_label(via)}",
        blocks=blocks,
        footer=footer_line(visit_id, flight_ts, footer_label),
        color=COLOR_SUCCESS if verified else COLOR_INVESTIGATION,
        flag=verified,
        links=links,
    )


def card_payload(card: FlightCard) -> dict:
    """The card as a REST message body, laid out like ui_base._card_container: header, divider,
    blocks, the button row, then the small footer line. Mentions never ping."""
    parts: list[dict] = [{"type": 10, "content": card.header}]
    if card.blocks:
        parts.append({"type": 14})
        parts += [{"type": 10, "content": b} for b in card.blocks if b]
    buttons = []
    if card.flag:
        buttons.append({"type": 2, "style": 2, "label": FLAG_LABEL, "custom_id": FLAG_CUSTOM_ID,
                        "emoji": {"name": EMOJI_FLAG}})
    buttons += [{"type": 2, "style": 5, "label": label, "url": url} for label, url in card.links]
    if buttons:
        parts.append({"type": 1, "components": buttons})
    parts.append({"type": 10, "content": f"-# {card.footer}"})
    return {
        "flags": COMPONENTS_V2_FLAG,
        "components": [{"type": 17, "accent_color": card.color, "components": parts}],
        "allowed_mentions": {"parse": []},
    }


# ─── Reading a posted card back (the Flag button) ────────────────────────────

_IGN_RE = re.compile(r"\bIGN `([^`]*)`")
_ISLAND_RE = re.compile(r"\bIsland `([^`]*)`")
_DEST_RE = re.compile(r"→ ([^\n]+)")
_VISIT_RE = re.compile(r"^-# #(\d+) ·")
_MEMBER_RE = re.compile(r"\*\*Discord member\*\*[^\n]*<@!?(\d+)>")
_HEADER_RE = re.compile(r"^(#+ ).*?(?:Verified|Flagged) Flight")


def card_state(texts: list[str]) -> dict:
    """IGN, island, destination, visit ID and Discord member ID from a card's text displays."""
    body = "\n".join(texts)
    out: dict = {"ign": None, "island": None, "destination": None, "visit_id": None, "member_id": None,
                 "website": "**Website account**" in body}
    for key, rx in (("ign", _IGN_RE), ("island", _ISLAND_RE), ("destination", _DEST_RE)):
        m = rx.search(body)
        if m:
            out[key] = m.group(1).strip()
    for text in texts:
        m = _VISIT_RE.match(text)
        if m:
            out["visit_id"] = int(m.group(1))
    m = _MEMBER_RE.search(body)
    if m:
        out["member_id"] = int(m.group(1))
    return out


def flagged_texts(texts: list[str], flag_line: str) -> tuple[str, list[str], str]:
    """(header, blocks, footer) of a card marked as flagged by a mod: '🚩 Flagged Flight' in the
    header (the match method stays) and `flag_line` under the other blocks."""
    texts = [t for t in texts if t]
    footer = texts[-1][3:] if texts and texts[-1].startswith("-# ") else ""
    body = texts[:-1] if footer else texts
    header = _HEADER_RE.sub(lambda m: f"{m.group(1)}{EMOJI_FLAG} Flagged Flight", body[0], count=1) if body else ""
    return header, [*body[1:], flag_line], footer
