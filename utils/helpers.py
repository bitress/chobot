"""
Helper Utilities Module
Common functions used across bots and APIs
"""

import functools
import re
import unicodedata
try:
    from thefuzz import process, fuzz
except ImportError:
    import difflib

    class _FuzzFallback:
        @staticmethod
        def ratio(s1, s2):
            return int(difflib.SequenceMatcher(None, str(s1), str(s2)).ratio() * 100)

        @staticmethod
        def partial_ratio(s1, s2):
            s1, s2 = str(s1), str(s2)
            if not s1 or not s2:
                return 0
            if s1 in s2 or s2 in s1:
                return 100
            return int(difflib.SequenceMatcher(None, s1, s2).ratio() * 100)

    class _ProcessFallback:
        @staticmethod
        def extract(query, choices, limit=5):
            results = []
            for c in choices:
                score = int(difflib.SequenceMatcher(None, str(query).lower(), str(c).lower()).ratio() * 100)
                results.append((c, score))
            results.sort(key=lambda x: x[1], reverse=True)
            return results[:limit]

    fuzz = _FuzzFallback()
    process = _ProcessFallback()

from utils import Config


def normalize_text(s: str) -> str:
    """Normalize text for searching"""
    s = s.lower().strip()
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def clean_text(text: str) -> str:
    """Cached wrapper: island/IGN matching calls this thousands of times per request on the same
    few dozen names, and the Unicode normalisation below is the expensive part."""
    if not text:
        return ""
    if isinstance(text, str) and len(text) <= 256:
        return _clean_text_cached(text)
    return _clean_text_uncached(text)


@functools.lru_cache(maxsize=4096)
def _clean_text_cached(text: str) -> str:
    return _clean_text_uncached(text)


def _clean_text_uncached(text: str) -> str:
    """Clean text for island matching: alphanumeric only, no accents, lowercase.

    Handles fancy Unicode bot names, including:
    - Mathematical styled letters (𝕙, 𝔹, ℂ…) — resolved by NFKD compatibility decomposition
    - Small capital letters (ᴀ, ʟ, ᴘ…) — resolved via Unicode character name lookup
    - CJK characters (Chinese, Japanese, Korean) — preserved as-is for player IGNs
    """
    if not text:
        return ""
    
    # First pass: identify and preserve CJK characters before normalization
    result = []
    for c in text:
        code_point = ord(c)
        is_cjk = (0x4E00 <= code_point <= 0x9FFF or    # CJK Unified Ideographs
                  0x3040 <= code_point <= 0x30FF or    # Hiragana & Katakana
                  0xAC00 <= code_point <= 0xD7AF or    # Hangul Syllables (complete characters)
                  0x3400 <= code_point <= 0x4DBF or    # CJK Extension A
                  0x20000 <= code_point <= 0x2A6DF or  # CJK Extension B
                  0x2A700 <= code_point <= 0x2B73F or  # CJK Extension C
                  0x2B740 <= code_point <= 0x2B81F or  # CJK Extension D
                  0x2B820 <= code_point <= 0x2CEAF or  # CJK Extension E
                  0x2CEB0 <= code_point <= 0x2EBEF)    # CJK Extension F
        
        if is_cjk:
            # Preserve CJK characters as-is
            result.append(c)
        elif c.isascii():
            # Keep ASCII characters
            if c.isalnum():
                result.append(c.lower())
        else:
            # Try NFKD normalization for fancy Unicode letters
            normalized = unicodedata.normalize('NFKD', c)
            # Strip combining marks
            no_marks = "".join(ch for ch in normalized if not unicodedata.category(ch).startswith('Mn'))
            
            # If it becomes ASCII after normalization, use it
            if no_marks and no_marks.isascii() and no_marks.isalnum():
                result.append(no_marks.lower())
            elif unicodedata.category(c).startswith('L'):
                # Try to extract ASCII letter from Unicode name for small capitals
                name = unicodedata.name(c, '')
                letter = next((p for p in reversed(name.split()) if len(p) == 1 and p.isalpha()), None)
                if letter:
                    result.append(letter.lower())
    
    return "".join(result)


def tokenize(s: str) -> set:
    """Tokenize text for searching"""
    s = normalize_text(s)
    return set(t for t in s.split(" ") if t)


def smart_threshold(query: str) -> int:
    """Determine fuzzy matching threshold based on query length"""
    qlen = len(normalize_text(query))
    if qlen <= 3:
        return 97
    if qlen <= 5:
        return 92
    if qlen <= 8:
        return 86
    return 80


def format_locations_text(locations_str: str):
    """Format locations for text output (Twitch)"""
    locs_list = list(dict.fromkeys(locations_str.split(", ")))
    sub_lookup = {clean_text(island) for island in Config.SUB_ISLANDS}
    order_lookup = {clean_text(island) for island in getattr(Config, "ORDER_BOT_ISLANDS", [])}
    free_islands = []
    sub_islands = []
    order_islands = []

    for loc in locs_list:
        loc_key = clean_text(loc)
        if loc_key in order_lookup:
            order_islands.append(loc)
        elif loc_key in sub_lookup:
            sub_islands.append(loc)
        else:
            free_islands.append(loc)

    parts = []
    if free_islands:
        formatted_free = " | ".join(free_islands).upper()
        label = "this Free Island" if len(free_islands) == 1 else "these Free Islands"
        parts.append(f"on {label}: {formatted_free}")

    if sub_islands:
        formatted_sub = " | ".join(sub_islands).upper()
        label = "this Sub Island" if len(sub_islands) == 1 else "these Sub Islands"
        parts.append(f"on {label}: {formatted_sub}")

    if order_islands:
        formatted_order = " | ".join(order_islands).upper()
        label = "this Order Bot Island" if len(order_islands) == 1 else "these Order Bot Islands"
        parts.append(f"on {label}: {formatted_order}")

    return " and ".join(parts)


