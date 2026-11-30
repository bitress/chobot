"""Re-check open "too many identities" flags with the current nickname rules.

Flags raised before "IGN1 | Island1 / IGN2 | Island2" was read as two characters
(e.g. "Bean | Muffin/Ari | Fleurs" counted as 3) are authorised if the nickname they
were flagged under now fits the member's allowance. For each one it:
  - marks the visit authorised (verdict 'verified', handled by ChoBot),
  - deletes the bot's auto FLAG warning for that visit,
  - closes the #flight-logs alert (CASE CLOSED: AUTHORIZED).
Only pending flags are touched: anything a mod already handled is left alone.

Usage (from the repo root, where the bot's .env is):
    python scripts/recheck_identity_flags.py            # dry run: lists what it would fix
    python scripts/recheck_identity_flags.py --apply    # fixes them
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.database import connect_db  # noqa: E402
from utils.flight_matching import calculate_max_identities, nick_chain_pairs  # noqa: E402

HANDLED_BY = "ChoBot (nickname re-check)"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="fix the flags (default: dry run)")
    args = parser.parse_args()

    with connect_db() as conn:
        rows = conn.execute(
            "SELECT id, ign, origin_island, logger_detail, alert_channel_id, alert_message_id "
            "FROM island_visits WHERE logger_verdict = 'identity_limit' AND review_status = 'pending' "
            "ORDER BY id"
        ).fetchall()

    fixes, still = [], 0
    for visit_id, ign, origin, raw_detail, channel_id, message_id in rows:
        try:
            detail = json.loads(raw_detail or "{}")
        except ValueError:
            continue
        nickname = (detail.get("member") or {}).get("name") or ""
        allowed = detail.get("allowed")
        old = detail.get("identities")
        # Only the format this fix changed; other flags stay with the mods
        if not nickname or not isinstance(allowed, int) or not nick_chain_pairs(nickname):
            continue
        now_count = calculate_max_identities(nickname)
        if now_count <= allowed:
            fixes.append((visit_id, ign, origin, nickname, old, now_count, allowed, detail, channel_id, message_id))
        else:
            still += 1

    print(f"{len(rows)} open identity flags; {len(fixes)} in the IGN1 | Island1 / IGN2 | Island2 format "
          f"now pass, {still} in that format are still over the limit.\n")
    for visit_id, ign, origin, nickname, old, now_count, allowed, *_ in fixes:
        print(f"  #{visit_id}  {ign} from {origin}  \"{nickname}\": {old} -> {now_count} identities (allowed {allowed})")

    if not args.apply:
        if fixes:
            print("\nDry run. Re-run with --apply to authorise these.")
        return 0

    from utils.flight_discord import close_flight_alert

    now = int(time.time())
    closed = 0
    for visit_id, ign, origin, nickname, old, now_count, allowed, detail, channel_id, message_id in fixes:
        reason = (
            f"Re-checked: \"{nickname}\" is {now_count} identit{'y' if now_count == 1 else 'ies'} "
            f"(IGN1 | Island1 / IGN2 | Island2 reads as separate characters), within the {allowed} allowed."
        )
        new_detail = {**detail, "identities": now_count, "rechecked_at": now,
                      "previous_verdict": "identity_limit", "reason": reason}
        with connect_db() as conn:
            conn.execute(
                "UPDATE island_visits SET logger_verdict = 'verified', logger_detail = ?, "
                "review_status = 'authorised', authorized = 1, handled_by = ?, handled_at = ? "
                "WHERE id = ? AND review_status = 'pending'",
                (json.dumps(new_detail), HANDLED_BY, now, visit_id),
            )
            conn.execute(
                "DELETE FROM warnings WHERE visit_id = ? AND action_type = 'FLAG' "
                "AND reason LIKE 'Auto-flagged: Nickname identity mismatch%'",
                (visit_id,),
            )
            conn.commit()
        member = detail.get("member") or {}
        if channel_id and message_id and close_flight_alert(
            channel_id, message_id, "authorise", "ChoBot",
            target_id=member.get("id"), target_name=nickname, reason=reason,
        ):
            closed += 1

    print(f"\nAuthorised {len(fixes)} flights; closed {closed} #flight-logs alerts.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
