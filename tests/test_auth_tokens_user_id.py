"""auth_tokens.user_id: sessions are tied to their account, and revoking one user is an indexed DELETE."""

import json
import time

import pytest

from utils import database
from utils.config import Config

DISCORD_FIRST = "111111111111111111"   # account id is the Discord snowflake
WEB_FIRST = "u_patreon_p1"             # began on Patreon, Discord linked later
WEB_DISCORD = "222222222222222222"
OTHER = "333333333333333333"


@pytest.fixture()
def tokens(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    from utils import auth_tokens
    monkeypatch.setattr(auth_tokens, "_user_id_column_ready", False)
    monkeypatch.setattr(auth_tokens, "_user_id_column_retry_at", 0)
    monkeypatch.setattr(auth_tokens, "_auth_tokens", {})
    yield auth_tokens
    database.get_engine.cache_clear()


def _rows():
    conn = database.connect_db()
    try:
        return {r["user_id"]: r for r in conn.execute("SELECT * FROM auth_tokens").fetchall()}
    finally:
        conn.close()


def _link_discord(discord_id, account_id):
    conn = database.connect_db()
    conn.execute("CREATE TABLE IF NOT EXISTS user_provider_links (provider TEXT, provider_user_id TEXT, "
                 "unified_user_id TEXT)")
    conn.execute("INSERT INTO user_provider_links VALUES ('discord', ?, ?)", (discord_id, account_id))
    conn.commit()
    conn.close()


def test_new_session_stores_its_account(tokens):
    tokens.make_auth_token({"user_id": DISCORD_FIRST, "username": "a"})
    assert set(_rows()) == {DISCORD_FIRST}


def test_old_table_gets_the_column_and_existing_sessions_are_backfilled(tokens):
    conn = database.connect_db()
    conn.execute("DROP TABLE IF EXISTS auth_tokens")  # the current model's table: replace with the old layout
    conn.execute("CREATE TABLE auth_tokens (token_hash VARCHAR(64) PRIMARY KEY, user_json TEXT NOT NULL, "
                 "expires_at INTEGER NOT NULL, created_at INTEGER NOT NULL)")
    far = int(time.time()) + 3600
    conn.execute("INSERT INTO auth_tokens VALUES ('h1', ?, ?, 1)", (json.dumps({"user_id": OTHER}), far))
    conn.execute("INSERT INTO auth_tokens VALUES ('h2', '{}', ?, 1)", (far,))
    conn.commit()
    conn.close()

    tokens.make_auth_token({"user_id": DISCORD_FIRST})
    rows = _rows()
    assert rows[OTHER]["token_hash"] == "h1"
    assert rows[None]["token_hash"] == "h2"   # no user_id in the payload: left empty
    assert DISCORD_FIRST in rows


def test_revoke_by_discord_id_reaches_an_account_that_began_elsewhere(tokens):
    _link_discord(WEB_DISCORD, WEB_FIRST)
    web = tokens.make_auth_token({"user_id": WEB_FIRST})
    other = tokens.make_auth_token({"user_id": OTHER})

    assert tokens.revoke_user_auth_tokens(WEB_DISCORD) == 1
    assert set(_rows()) == {OTHER}
    assert tokens.get_auth_user(web) is None
    assert tokens.get_auth_user(other) == {"user_id": OTHER}


def test_revoke_by_account_id_ends_every_session(tokens):
    a = tokens.make_auth_token({"user_id": DISCORD_FIRST})
    b = tokens.make_auth_token({"user_id": DISCORD_FIRST})
    tokens.make_auth_token({"user_id": OTHER})

    assert tokens.revoke_user_auth_tokens(DISCORD_FIRST) == 2
    assert tokens.get_auth_user(a) is None and tokens.get_auth_user(b) is None
    assert set(_rows()) == {OTHER}


def test_refreshed_session_keeps_its_account(tokens):
    tok = tokens.make_auth_token({"user_id": DISCORD_FIRST, "roles": []})
    tokens.update_auth_user(tok, {"user_id": DISCORD_FIRST, "roles": ["x"]})
    assert set(_rows()) == {DISCORD_FIRST}
    assert tokens.revoke_user_auth_tokens(DISCORD_FIRST) == 1
