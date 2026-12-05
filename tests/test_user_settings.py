"""user_settings: one row per user id replacing four one-row-per-user tables."""

import pytest

from utils import database
from utils.config import Config

DISCORD = "111111111111111111"
WEB = "u_patreon_p1"


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)
    from utils import user_settings
    monkeypatch.setattr(user_settings, "_ready", False)
    yield user_settings
    database.get_engine.cache_clear()


def _sql(sql, params=()):
    conn = database.connect_db()
    try:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
        return [tuple(r) for r in rows]
    finally:
        conn.close()


def _tables():
    return {r[0] for r in _sql("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _restart(settings):
    settings._ready = False


def test_old_tables_are_moved_in_and_set_aside(settings):
    _sql("CREATE TABLE user_sub_rules_accepted (user_id TEXT PRIMARY KEY, accepted_at TEXT)")
    _sql("CREATE TABLE user_order_rules_accepted (user_id TEXT PRIMARY KEY, accepted_at TEXT)")
    _sql("CREATE TABLE user_catalog_prefs (user_id VARCHAR(64) PRIMARY KEY, language VARCHAR(16) NOT NULL, "
         "updated_at INTEGER NOT NULL)")
    _sql("CREATE TABLE user_privacy_settings (user_id VARCHAR(64) PRIMARY KEY, hide_presence INTEGER NOT NULL, "
         "updated_at BIGINT NOT NULL)")
    for uid in (DISCORD, WEB):
        _sql("INSERT INTO user_sub_rules_accepted VALUES (?, '2026-01-01T00:00:00')", (uid,))
    _sql("INSERT INTO user_order_rules_accepted VALUES (?, '2026-02-02T00:00:00')", (DISCORD,))
    _sql("INSERT INTO user_catalog_prefs VALUES (?, 'JPja', 1)", (DISCORD,))
    _sql("INSERT INTO user_privacy_settings VALUES (?, 1, 1)", (WEB,))

    assert settings.rules_accepted_at("sub", [WEB]) == "2026-01-01T00:00:00"
    assert settings.rules_accepted_at("order", [WEB, DISCORD]) == "2026-02-02T00:00:00"
    assert settings.rules_accepted_at("order", [WEB]) is None
    assert settings.catalog_language(DISCORD) == "JPja"
    assert settings.hide_presence(WEB) is True and settings.hide_presence(DISCORD) is False

    tables = _tables()
    assert "user_settings" in tables
    for old in ("user_sub_rules_accepted", "user_order_rules_accepted", "user_catalog_prefs", "user_privacy_settings"):
        assert old not in tables and f"{old}_legacy" in tables


def test_revoked_acceptance_stays_revoked_after_a_restart(settings):
    _sql("CREATE TABLE user_sub_rules_accepted (user_id TEXT PRIMARY KEY, accepted_at TEXT)")
    _sql("INSERT INTO user_sub_rules_accepted VALUES (?, '2026-01-01T00:00:00')", (DISCORD,))
    settings.revoke_rules("sub", [DISCORD])
    _restart(settings)
    assert settings.rules_accepted_at("sub", [DISCORD]) is None


def test_accept_revoke_and_restore_across_ids(settings):
    settings.accept_rules("sub", [DISCORD, WEB, DISCORD, ""], "2026-03-03T00:00:00")
    snapshot = settings.rules_acceptances("sub", [DISCORD, WEB])
    assert sorted(s["user_id"] for s in snapshot) == sorted([DISCORD, WEB])

    settings.revoke_rules("sub", [DISCORD, WEB])
    assert settings.rules_accepted_at("sub", [DISCORD, WEB]) is None
    assert settings.rules_acceptances("sub", [DISCORD, WEB]) == []

    assert settings.restore_rules("sub", snapshot) is True
    assert settings.rules_accepted_at("sub", [WEB]) == "2026-03-03T00:00:00"


def test_settings_share_one_row_and_dont_overwrite_each_other(settings):
    settings.set_catalog_language(DISCORD, "EUfr")
    settings.accept_rules("order", [DISCORD], "2026-04-04T00:00:00")
    conn = database.connect_db()
    settings.set_hide_presence(conn, DISCORD, True)
    conn.commit()
    conn.close()
    settings.revoke_rules("order", [DISCORD])

    rows = _sql("SELECT user_id, sub_rules_accepted_at, order_rules_accepted_at, hide_presence, catalog_language "
                "FROM user_settings")
    assert rows == [(DISCORD, None, None, 1, "EUfr")]


def test_passport_frame_moves_in_and_older_settings_tables_get_the_column(settings):
    # A user_settings table from before passport_frame, and the old progress table
    _sql("DROP TABLE IF EXISTS user_settings")
    _sql("CREATE TABLE user_settings (user_id VARCHAR(64) PRIMARY KEY, sub_rules_accepted_at VARCHAR(64), "
         "order_rules_accepted_at VARCHAR(64), hide_presence INTEGER NOT NULL DEFAULT 0, "
         "catalog_language VARCHAR(16), updated_at BIGINT NOT NULL DEFAULT 0)")
    _sql("INSERT INTO user_settings (user_id, catalog_language) VALUES (?, 'JPja')", (DISCORD,))
    _sql("CREATE TABLE user_passport_progress (user_id VARCHAR(64) PRIMARY KEY, current_streak INTEGER, "
         "longest_streak INTEGER, total_checkins INTEGER, last_checkin_day VARCHAR(10), grace_tickets INTEGER, "
         "equipped_frame VARCHAR(32), updated_at BIGINT)")
    _sql("INSERT INTO user_passport_progress VALUES (?, 3, 9, 20, '2026-01-01', 1, 'leaf', 1)", (DISCORD,))
    _sql("INSERT INTO user_passport_progress VALUES (?, 1, 1, 1, '2026-01-01', 1, NULL, 1)", (WEB,))
    # As if this database predated the migrations: the next start runs the baseline over it
    _sql("DELETE FROM alembic_version")
    database._schema_ready = False

    conn = database.connect_db()
    try:
        assert settings.passport_frame(conn, DISCORD) == "leaf"
        assert settings.passport_frame(conn, WEB) is None
        settings.set_passport_frame(conn, WEB, "gold")
        conn.commit()
        assert settings.passport_frame(conn, WEB) == "gold"
    finally:
        conn.close()
    assert settings.catalog_language(DISCORD) == "JPja"   # the existing row kept its other settings
    tables = _tables()
    assert "user_passport_progress" not in tables and "user_passport_progress_legacy" in tables
