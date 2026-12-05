"""Step 2 of the auth schema cleanup: derived and duplicated columns are no longer written."""

import json

from conftest import raw
from utils import database


def test_previous_login_table_is_upgraded_and_takes_new_sign_ins(scratch_db):
    # The layout the previous model created: no provider, role_count NOT NULL with no default
    raw("CREATE TABLE website_login_events (id BIGINT AUTO_INCREMENT PRIMARY KEY, user_id VARCHAR(64) NOT NULL, "
                "username VARCHAR(255), discord_name VARCHAR(255), global_name VARCHAR(255), account_name VARCHAR(255), "
                "nickname VARCHAR(255), avatar TEXT, roles TEXT NOT NULL, role_count INTEGER NOT NULL, "
                "is_admin INTEGER NOT NULL, is_mod INTEGER NOT NULL, ip_address VARCHAR(64), user_agent TEXT, "
                "return_to TEXT, discord_message_id VARCHAR(64), discord_channel_id VARCHAR(64), "
                "discord_guild_id VARCHAR(64), created_at VARCHAR(40) NOT NULL)")
    raw("INSERT INTO website_login_events (user_id, account_name, roles, role_count, is_admin, is_mod, created_at) "
        "VALUES ('1', 'patreon:old', '[]', 0, 0, 0, '2026-01-01T00:00:00Z')")

    from api import dashboard
    database.ensure_schema()
    from api.flask_api import _record_website_login
    _record_website_login({"user_id": "2", "provider": "twitch", "username": "Bitty", "account_name": "bitty",
                           "roles": ["ChoTato Club"], "created_at": "2026-12-01T00:00:00Z"})

    conn = database.connect_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM website_login_events ORDER BY id").fetchall()]
    conn.close()
    # MariaDB keeps the derived column but makes it nullable, so new sign-ins can leave it out
    assert rows[1]["role_count"] is None
    assert (rows[0]["provider"], rows[0]["account_name"]) == (None, "patreon:old")   # history kept
    assert (rows[1]["provider"], rows[1]["account_name"], json.loads(rows[1]["roles"])) == (
        "twitch", "bitty", ["ChoTato Club"])


def test_links_no_longer_store_sub_tier_but_the_payload_still_has_it(scratch_db):
    # An existing links table still has the old sub_tier column; new rows simply leave it empty
    raw("CREATE TABLE user_provider_links (provider VARCHAR(32) NOT NULL, provider_user_id VARCHAR(128) NOT NULL, "
                "unified_user_id VARCHAR(128) NOT NULL, email VARCHAR(255), username VARCHAR(255), avatar VARCHAR(512), "
                "roles_json TEXT, sub_tier VARCHAR(64), raw_profile_json TEXT, created_at INTEGER NOT NULL, "
                "updated_at INTEGER NOT NULL, PRIMARY KEY (provider, provider_user_id))")

    from utils import unified_auth
    account = unified_auth.provision_or_link_unified_account(
        provider="discord", provider_user_id="555", username="Choco",
        roles=[unified_auth.TIER_NAME_TO_ROLE_ID["ChoColate"]],
    )
    assert account["sub_tier"] == "ChoColate"

    conn = database.connect_db()
    stored = dict(conn.execute("SELECT * FROM user_provider_links").fetchone())
    conn.close()
    assert stored["sub_tier"] is None
