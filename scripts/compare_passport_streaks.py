"""Compare each member's stored streak (user_passport_progress) with the one replayed from user_checkins.

Read-only. Run before switching the passport to replayed streaks: any member listed here has stored
numbers the check-in history doesn't add up to, which should be understood first.

Usage (from the repo root, where the bot's .env is):
    python scripts/compare_passport_streaks.py           # summary and the first 25 differences
    python scripts/compare_passport_streaks.py --all     # every difference
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.database import connect_db  # noqa: E402
from utils.passport_stamps import STARTING_GRACE_TICKETS, Streak, _to_day, replay_streak  # noqa: E402

FIELDS = ("current", "longest", "total", "last_day", "grace_tickets")
# The stored table, or where it was moved once the passport switched to replayed streaks
TABLES = ("user_passport_progress", "user_passport_progress_legacy")


def _stored_rows(conn) -> tuple[str, list]:
    for table in TABLES:
        try:
            rows = conn.execute(
                f"SELECT user_id, current_streak, longest_streak, total_checkins, last_checkin_day, grace_tickets "
                f"FROM {table}"
            ).fetchall()
            return table, rows
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    raise SystemExit("No user_passport_progress table (or _legacy copy) to compare against.")


def _stored(row) -> Streak:
    return Streak(
        current=int(row[1] or 0),
        longest=int(row[2] or 0),
        total=int(row[3] or 0),
        last_day=_to_day(row[4]),
        grace_tickets=int(row[5] if row[5] is not None else STARTING_GRACE_TICKETS),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--all", action="store_true", help="list every difference, not just the first 25")
    args = parser.parse_args()

    conn = connect_db()
    try:
        table, stored_rows = _stored_rows(conn)
        stored_by_user = {str(r[0]): _stored(r) for r in stored_rows}
        users = list(stored_by_user)
        history: dict[str, list] = defaultdict(list)
        for r in conn.execute("SELECT user_id, day, is_grace FROM user_checkins").fetchall():
            history[str(r[0])].append((r[1], r[2]))
        orphan_checkins = sorted(set(history) - set(users))

        diffs = []
        by_field: Counter = Counter()
        for uid in users:
            stored = stored_by_user[uid]
            replayed = replay_streak(history.get(uid, []))
            changed = [f for f in FIELDS if getattr(stored, f) != getattr(replayed, f)]
            if changed:
                by_field.update(changed)
                diffs.append((uid, {f: (getattr(stored, f), getattr(replayed, f)) for f in changed}))
    finally:
        conn.close()

    print(f"Stored streaks read from {table}")
    print(f"Members with a stored streak: {len(users)}")
    print(f"Matching the replay:          {len(users) - len(diffs)}")
    print(f"Different:                    {len(diffs)}")
    for field, n in by_field.most_common():
        print(f"    {field}: {n}")
    print(f"Check-ins with no stored streak: {len(orphan_checkins)} member(s)")

    for uid, fields in diffs if args.all else diffs[:25]:
        parts = ", ".join(f"{f} stored={s!s} replayed={r!s}" for f, (s, r) in fields.items())
        print(f"  {uid}: {parts}")
    if not args.all and len(diffs) > 25:
        print(f"  ... {len(diffs) - 25} more (use --all)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
