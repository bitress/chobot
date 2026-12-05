"""ChoBot's log file (bot.log): where it is written, rotation, and reading it back for the
dashboard's Logs page (owner only, /dashboard/api/bot-log).

The file lives next to ChoBot (Config.LOG_FILE), not wherever the process was started from,
and rotates at LOG_MAX_MB into LOG_BACKUPS old copies (bot.log.1, bot.log.2, ...).

Reading: `read_log()` tails the end of the file, or continues from an offset the previous call
returned, so the page polls for only what's new. Lines are parsed into time / level / source /
message, with traceback lines attached to the entry above them, and anything that looks like a
secret is masked before it leaves the machine.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import re
import time
from pathlib import Path

LOG_FORMAT = "%(asctime)s - %(levelname)s - %(name)s - %(message)s"
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_RANK = {name: i for i, name in enumerate(LEVELS)}

TAIL_BYTES = 2 * 1024 * 1024      # how far back the first load looks
CHUNK_BYTES = 1024 * 1024         # most new data returned per poll
MAX_ENTRIES = 2000
MAX_MESSAGE_CHARS = 20_000

_LINE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:,\d{3})?) - (DEBUG|INFO|WARNING|ERROR|CRITICAL) - (.+?) - (.*)$"
)

# Secrets that may end up in a log line. Order matters: specific shapes first.
_REDACTIONS = (
    # Authorization: Bearer <token>
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [redacted]"),
    # Discord bot tokens
    (re.compile(r"\b[MNO][A-Za-z\d_-]{20,40}\.[A-Za-z\d_-]{6}\.[A-Za-z\d_-]{27,}\b"), "[redacted-token]"),
    # Twitch oauth tokens
    (re.compile(r"(?i)\boauth:[a-z0-9]{20,}"), "oauth:[redacted]"),
    # user:password@host in URLs and DSNs
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s:/@]+):[^\s@/]+@"), r"\1:[redacted]@"),
    # Discord webhook URLs carry their secret in the path
    (re.compile(r"(?i)(/api/webhooks/\d+/)[A-Za-z0-9_-]+"), r"\1[redacted]"),
    # key=value / key: value / "key": "value"
    (re.compile(
        r"(?i)([\"']?\b(?:password|passwd|pwd|secret|client_secret|api[_-]?key|access[_-]?key|secret[_-]?key|"
        r"token|access_token|refresh_token|authorization|cookie)\b[\"']?\s*[:=]\s*[\"']?)"
        r"([^\s\"'&,;}]+)"),
     r"\1[redacted]"),
)


def redact(text: str) -> str:
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return text


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

class _RotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that keeps logging when Windows won't let it rename the file
    (another process, e.g. the instance being replaced on restart, still has it open).
    It tries again a minute later instead of on every record."""

    _retry_at = 0.0

    def shouldRollover(self, record):
        if time.monotonic() < self._retry_at:
            return False
        return super().shouldRollover(record)

    def doRollover(self):
        try:
            super().doRollover()
        except OSError:
            self._retry_at = time.monotonic() + 60
            if self.stream is None:
                self.stream = self._open()


def file_handler(path: str | os.PathLike, max_mb: int, backups: int) -> logging.Handler:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if max_mb <= 0:
        return logging.FileHandler(path, encoding="utf-8")
    return _RotatingFileHandler(path, maxBytes=max_mb * 1024 * 1024, backupCount=max(backups, 0),
                                encoding="utf-8", delay=False)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _file_id(st: os.stat_result) -> str:
    """Changes when the file is replaced (rotated): on Windows st_ino is the NTFS file index."""
    return f"{st.st_ino}-{getattr(st, 'st_birthtime_ns', None) or st.st_ctime_ns}" if st.st_ino else str(st.st_ctime_ns)


def _parse(text: str) -> list[dict]:
    entries: list[dict] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        m = _LINE.match(line)
        if m:
            entries.append({"time": m.group(1), "level": m.group(2), "source": m.group(3), "message": m.group(4)})
        elif entries:
            # Traceback and other continuation lines belong to the entry above
            if len(entries[-1]["message"]) < MAX_MESSAGE_CHARS:
                entries[-1]["message"] += "\n" + line
        else:
            entries.append({"time": None, "level": None, "source": None, "message": line})
    for e in entries:
        if len(e["message"]) > MAX_MESSAGE_CHARS:
            e["message"] = e["message"][:MAX_MESSAGE_CHARS] + " …"
        e["message"] = redact(e["message"])
    return entries


def _keep(entry: dict, min_rank: int, query: str) -> bool:
    if min_rank and _RANK.get(entry["level"] or "INFO", 1) < min_rank:
        return False
    if query and query not in (entry["message"] + " " + (entry["source"] or "")).lower():
        return False
    return True


def read_log(path: str | os.PathLike, *, lines: int = 500, after: int | None = None, file_id: str | None = None,
             level: str | None = None, query: str | None = None) -> dict:
    """The newest `lines` entries, or (with `after` and the `file_id` a previous call returned)
    only what was written since. A rotated or truncated file starts over from its tail."""
    path = Path(path)
    lines = min(max(int(lines or 500), 1), MAX_ENTRIES)
    min_rank = _RANK.get((level or "").upper(), 0)
    query = (query or "").strip().lower()[:200]

    try:
        st = path.stat()
    except FileNotFoundError:
        return {"ok": True, "exists": False, "file": None, "size": 0, "next_offset": 0,
                "reset": True, "truncated": False, "entries": []}
    fid = _file_id(st)
    size = st.st_size
    reset = after is None or file_id != fid or after > size or after < 0
    truncated = False

    with path.open("rb") as f:
        if reset:
            start = max(0, size - TAIL_BYTES)
            f.seek(start)
            data = f.read(size - start)
            if start:
                # Begin at a line that starts an entry, not mid-line or mid-traceback
                cut = data.find(b"\n")
                data = data[cut + 1:] if cut >= 0 else b""
                m = re.search(rb"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", data, re.M)
                data = data[m.start():] if m else data
                truncated = True
            end = size
        else:
            start = after
            if size - start > CHUNK_BYTES:
                start = size - CHUNK_BYTES       # fell too far behind: skip to the newest data
                truncated = True
            f.seek(start)
            data = f.read(size - start)
            if truncated:
                cut = data.find(b"\n")
                data = data[cut + 1:] if cut >= 0 else b""
            end = size
        # Leave an unfinished last line for the next poll
        if not data.endswith(b"\n"):
            cut = data.rfind(b"\n")
            end -= len(data) - (cut + 1)
            data = data[:cut + 1]

    entries = [e for e in _parse(data.decode("utf-8", errors="replace")) if _keep(e, min_rank, query)]
    if len(entries) > lines:
        entries = entries[-lines:]
        truncated = True
    return {"ok": True, "exists": True, "file": fid, "size": size, "next_offset": end,
            "reset": reset, "truncated": truncated, "entries": entries}
