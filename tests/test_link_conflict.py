"""Linking a login that already belongs to another account is refused (Discord used to move it)."""

import pytest

from utils import database
from utils.config import Config

ALICE = "111111111111111111"   # Discord-first account: unified id is the snowflake
BOB_WEB = "u_patreon_p2"       # Patreon-first account with no Discord yet
BOB_DISCORD = "222222222222222222"


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DB_BACKEND", "sqlite", raising=False)
    monkeypatch.setattr(Config, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(Config, "SQLITE_DB_PATH", str(tmp_path / "t.db"), raising=False)
    database.get_engine.cache_clear()
    monkeypatch.setattr(database, "_schema_ready", False)

    from utils import unified_auth
    monkeypatch.setattr(unified_auth, "_link_columns_ready", False)
    monkeypatch.setattr(unified_auth, "_link_columns_retry_at", 0)

    conn = database.connect_db()
    unified_auth._ensure_unified_auth_tables(conn)
    for uid, provider, pid in ((ALICE, "discord", ALICE), (BOB_WEB, "patreon", "p2")):
        conn.execute("INSERT INTO unified_accounts VALUES (?, 'name', NULL, NULL, ?, 1, 1)", (uid, provider))
        conn.execute(
            "INSERT INTO user_provider_links (provider, provider_user_id, unified_user_id, created_at, updated_at) "
            "VALUES (?, ?, ?, 1, 1)", (provider, pid, uid))
    conn.commit()
    conn.close()
    yield unified_auth
    database.get_engine.cache_clear()


def test_unlinked_login_can_be_linked(db):
    assert db.linked_elsewhere("discord", BOB_DISCORD, BOB_WEB) is None


def test_relinking_own_login_is_fine(db):
    assert db.linked_elsewhere("discord", ALICE, ALICE) is None


def test_login_owned_by_another_account_is_refused(db):
    assert db.linked_elsewhere("discord", ALICE, BOB_WEB) == ALICE
    assert db.linked_elsewhere("patreon", "p2", ALICE) == BOB_WEB


def test_active_id_given_as_a_linked_provider_id_resolves_to_its_account(db):
    # Bob's account is named by his Patreon id: still Bob's account, so Alice's Discord is refused
    assert db.linked_elsewhere("discord", ALICE, "p2") == ALICE
    assert db.linked_elsewhere("patreon", "p2", "p2") is None


def test_refused_link_leaves_the_row_alone(db):
    assert db.linked_elsewhere("discord", ALICE, BOB_WEB) == ALICE
    assert db.get_provider_link("discord", ALICE)["unified_user_id"] == ALICE
