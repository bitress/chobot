"""Moderation history is kept, but only the last 3 days' WARN/TIMEOUT/BAN rows count as strikes."""

import time

from utils.database import connect_db
from utils.db_models import Warning

W = Warning.__table__


def test_strikes_count_only_the_last_three_days():
    from api.control_panel import _discord_strikes, _web_strikes
    now = int(time.time())
    old, recent = now - 4 * 86400, now - 3600
    rows = [
        dict(user_id=1, action_type="WARN", timestamp=recent),
        dict(user_id=1, action_type="BAN", timestamp=recent),
        dict(user_id=1, action_type="WARN", timestamp=old),      # history, no longer a strike
        dict(user_id=1, action_type="NOTE", timestamp=recent),   # never a strike
        dict(user_id=2, action_type="TIMEOUT", timestamp=old),
        dict(web_user_id="cp_usr_a", action_type="WARN", timestamp=recent),
        dict(web_user_id="cp_usr_a", action_type="WARN", timestamp=old),
        dict(web_user_id="cp_usr_b", action_type="BAN", timestamp=old),
    ]
    with connect_db() as conn:
        for r in rows:
            conn.run(W.insert().values(guild_id=42, **r))
        conn.commit()
        discord = {r[0]: r[1] for r in conn.run(_discord_strikes()).fetchall() if r[0] is not None}
        web = _web_strikes(conn)
    assert discord == {1: 2}
    assert web == {"cp_usr_a": 1}
