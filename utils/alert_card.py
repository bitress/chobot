"""Flight-logger review alerts (#flight-logs) as Components V2 cards, and back.

The alert's buttons and the web dashboard work on the alert as an embed: they read the IGN, visit
ID and status from its fields, and resolving it adds "Action Taken", sets "CASE CLOSED" and so on.
A card has no embed, so the embed is written into the card's text in a fixed shape and read back
from it: the same code keeps editing an embed, and the card is redrawn from the result.

    -# CASE CLOSED: AUTHORIZED                  ← author
    ## Title                                    ← title (alerts usually have none)
    ### ⚠️ Dodo Code Not Revealed …             ← description
    ───
    **Traveler (IGN)** `bitress` · **Origin Island** `sefire` · **Destination** <#…>   ← inline fields
    **Dodo Code**                               ← a field on its own
    ⚠️ Not revealed by them …
    [buttons]
    -# Chopaeng Camp™ • Flight Logger · <t:…:f>  ← footer and timestamp

Pure (no discord.py): bots/flight_logger.py renders the blocks with ui_base._card_container,
utils/flight_discord.py sends card_payload() over REST. Keep encode() and decode() in step.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

COMPONENTS_V2_FLAG = 1 << 15
INLINE_LINE_MAX = 80           # inline fields share a line up to this many shown characters…
INLINE_PER_LINE = 3            # …and three to a line, like an embed's columns
EMPTY = "​"

_YAML_RE = re.compile(r"\A```(?:yaml)?\n?([^`\n]*?)\n?```\Z")
_CODE_RE = re.compile(r"\A`([^`\n]+)`\Z")
_BOLD_START = re.compile(r"\A\*\*(.+?)\*\*(.*)\Z", re.DOTALL)
_ITEM_SPLIT = re.compile(r" · (?=\*\*)")
_STAMP_RE = re.compile(r"(?:\A| · )<t:(\d+):f>\Z")


# ─── Embed → card text ───────────────────────────────────────────────────────

def _show(value: str) -> str:
    """A one-line ```yaml block``` shows as `inline code`."""
    m = _YAML_RE.match(value.strip())
    return f"`{m.group(1).strip()}`" if m and m.group(1).strip() else value


def _shown_length(text: str) -> int:
    """Roughly how wide `text` shows: emojis, mentions and timestamps are markup, ** and ` don't show."""
    text = re.sub(r"<a?:\w+:\d+>", "x", text)
    text = re.sub(r"<t:\d+(?::\w)?>", "in 5 minutes", text)
    text = re.sub(r"<[@#][!&]?\d+>", "#a-channel", text)
    return len(text.replace("**", "").replace("`", ""))


def _timestamp(value: Any) -> int | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp())


def encode(embed: dict) -> tuple[str, list[str], str]:
    """(header, field blocks, footer) for an alert embed (Embed.to_dict() / REST JSON)."""
    head = []
    author = (embed.get("author") or {}).get("name")
    if author:
        head.append(f"-# {author}")
    if embed.get("title"):
        head.append(f"## {embed['title']}")
    if embed.get("description"):
        head.append(embed["description"])
    header = "\n".join(head) or EMPTY

    blocks: list[str] = []
    inline: list[tuple[str, str]] = []

    def flush() -> None:
        if not inline:
            return
        lines: list[str] = []
        line: list[str] = []
        for n, v in inline:
            item = f"**{n}** {v}"
            if " · " in v:                     # would read as two fields: a line of its own
                if line:
                    lines.append(" · ".join(line))
                    line = []
                lines.append(item)
                continue
            if line and (len(line) >= INLINE_PER_LINE or _shown_length(" · ".join([*line, item])) > INLINE_LINE_MAX):
                lines.append(" · ".join(line))
                line = []
            line.append(item)
        if line:
            lines.append(" · ".join(line))
        blocks.append("\n".join(lines))
        inline.clear()

    for f in embed.get("fields") or []:
        name = str(f.get("name") or "").strip() or EMPTY
        value = _show(str(f.get("value") or "").strip())
        if f.get("inline") and "\n" not in value and value:
            inline.append((name, value))
            continue
        flush()
        blocks.append(f"**{name}**\n{value}" if value else f"**{name}**")
    flush()

    footer = str((embed.get("footer") or {}).get("text") or "").strip()
    ts = _timestamp(embed.get("timestamp"))
    if ts:
        footer = f"{footer} · <t:{ts}:f>" if footer else f"<t:{ts}:f>"
    return header, blocks, footer


# ─── Card text → embed ───────────────────────────────────────────────────────

