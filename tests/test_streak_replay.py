"""replay_streak rebuilds exactly the streak that check-in by check-in (apply_checkin) produces."""

import random
from datetime import date, timedelta

import pytest

from utils.passport_stamps import Streak, apply_checkin, replay_streak


def _fold(days):
    """What stamping these days one by one gives, and the check-in rows it leaves behind."""
    streak, rows = Streak(), []
    for d in days:
        result = apply_checkin(streak, d)
        if result.checked_in:
            rows.append((d.isoformat(), 0))
            if result.grace_day:
                rows.append((result.grace_day.isoformat(), 1))
        streak = result.streak
    return streak, rows


@pytest.mark.parametrize("seed", range(300))
def test_replay_matches_checking_in(seed):
    rng = random.Random(seed)
    day, days = date(2026, 1, 1), []
    for _ in range(rng.randint(0, 120)):
        # Mostly consecutive days, some single misses (grace), some longer breaks
        day += timedelta(days=rng.choices([1, 2, 3, 6], weights=[70, 15, 10, 5])[0])
        days.append(day)
    folded, rows = _fold(days)
    rng.shuffle(rows)  # row order in the database is not guaranteed
    assert replay_streak(rows) == folded


def test_examples():
    d = date(2026, 3, 1)
    assert replay_streak([]) == Streak()
    # 6 days, miss one (ticket spent), stamp again: the 7th streak day earns the ticket back
    rows = [((d + timedelta(days=i)).isoformat(), 0) for i in range(6)]
    rows += [((d + timedelta(days=6)).isoformat(), 1), ((d + timedelta(days=7)).isoformat(), 0)]
    s = replay_streak(rows)
    assert (s.current, s.longest, s.total, s.grace_tickets) == (7, 7, 7, 1)
    # A one-day gap with no grace row restarts the streak
    s = replay_streak([(d.isoformat(), 0), ((d + timedelta(days=2)).isoformat(), 0)])
    assert (s.current, s.longest, s.grace_tickets) == (1, 1, 1)
