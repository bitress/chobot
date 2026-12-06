"""/unwarn removes a member's warnings only: their bans, kicks, notes, admits and flags live in
the same table and must survive it."""

import asyncio
import time

from sqlalchemy import select

from utils.database import connect_db
from utils.db_models import Warning

W = Warning.__table__
USER, OTHER, GUILD = 9001, 9002, 42


def test_unwarn_removes_only_warnings():
    from bots.flight_logger import FlightLoggerCog
    now = int(time.time())
    with connect_db() as conn:
        for uid, action in [(USER, "WARN"), (USER, "WARN"), (USER, "BAN"), (USER, "KICK"), (USER, "NOTE"),
                            (USER, "ADMIT"), (USER, "FLAG"), (USER, "TIMEOUT"), (OTHER, "WARN")]:
            conn.run(W.insert().values(user_id=uid, guild_id=GUILD, action_type=action, timestamp=now))
        conn.commit()

    assert asyncio.run(FlightLoggerCog.remove_all_warnings(None, USER, GUILD)) == 2

    with connect_db() as conn:
        left = sorted(r[0] for r in conn.run(select(W.c.action_type).where(W.c.user_id == USER)).fetchall())
        other = conn.run(select(W.c.id).where(W.c.user_id == OTHER)).fetchall()
    assert left == ["ADMIT", "BAN", "FLAG", "KICK", "NOTE", "TIMEOUT"]
    assert len(other) == 1