def _stored(value: str) -> str:
    """Back to the embed's form: `inline code` was a ```yaml block``` (readers expect that)."""
    m = _CODE_RE.match(value.strip())
    return f"```yaml\n{m.group(1)}```" if m else value


def decode(texts: list[str], color: int | None = None) -> dict:
    """The alert embed (as a dict, for discord.Embed.from_dict or REST) from a card's text displays,
    in order: header, field blocks, footer."""
    texts = [t for t in texts if t is not None]
    embed: dict[str, Any] = {"type": "rich"}
    if color is not None:
        embed["color"] = int(color)
    if not texts:
        return embed
    footer = texts[-1][3:] if len(texts) > 1 and texts[-1].startswith("-# ") else None
    body = texts[:-1] if footer is not None else texts

    lines = body[0].split("\n") if body else []
    if lines and lines[0].startswith("-# "):
        embed["author"] = {"name": lines.pop(0)[3:]}
    if lines and lines[0].startswith("## "):
        embed["title"] = lines.pop(0)[3:]
    description = "\n".join(lines).strip(EMPTY)
    if description:
        embed["description"] = description

    fields = []
    for block in body[1:]:
        first, _, rest = block.partition("\n")
        m = _BOLD_START.match(first)
        if m and not m.group(2):                       # "**Name**\nvalue": a field on its own
            fields.append({"name": m.group(1), "value": _stored(rest) or EMPTY, "inline": False})
            continue
        if not m:                                      # not written by encode(): keep it as text
            fields.append({"name": EMPTY, "value": block, "inline": False})
            continue
        for line in block.split("\n"):
            for item in _ITEM_SPLIT.split(line):
                im = _BOLD_START.match(item)
                if im:
                    fields.append({"name": im.group(1), "value": _stored(im.group(2).strip()) or EMPTY,
                                   "inline": True})
    if fields:
        embed["fields"] = fields

    if footer is not None:
        m = _STAMP_RE.search(footer)
        if m:
            embed["timestamp"] = datetime.fromtimestamp(int(m.group(1)), tz=timezone.utc).isoformat()
            footer = footer[: m.start()]
        if footer:
            embed["footer"] = {"text": footer}
    return embed


# ─── REST ────────────────────────────────────────────────────────────────────

def texts_from_components(components: list[dict]) -> tuple[list[str], int | None]:
    """Text displays (in order) and the accent colour of a card, from a message's REST JSON."""
    texts: list[str] = []
    color: int | None = None

    def walk(items):
        nonlocal color
        for c in items or []:
            if c.get("type") == 17 and color is None and c.get("accent_color") is not None:
                color = int(c["accent_color"])
            if c.get("type") == 10:
                texts.append(c.get("content") or "")
            walk(c.get("components"))
    walk(components)
    return texts, color


def action_rows(components: list[dict]) -> list[dict]:
    """The button rows of a message (a card or an older embed message), ready to send again."""
    rows: list[dict] = []

    def strip_ids(obj):
        # Discord's numbering of the components goes (it is per message); an emoji's id stays
        if isinstance(obj, dict):
            return {k: strip_ids(v) for k, v in obj.items() if not (k == "id" and "type" in obj)}
        if isinstance(obj, list):
            return [strip_ids(v) for v in obj]
        return obj

    def walk(items):
        for c in items or []:
            if c.get("type") == 1:
                rows.append(strip_ids(c))
            else:
                walk(c.get("components"))
    walk(components)
    return rows


def card_payload(embed: dict, rows: list[dict] = (), *, upgrade: bool = False) -> dict:
    """The alert as a REST message body, laid out like ui_base._card_container: header, divider,
    field blocks, the button rows, then the small footer line. Mentions never ping. `upgrade`: the
    message is an older embed alert being edited, so its embed is cleared."""
    header, blocks, footer = encode(embed)
    parts: list[dict] = [{"type": 10, "content": header}]
    if blocks:
        parts.append({"type": 14})
        parts += [{"type": 10, "content": b} for b in blocks]
    parts += list(rows)
    parts.append({"type": 10, "content": f"-# {footer or 'Chopaeng Camp™ • Flight Logger'}"})
    container: dict[str, Any] = {"type": 17, "components": parts}
    if embed.get("color") is not None:
        container["accent_color"] = int(embed["color"])
    payload: dict[str, Any] = {"flags": COMPONENTS_V2_FLAG, "components": [container],
                               "allowed_mentions": {"parse": []}}
    if upgrade:
        payload.update(content="", embeds=[])
    return payload
