"""Traveler identity matching shared by the Discord flight logger and the web dashboard.

These are the rules bots/flight_logger.py uses to tie a flight ("IGN from Island")
to a member (Discord nicknames in "IGN | Island" form, Dodo-reveal usernames) and to
check how many identities a member's nickname claims.
"""

from __future__ import annotations

import datetime
import re
import unicodedata

from utils.helpers import clean_text


def ign_matches_dodo_reveal(ign: str, username: str | None, nickname: str | None) -> bool:
    """Heuristic: flight-list IGN vs Discord username/nickname from dodo reveal webhook."""
    i = clean_text(ign)
    if not i or len(i) < 2:
        return False
    for raw in (username, nickname):
        if not raw:
            continue
        c = clean_text(raw)
        if not c:
            continue
        if i == c:
            return True
        if len(i) >= 3 and (i in c or c in i):
            return True
        if c.startswith(i) or i.startswith(c):
            return True
    return False


def normalize_identity_text(text: str) -> str:
    """Normalize IGN/island while preserving symbols for strict identity checks."""
    if not text:
        return ""
    # Keep symbols (e.g. $$$, _, -), normalize Unicode width/compat forms,
    # and collapse whitespace so cosmetic spacing differences do not break matches.
    normalized = unicodedata.normalize("NFKC", text).casefold().strip()

    # Canonicalize common punctuation variants without removing symbols.
    quote_map = {
        "‘": "'", "’": "'", "ʼ": "'", "′": "'", "＇": "'",
        "“": '"', "”": '"',
        "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "−": "-",
    }
    normalized = "".join(quote_map.get(ch, ch) for ch in normalized)

    # Normalize spaces around punctuation often introduced by mobile keyboards.
    normalized = re.sub(r"\s*'\s*", "'", normalized)
    normalized = re.sub(r'\s*"\s*', '"', normalized)
    normalized = re.sub(r"\s*-\s*", "-", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized


def split_options(raw: str) -> list[str]:
    if not raw:
        return []
    parts = [p.strip() for p in raw.split("/") if p.strip()]
    out = []
    for p in parts:
        norm = normalize_identity_text(p)
        if norm:
            out.append(norm)
    return out


# Characters that look like "|" and that members use as the nickname separator,
# e.g. "Honeydew~ ⏐~Sakura~" (U+23D0). "/" is not one: it separates options.
_PIPE_LOOKALIKES = str.maketrans({
    "⏐": "|",  # ⏐ vertical line extension
    "｜": "|",  # ｜ fullwidth vertical line
    "│": "|",  # │ box drawings light vertical
    "┃": "|",  # ┃ box drawings heavy vertical
    "∣": "|",  # ∣ divides
    "ǀ": "|",  # ǀ latin letter dental click
    "❘": "|",  # ❘ light vertical bar
    "׀": "|",  # ׀ hebrew paseq
    "।": "|",  # । devanagari danda
    "¦": "|",  # ¦ broken bar
})


def normalize_nick_separators(display_name: str) -> str:
    """Map "|" lookalikes in a nickname to "|"."""
    return (display_name or "").translate(_PIPE_LOOKALIKES)


def nick_chain_pairs(display_name: str) -> list[tuple[str, str]]:
    """Read the "IGN1 | Island1 / IGN2 | Island2" format as [(ign1, island1), (ign2, island2)].

    3+ "|" chunks where every middle chunk holds exactly two "/" options (the first
    character's island and the next character's IGN) and the first and last hold one,
    e.g. "Bean | Muffin/Ari | Fleurs" = Bean on Muffin and Ari on Fleurs.
    """
    name = normalize_nick_separators(display_name or "")
    if "|" not in name:
        return []
    chunks = [c.strip() for c in name.split("|") if c.strip()]
    if chunks and chunks[0].upper() == "ACNH":
        chunks = chunks[1:]
    if len(chunks) < 3:
        return []
    tokens: list[str] = []
    for i, chunk in enumerate(chunks):
        opts = split_options(chunk)
        middle = 0 < i < len(chunks) - 1
        if len(opts) != (2 if middle else 1):
            return []
        tokens.extend(opts)
    return [(tokens[i], tokens[i + 1]) for i in range(0, len(tokens), 2)]


def parse_member_nick(display_name: str) -> tuple[list[str], list[str]]:
    """Split an "IGN | Island" style nickname into normalized IGN and island options."""
    if not display_name:
        return [], []

    # Support ONLY | (or a lookalike of it) as a nick separator
    display_name = normalize_nick_separators(display_name)
    if '|' not in display_name:
        return [], []
    chunks = [c.strip() for c in display_name.split('|') if c.strip()]

    # Skip "ACNH" prefix if present as the first chunk
    if chunks and chunks[0].upper() == "ACNH":
        chunks = chunks[1:]

    if not chunks:
        return [], []

    # "IGN1 | Island1 / IGN2 | Island2": index-aligned pairs
    pairs = nick_chain_pairs(display_name)
    if pairs:
        return list(dict.fromkeys(p[0] for p in pairs)), list(dict.fromkeys(p[1] for p in pairs))

    ign_opts = []
    island_opts = []

    if len(chunks) % 2 == 0:
        # Even number of chunks: treat as (IGN, Island) pairs
        # e.g., "IGN1 | Island1 | IGN2 | Island2" or "IGN1 | Island1"
        for i in range(0, len(chunks), 2):
            ign_opts.extend(split_options(chunks[i]))
            island_opts.extend(split_options(chunks[i + 1]))
    else:
        # Odd number of chunks (e.g., 1 or 3+): First is IGN, rest are Islands
        # e.g., "IGN1 | Island1 | Island2"
        ign_opts = split_options(chunks[0])
        for i in range(1, len(chunks)):
            island_opts.extend(split_options(chunks[i]))

    # Deduplicate results
    return list(dict.fromkeys(ign_opts)), list(dict.fromkeys(island_opts))


def is_strict_nick_match(ign_log_clean: str, island_log_clean: str, ign_opts: list[str], island_opts: list[str]) -> bool:
    """Return True only when both IGN and island from nickname match the flight log.

    Supports paired nick formats like "IGN1/IGN2 | Island1/Island2" by checking
    index-aligned pairs first; otherwise falls back to set membership for both fields.
    """
    if not ign_opts or not island_opts:
        return False

    island = island_key(island_log_clean)
    if len(ign_opts) == len(island_opts):
        for ign_opt, island_opt in zip(ign_opts, island_opts):
            if ign_log_clean == ign_opt and island == island_key(island_opt):
                return True

    return ign_log_clean in ign_opts and island in {island_key(o) for o in island_opts}


_ISLAND_SUFFIX = re.compile(r"\s+(?:island|isle)$")


def island_key(island_clean: str) -> str:
    """An island name for comparing, without a trailing "island"/"isle" word: members write
    "Bel | Sakura Island" for the island the game calls "Sakura" (names are at most 10
    characters, so the word is rarely part of the real name)."""
    return _ISLAND_SUFFIX.sub("", island_clean or "") or (island_clean or "")


def nickname_matches_flight(display_name: str, ign: str, origin_island: str) -> bool:
    """True when a member's "IGN | Island" nickname matches the flight exactly."""
    ign_opts, island_opts = parse_member_nick(display_name)
    return is_strict_nick_match(
        normalize_identity_text(ign), normalize_identity_text(origin_island), ign_opts, island_opts
    )


def nickname_contradicts_flight(display_name: str, ign: str, origin_island: str) -> bool:
    """True when a member's nickname names an "IGN | Island" identity that is not this flight.

    Fallback matches (saved characters, Dodo reveals) must not verify a traveler whose
    registered nickname says they are someone else; a nickname without "|" says nothing.
    """
    ign_opts, island_opts = parse_member_nick(display_name or "")
    if not ign_opts or not island_opts:
        return False
    return not nickname_matches_flight(display_name, ign, origin_island)


# Members who joined before the one-character/island rule may keep two identities.
LEGACY_TWO_IDENTITY_CUTOFF_UTC = datetime.datetime(2022, 9, 1, tzinfo=datetime.timezone.utc)
LEGACY_TWO_IDENTITY_LIMIT = 2


def calculate_max_identities(display_name: str) -> int:
    """Calculate the number of subscriptions required based on nickname slots and options.

    Every distinct IGN and island counts, whether separated by | or /, so
    "IGN | Isl1/Isl2 | Isl3" and "IGN | Isl1 | Isl2 | Isl3" both claim 3 islands.
    The total is the larger of the IGN count and the island count, so
    "IGN1 | Island1 / IGN2 | Island2" (two characters) counts 2.
    """
    if not display_name or '|' not in normalize_nick_separators(display_name):
        return 1
    ign_opts, island_opts = parse_member_nick(display_name)
    return max(1, len(ign_opts), len(island_opts))


def get_allowed_identity_count(joined_at: datetime.datetime | None, sub_count: int) -> int:
    """Return how many nickname identities a member may currently have.

    Legacy members who joined before the one-character/island rule took effect
    are allowed to keep up to two existing character/island identities.
    """
    allowed = max(1, sub_count)
    if joined_at is None:
        return allowed

    if joined_at.tzinfo is None:
        joined_at = joined_at.replace(tzinfo=datetime.timezone.utc)
    else:
        joined_at = joined_at.astimezone(datetime.timezone.utc)

    if joined_at < LEGACY_TWO_IDENTITY_CUTOFF_UTC:
        allowed = max(allowed, LEGACY_TWO_IDENTITY_LIMIT)
    return allowed