def parse_locations_json(locations_str: str):
    """Parse locations for JSON API response"""
    locs_list = list(dict.fromkeys(locations_str.split(", ")))
    free_lookup = {clean_text(island) for island in Config.FREE_ISLANDS}
    sub_lookup = {clean_text(island) for island in Config.SUB_ISLANDS}
    order_lookup = {clean_text(island) for island in getattr(Config, "ORDER_BOT_ISLANDS", [])}
    free_islands = []
    sub_islands = []
    order_islands = []

    for loc in locs_list:
        loc_key = clean_text(loc)
        if loc_key in order_lookup:
            order_islands.append(loc)
        elif loc_key in sub_lookup:
            sub_islands.append(loc)
        elif loc_key in free_lookup:
            free_islands.append(loc)

    return free_islands, sub_islands, order_islands


def get_best_suggestions(query: str, keys: list, limit: int = 8) -> list:
    """Get best fuzzy match suggestions for a query"""
    qn = normalize_text(query)
    if not qn:
        return []

    q_tokens = tokenize(qn)
    thresh = smart_threshold(qn)

    # 1) Easy wins (very accurate)
    exact = [k for k in keys if k == qn]
    if exact:
        return exact[:limit]

    starts = [k for k in keys if k.startswith(qn)]
    if starts:
        return starts[:limit]

    contains = [k for k in keys if qn in k]
    if contains:
        return contains[:limit]

    # 2) Restrict candidates by token overlap
    if q_tokens:
        restricted = []
        for k in keys:
            kt = tokenize(k)
            if kt & q_tokens:
                restricted.append(k)
        candidates = restricted if restricted else keys
    else:
        candidates = keys

    q_token_count = len(q_tokens) if q_tokens else 1

    # 3) Fuzzy match – use token_set_ratio but penalise candidates with fewer
    #    tokens than the query so that a single-word item (e.g. "speaker") does
    #    not outscore a multi-word item (e.g. "pa speaker") when the query
    #    itself is multi-word.  token_set_ratio returns 100 whenever one set of
    #    tokens is a subset of the other, which would otherwise make "speaker"
    #    an equally good match for the query "pa speaker" as "pa speaker" itself.
    raw_matches = process.extract(
        qn,
        candidates,
        limit=limit * 2,
        scorer=fuzz.token_set_ratio
    )

    scored = []
    for candidate, base_score in raw_matches:
        k_token_count = len(tokenize(candidate)) or 1
        if k_token_count < q_token_count:
            adjusted = base_score * (k_token_count / q_token_count)
        else:
            adjusted = float(base_score)
        scored.append((candidate, adjusted))
    scored.sort(key=lambda x: x[1], reverse=True)

    filtered = [c for c, s in scored if s >= thresh]

    # 4) Plural/singular fallback
    if not filtered and qn.endswith("s") and len(qn) > 3:
        q2 = qn[:-1]
        # q2 is qn with the trailing 's' removed; token count is the same
        q2_token_count = q_token_count
        matches2 = process.extract(q2, candidates, limit=limit * 2, scorer=fuzz.token_set_ratio)
        scored2 = []
        for candidate, base_score in matches2:
            k_token_count = len(tokenize(candidate)) or 1
            if k_token_count < q2_token_count:
                adjusted = base_score * (k_token_count / q2_token_count)
            else:
                adjusted = float(base_score)
            scored2.append((candidate, adjusted))
        scored2.sort(key=lambda x: x[1], reverse=True)
        filtered = [c for c, s in scored2 if s >= smart_threshold(q2)]

    # Return unique, in order
    seen = set()
    out = []
    for k in filtered:
        if k not in seen:
            seen.add(k)
            out.append(k)
        if len(out) >= limit:
            break
    return out


def discord_to_plain_text(text: str | None) -> str:
    """A moderation reason written for Discord ("[Sub Rule #2](https://discord.com/...)",
    "<#channel>", "**bold**") as plain text, for website notices. Mirrors the site's
    discordToPlainText (chopaeng src/utils/discordText.ts)."""
    import re as _re

    if not text:
        return ""
    s = _re.sub(r"\[([^\]]+)\]\((?:https?://|<)[^)]*\)", r"\1", str(text))
    s = _re.sub(r"\b(the|our)\s+<#\d+>", "the sub rules", s, flags=_re.I)
    s = _re.sub(r"<#\d+>", "the sub rules", s)
    s = _re.sub(r"<@!?\d+>", "a member", s)
    s = _re.sub(r"<@&\d+>", "a role", s)
    s = _re.sub(r"<a?:\w+:\d+>", "", s)
    s = _re.sub(r"<t:(\d+)(?::[a-zA-Z])?>", lambda m: __import__("datetime").datetime.fromtimestamp(int(m.group(1))).strftime("%b %d, %Y %H:%M"), s)
    s = _re.sub(r"<(https?://[^>]+)>", r"\1", s)
    s = _re.sub(r"\*\*(.+?)\*\*", r"\1", s)
    s = _re.sub(r"__(.+?)__", r"\1", s)
    s = _re.sub(r"~~(.+?)~~", r"\1", s)
    s = _re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()
