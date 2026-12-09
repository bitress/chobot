"""Baseline: every table as of December 2026, and every older layout brought up to it.

Before Alembic, each module created its own tables and added columns with ALTER TABLE at
startup. This revision replaces all of that. It is safe on any database the app has run on:

- a new database gets every table;
- an existing one gets the tables, columns and indexes it is missing (an index is skipped when
  one on the same columns already exists under another name), plus the one-off fixes those
  modules used to apply: dead layouts retired, copied columns and tables dropped, MySQL
  defaults and column types corrected, and auth_tokens.user_id filled in.

The table definitions below are a frozen copy of utils/db_models.py at this revision. Later
schema changes go in new revisions; this file must not change with the models.
"""
import json
import logging

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.baseline")

_md = sa.MetaData()
_TABLES: list[sa.Table] = []


def _table(name, *elements):
    table = sa.Table(name, _md, *elements)
    _TABLES.append(table)
    return table


def _index(name, table, columns, unique=False):
    t = _md.tables[table]
    sa.Index(name, *(t.c[c] for c in columns), unique=unique)


def _define_tables() -> None:
    _md.clear()
    _TABLES.clear()
    _table('account_notes',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('account_id', sa.String(length=128), nullable=False),
        sa.Column('author_id', sa.String(length=64), nullable=False),
        sa.Column('author_name', sa.String(length=255), nullable=True),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('deleted_at', sa.BigInteger(), nullable=True),
        sa.Column('deleted_by', sa.String(length=255), nullable=True),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_account_notes_account', 'account_notes', ['account_id', 'created_at'], unique=False)
    _table('auth_tokens',
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('user_json', sa.Text().with_variant(mysql.LONGTEXT(), 'mariadb').with_variant(mysql.LONGTEXT(), 'mysql'), nullable=False),
        sa.Column('expires_at', sa.BigInteger(), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('user_id', sa.String(length=128), nullable=True),
        sa.PrimaryKeyConstraint('token_hash')
    )
    _index('ix_auth_tokens_expires_at', 'auth_tokens', ['expires_at'], unique=False)
    _index('ix_auth_tokens_user_id', 'auth_tokens', ['user_id'], unique=False)
    _table('code_sharing_alerts',
        sa.Column('revealer_id', sa.String(length=64), nullable=False),
        sa.Column('strangers', sa.Integer(), server_default='0', nullable=False),
        sa.Column('alerted_at', sa.BigInteger(), server_default='0', nullable=False),
        sa.PrimaryKeyConstraint('revealer_id')
    )
    _table('command_claims',
        sa.Column('message_id', sa.BigInteger(), nullable=False),
        sa.Column('claimed_at', sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint('message_id')
    )
    _table('command_search_events',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('command', sa.String(length=64), nullable=False),
        sa.Column('query', sa.String(length=255), nullable=False),
        sa.Column('normalized_query', sa.String(length=255), nullable=False),
        sa.Column('source', sa.String(length=64), nullable=True),
        sa.Column('user_id', sa.String(length=64), nullable=True),
        sa.Column('channel_id', sa.String(length=64), nullable=True),
        sa.Column('found', sa.Integer(), server_default='0', nullable=False),
        sa.Column('result_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_command_search_command_ts', 'command_search_events', ['command', 'created_at'], unique=False)
    _index('ix_command_search_events_channel_id', 'command_search_events', ['channel_id'], unique=False)
    _index('ix_command_search_events_command', 'command_search_events', ['command'], unique=False)
    _index('ix_command_search_events_created_at', 'command_search_events', ['created_at'], unique=False)
    _index('ix_command_search_events_found', 'command_search_events', ['found'], unique=False)
    _index('ix_command_search_events_normalized_query', 'command_search_events', ['normalized_query'], unique=False)
    _index('ix_command_search_events_query', 'command_search_events', ['query'], unique=False)
    _index('ix_command_search_events_user_id', 'command_search_events', ['user_id'], unique=False)
    _table('community_event_daily',
        sa.Column('day', sa.String(length=10), nullable=False),
        sa.Column('kind', sa.String(length=32), nullable=False),
        sa.Column('events', sa.Integer(), server_default='0', nullable=False),
        sa.PrimaryKeyConstraint('day', 'kind')
    )
    _table('community_loadout_upvotes',
        sa.Column('loadout_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint('loadout_id', 'user_id')
    )
    _index('ix_loadout_upvotes_user', 'community_loadout_upvotes', ['user_id'], unique=False)
    _table('community_loadout_views',
        sa.Column('loadout_id', sa.String(length=64), nullable=False),
        sa.Column('viewer', sa.String(length=64), nullable=False),
        sa.Column('day', sa.String(length=10), nullable=False),
        sa.PrimaryKeyConstraint('loadout_id', 'viewer', 'day')
    )
    _index('ix_loadout_views_day', 'community_loadout_views', ['day'], unique=False)
    _table('community_loadouts',
        sa.Column('id', sa.String(length=255), nullable=False),
        sa.Column('short_code', sa.String(length=16), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('description', sa.Text(), server_default='', nullable=False),
        sa.Column('tags', sa.String(length=255), server_default='[]', nullable=False),
        sa.Column('category', sa.String(length=64), server_default='General', nullable=False),
        sa.Column('order_items', sa.Text().with_variant(mysql.LONGTEXT(), 'mariadb').with_variant(mysql.LONGTEXT(), 'mysql'), server_default='[]', nullable=False),
        sa.Column('drop_items', sa.Text().with_variant(mysql.LONGTEXT(), 'mariadb').with_variant(mysql.LONGTEXT(), 'mysql'), server_default='[]', nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=True),
        sa.Column('created_by', sa.String(length=255), server_default='Community', nullable=False),
        sa.Column('upvotes', sa.Integer(), server_default='0', nullable=False),
        sa.Column('views', sa.Integer(), server_default='0', nullable=False),
        sa.Column('is_official', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_at', sa.String(length=64), nullable=False),
        sa.Column('updated_at', sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_community_loadouts_category', 'community_loadouts', ['category'], unique=False)
    _index('ix_community_loadouts_short_code', 'community_loadouts', ['short_code'], unique=True)
    _index('ix_community_loadouts_upvotes', 'community_loadouts', ['upvotes', 'created_at'], unique=False)
    _index('ix_community_loadouts_user_id', 'community_loadouts', ['user_id'], unique=False)
    _table('control_panel_audit',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('island_name', sa.String(length=128), nullable=True),
        sa.Column('action', sa.Text(), nullable=True),
        sa.Column('user_id', sa.String(length=64), nullable=True),
        sa.Column('user_name', sa.Text(), nullable=True),
        sa.Column('ok', sa.Integer(), nullable=True),
        sa.Column('message', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=True),
        sa.PrimaryKeyConstraint('id')
    )
    _table('control_panel_discord_sync',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('visit_id', sa.BigInteger(), nullable=False),
        sa.Column('action', sa.String(length=32), nullable=False),
        sa.Column('case_id', sa.String(length=32), nullable=True),
        sa.Column('dm_status', sa.String(length=16), nullable=True),
        sa.Column('case_log_url', sa.Text(), nullable=True),
        sa.Column('case_log_status', sa.String(length=16), nullable=True),
        sa.Column('alert_status', sa.String(length=16), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_cp_discord_sync_visit', 'control_panel_discord_sync', ['visit_id'], unique=False)
    _table('control_panel_idempotency',
        sa.Column('key', sa.String(length=255), nullable=False),
        sa.Column('response_json', sa.Text(), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('key')
    )
    _table('dashboard_audit_events',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('actor_user_id', sa.String(length=64), nullable=True),
        sa.Column('actor_name', sa.String(length=255), nullable=True),
        sa.Column('action', sa.String(length=128), nullable=False),
        sa.Column('target', sa.String(length=255), nullable=True),
        sa.Column('details', sa.Text(), server_default='{}', nullable=False),
        sa.Column('ip_address', sa.String(length=64), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_dashboard_audit_action_ts', 'dashboard_audit_events', ['action', 'created_at'], unique=False)
    _index('ix_dashboard_audit_events_action', 'dashboard_audit_events', ['action'], unique=False)
    _index('ix_dashboard_audit_events_actor_user_id', 'dashboard_audit_events', ['actor_user_id'], unique=False)
    _index('ix_dashboard_audit_events_created_at', 'dashboard_audit_events', ['created_at'], unique=False)
    _index('ix_dashboard_audit_events_target', 'dashboard_audit_events', ['target'], unique=False)
    _table('dashboard_staff_grants',
        sa.Column('discord_id', sa.String(length=64), nullable=False),
        sa.Column('access', sa.String(length=16), nullable=False),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('granted_by', sa.String(length=64), nullable=True),
        sa.Column('granted_by_name', sa.String(length=255), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('discord_id')
    )
    _table('dodo_queue',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('island_clean', sa.String(length=255), nullable=False),
        sa.Column('island_name', sa.String(length=255), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('username', sa.String(length=255), nullable=True),
        sa.Column('status', sa.String(length=64), server_default='waiting', nullable=False),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_dodo_queue_created_at', 'dodo_queue', ['created_at'], unique=False)
    _index('ix_dodo_queue_island_clean', 'dodo_queue', ['island_clean'], unique=False)
    _index('ix_dodo_queue_island_status_ts', 'dodo_queue', ['island_clean', 'status', 'created_at'], unique=False)
    _index('ix_dodo_queue_status', 'dodo_queue', ['status'], unique=False)
    _index('ix_dodo_queue_updated_at', 'dodo_queue', ['updated_at'], unique=False)
    _index('ix_dodo_queue_user_id', 'dodo_queue', ['user_id'], unique=False)
    _table('dodo_reveal_messages',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('island_clean', sa.String(length=255), nullable=False),
        sa.Column('channel_id', sa.String(length=64), nullable=True),
        sa.Column('message_url', sa.Text(), nullable=False),
        sa.Column('username', sa.String(length=255), nullable=True),
        sa.Column('nickname', sa.String(length=255), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('source', sa.String(length=16), nullable=True),
        sa.PrimaryKeyConstraint('id')
    )
    _index('idx_dodo_reveal_island_id', 'dodo_reveal_messages', ['island_clean', 'id'], unique=False)
    _index('ix_dodo_reveal_messages_created_at', 'dodo_reveal_messages', ['created_at'], unique=False)
    _index('ix_dodo_reveal_messages_island_clean', 'dodo_reveal_messages', ['island_clean'], unique=False)
    _index('ix_dodo_reveal_messages_user_id', 'dodo_reveal_messages', ['user_id'], unique=False)
    _table('dodo_reveal_panels',
        sa.Column('channel_id', sa.String(length=32), nullable=False),
        sa.Column('message_id', sa.String(length=32), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('channel_id')
    )
    _table('dropbot_carts',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('island_name', sa.String(length=128), nullable=False),
        sa.Column('payload', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('user_id', 'island_name')
    )
    _table('feature_announcements',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=16), server_default='draft', nullable=False),
        sa.Column('priority', sa.Integer(), server_default='100', nullable=False),
        sa.Column('added_at', sa.String(length=10), nullable=False),
        sa.Column('content', sa.Text().with_variant(mysql.LONGTEXT(), 'mariadb').with_variant(mysql.LONGTEXT(), 'mysql'), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.Column('updated_by', sa.String(length=64), nullable=True),
        sa.Column('updated_by_name', sa.String(length=255), nullable=True),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_feature_announcements_status', 'feature_announcements', ['status'], unique=False)
    _table('incident_workflow',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('source_kind', sa.String(length=64), nullable=False),
        sa.Column('source_id', sa.String(length=191), nullable=False),
        sa.Column('title', sa.Text(), nullable=False),
        sa.Column('status', sa.String(length=32), server_default='open', nullable=False),
        sa.Column('severity', sa.String(length=32), server_default='attention', nullable=False),
        sa.Column('assigned_to', sa.String(length=80), nullable=True),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('actor_user_id', sa.String(length=64), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('source_kind', 'source_id', name='uq_incident_workflow_source')
    )
    _index('ix_incident_workflow_status', 'incident_workflow', ['status'], unique=False)
    _index('ix_incident_workflow_updated_at', 'incident_workflow', ['updated_at'], unique=False)
    _table('island_control_panels',
        sa.Column('channel_id', sa.String(length=64), nullable=False),
        sa.Column('island_name', sa.String(length=128), nullable=False),
        sa.Column('message_id', sa.String(length=64), nullable=True),
        sa.Column('updated_at', sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint('channel_id')
    )
    _table('island_dropbot_panels',
        sa.Column('channel_id', sa.String(length=64), nullable=False),
        sa.Column('island_name', sa.String(length=128), nullable=False),
        sa.Column('message_id', sa.String(length=64), nullable=True),
        sa.Column('updated_at', sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint('channel_id')
    )
    _table('island_drops_log',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('island_name', sa.String(length=128), nullable=True),
        sa.Column('items', sa.Text(), nullable=True),
        sa.Column('requested_by_user_id', sa.String(length=64), nullable=True),
        sa.Column('status', sa.Text(), nullable=True),
        sa.Column('response_message', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=True),
        sa.PrimaryKeyConstraint('id')
    )
    _index('idx_island_drops_log_island_id', 'island_drops_log', ['island_name', 'id'], unique=False)
    _table('island_echo_settings',
        sa.Column('island_name', sa.String(length=128), nullable=False),
        sa.Column('echo_dodo', sa.Integer(), server_default='1', nullable=False),
        sa.Column('echo_arrivals', sa.Integer(), server_default='1', nullable=False),
        sa.Column('echo_updates', sa.Integer(), server_default='1', nullable=False),
        sa.Column('updated_at', sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint('island_name')
    )
    _table('island_events_log',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('event_id', sa.BigInteger(), nullable=True),
        sa.Column('island_name', sa.String(length=128), nullable=False),
        sa.Column('event_type', sa.String(length=64), nullable=False),
        sa.Column('message', sa.Text(), nullable=False),
        sa.Column('player', sa.String(length=128), nullable=True),
        sa.Column('origin_island', sa.String(length=128), nullable=True),
        sa.Column('dodo_code', sa.String(length=16), nullable=True),
        sa.Column('network_id', sa.String(length=64), nullable=True),
        sa.Column('timestamp', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_island_events_name_ts', 'island_events_log', ['island_name', 'timestamp'], unique=False)
    _index('ix_island_events_type', 'island_events_log', ['event_type'], unique=False)
    _index('uq_island_event_id', 'island_events_log', ['island_name', 'event_id'], unique=True)
    _table('island_status_panels',
        sa.Column('channel_id', sa.String(length=64), nullable=False),
        sa.Column('message_id', sa.String(length=64), nullable=True),
        sa.Column('updated_at', sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint('channel_id')
    )
    _table('island_subscriptions',
        sa.Column('user_id', sa.BigInteger(), nullable=False),
        sa.Column('island_clean', sa.String(length=255), nullable=False),
        sa.Column('kind', sa.String(length=64), server_default='sub', nullable=False),
        sa.Column('has_island_access', sa.Integer(), server_default='0', nullable=False),
        sa.PrimaryKeyConstraint('user_id', 'island_clean', 'kind')
    )
    _table('island_visits',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('ign', sa.String(length=255), nullable=False),
        sa.Column('origin_island', sa.String(length=255), nullable=False),
        sa.Column('destination', sa.String(length=255), nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=True),
        sa.Column('guild_id', sa.BigInteger(), nullable=True),
        sa.Column('authorized', sa.Integer(), server_default='0', nullable=False),
        sa.Column('timestamp', sa.BigInteger(), nullable=False),
        sa.Column('island_type', sa.String(length=64), server_default='sub', nullable=False),
        sa.Column('has_island_access', sa.Integer(), server_default='0', nullable=False),
        sa.Column('review_status', sa.String(length=32), server_default='pending', nullable=False),
        sa.Column('handled_by', sa.String(length=255), nullable=True),
        sa.Column('handled_at', sa.BigInteger(), nullable=True),
        sa.Column('match_score', sa.Integer(), nullable=True),
        sa.Column('correlated_reveal_id', sa.BigInteger(), nullable=True),
        sa.Column('logger_verdict', sa.String(length=48), nullable=True),
        sa.Column('logger_detail', sa.Text(), nullable=True),
        sa.Column('alert_channel_id', sa.String(length=32), nullable=True),
        sa.Column('alert_message_id', sa.String(length=32), nullable=True),
        sa.Column('investigating_by', sa.String(length=64), nullable=True),
        sa.Column('investigating_at', sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_island_visits_dest_ts', 'island_visits', ['destination', 'timestamp'], unique=False)
    _index('ix_island_visits_ign_ts', 'island_visits', ['ign', 'timestamp'], unique=False)
    _index('ix_island_visits_island_type', 'island_visits', ['island_type'], unique=False)
    _index('ix_island_visits_review_status', 'island_visits', ['review_status'], unique=False)
    _index('ix_island_visits_timestamp', 'island_visits', ['timestamp'], unique=False)
    _index('ix_island_visits_user_guild_ts', 'island_visits', ['user_id', 'guild_id', 'timestamp'], unique=False)
    _table('islands',
        sa.Column('id', sa.String(length=255), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('type', sa.String(length=255), server_default='', nullable=False),
        sa.Column('items', sa.Text(), server_default='[]', nullable=False),
        sa.Column('theme', sa.String(length=64), server_default='teal', nullable=False),
        sa.Column('cat', sa.String(length=64), server_default='public', nullable=False),
        sa.Column('description', sa.Text(), server_default='', nullable=False),
        sa.Column('seasonal', sa.Text(), server_default='', nullable=False),
        sa.Column('map_url', sa.Text(), nullable=True),
        sa.Column('updated_at', sa.String(length=64), nullable=True),
        sa.Column('required_roles', sa.Text(), server_default='[]', nullable=False),
        sa.Column('channel_id', sa.String(length=64), nullable=True),
        sa.Column('display_name', sa.String(length=255), nullable=True),
        sa.Column('is_visible', sa.Integer(), server_default='1', nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_islands_name', 'islands', ['name'], unique=False)
    _table('member_identity_events',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=False),
        sa.Column('guild_id', sa.BigInteger(), nullable=True),
        sa.Column('event_type', sa.String(length=64), nullable=False),
        sa.Column('old_display_name', sa.String(length=255), nullable=True),
        sa.Column('new_display_name', sa.String(length=255), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_member_identity_events_created_at', 'member_identity_events', ['created_at'], unique=False)
    _index('ix_member_identity_events_event_type', 'member_identity_events', ['event_type'], unique=False)
    _index('ix_member_identity_events_guild_id', 'member_identity_events', ['guild_id'], unique=False)
    _index('ix_member_identity_events_user_guild_ts', 'member_identity_events', ['user_id', 'guild_id', 'created_at'], unique=False)
    _index('ix_member_identity_events_user_id', 'member_identity_events', ['user_id'], unique=False)
    _table('moderation_ban_identifiers',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('status_id', sa.BigInteger(), nullable=False),
        sa.Column('account_id', sa.String(length=128), server_default='', nullable=False),
        sa.Column('kind', sa.String(length=16), nullable=False),
        sa.Column('value', sa.String(length=255), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_ban_ident_kind_value', 'moderation_ban_identifiers', ['kind', 'value'], unique=False)
    _index('ix_ban_ident_status', 'moderation_ban_identifiers', ['status_id'], unique=False)
    _table('order_bot_carts',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('payload', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('user_id')
    )
    _table('order_bot_discord_orders',
        sa.Column('order_id', sa.String(length=255), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('summary', sa.Text(), nullable=True),
        sa.Column('dm_sent', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('cart', sa.Text(), nullable=True),
        sa.Column('next_sent', sa.Integer(), server_default='0', nullable=False),
        sa.PrimaryKeyConstraint('order_id')
    )
    _table('order_bot_loadouts',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('name', sa.String(length=64), nullable=False),
        sa.Column('payload', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('user_id', 'name')
    )
    _table('order_bot_notify',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('user_id')
    )
    _table('order_bot_panels',
        sa.Column('channel_id', sa.String(length=64), nullable=False),
        sa.Column('message_id', sa.String(length=64), nullable=True),
        sa.Column('updated_at', sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint('channel_id')
    )
    _table('order_bot_queue',
        sa.Column('id', sa.String(length=255), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('username', sa.String(length=255), nullable=True),
        sa.Column('command', sa.Text(), nullable=False),
        sa.Column('order_type', sa.String(length=64), server_default='order', nullable=False),
        sa.Column('status', sa.String(length=64), server_default='queued', nullable=False),
        sa.Column('queue_position', sa.Integer(), server_default='1', nullable=False),
        sa.Column('estimated_minutes', sa.Integer(), server_default='2', nullable=False),
        sa.Column('dodo_code', sa.String(length=32), nullable=True),
        sa.Column('island_name', sa.String(length=255), server_default='Sinta', nullable=True),
        sa.Column('message', sa.Text(), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.Column('guest_token_hash', sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_order_bot_queue_created_at', 'order_bot_queue', ['created_at'], unique=False)
    _index('ix_order_bot_queue_status', 'order_bot_queue', ['status'], unique=False)
    _index('ix_order_bot_queue_updated_at', 'order_bot_queue', ['updated_at'], unique=False)
    _index('ix_order_bot_queue_user_id', 'order_bot_queue', ['user_id'], unique=False)
    _index('ix_order_bot_queue_user_status', 'order_bot_queue', ['user_id', 'status', 'created_at'], unique=False)
    _table('order_notifications',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('order_id', sa.String(length=255), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('notification_type', sa.String(length=64), server_default='ready', nullable=False),
        sa.Column('dodo_code', sa.String(length=32), nullable=True),
        sa.Column('sent_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_order_notifications_order_id', 'order_notifications', ['order_id'], unique=False)
    _index('ix_order_notifications_order_type', 'order_notifications', ['order_id', 'notification_type'], unique=True)
    _index('ix_order_notifications_user_id', 'order_notifications', ['user_id'], unique=False)
    _table('pocket_bundle_orders',
        sa.Column('bundle_id', sa.String(length=64), nullable=False),
        sa.Column('orderer', sa.String(length=64), nullable=False),
        sa.Column('day', sa.String(length=10), nullable=False),
        sa.PrimaryKeyConstraint('bundle_id', 'orderer', 'day')
    )
    _index('ix_bundle_orders_day', 'pocket_bundle_orders', ['day'], unique=False)
    _table('pocket_bundle_views',
        sa.Column('bundle_id', sa.String(length=64), nullable=False),
        sa.Column('viewer', sa.String(length=64), nullable=False),
        sa.Column('day', sa.String(length=10), nullable=False),
        sa.PrimaryKeyConstraint('bundle_id', 'viewer', 'day')
    )
    _index('ix_bundle_views_day', 'pocket_bundle_views', ['day'], unique=False)
    _table('pocket_bundles',
        sa.Column('id', sa.String(length=255), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('category', sa.String(length=64), server_default='Popular', nullable=False),
        sa.Column('icon', sa.String(length=64), server_default='fa-box-open', nullable=False),
        sa.Column('is_official', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_by', sa.String(length=255), nullable=True),
        sa.Column('order_items', sa.Text().with_variant(mysql.LONGTEXT(), 'mariadb').with_variant(mysql.LONGTEXT(), 'mysql'), server_default='[]', nullable=False),
        sa.Column('drop_items', sa.Text().with_variant(mysql.LONGTEXT(), 'mariadb').with_variant(mysql.LONGTEXT(), 'mysql'), server_default='[]', nullable=False),
        sa.Column('starts_at', sa.BigInteger(), nullable=True),
        sa.Column('ends_at', sa.BigInteger(), nullable=True),
        sa.Column('repeat_yearly', sa.Integer(), server_default='0', nullable=False),
        sa.Column('views', sa.Integer(), server_default='0', nullable=False),
        sa.Column('orders', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_at', sa.String(length=64), nullable=False),
        sa.Column('updated_at', sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_pocket_bundles_cat', 'pocket_bundles', ['category', 'is_official'], unique=False)
    _table('provider_tokens',
        sa.Column('provider', sa.String(length=32), nullable=False),
        sa.Column('provider_user_id', sa.String(length=128), nullable=False),
        sa.Column('token_enc', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('provider', 'provider_user_id')
    )
    _table('sanrio_wizard_state',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('island_name', sa.String(length=128), nullable=False),
        sa.Column('target_villager', sa.Text(), nullable=False),
        sa.Column('placeholder_villager', sa.Text(), nullable=False),
        sa.Column('step1_done', sa.Integer(), server_default='0', nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=True),
        sa.Column('plot', sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint('user_id', 'island_name')
    )
    _table('search_aliases',
        sa.Column('alias', sa.String(length=255), nullable=False),
        sa.Column('target', sa.String(length=255), nullable=False),
        sa.Column('kind', sa.String(length=64), server_default='item', nullable=False),
        sa.Column('created_by', sa.String(length=64), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('alias', 'kind')
    )
    _index('ix_search_aliases_created_at', 'search_aliases', ['created_at'], unique=False)
    _index('ix_search_aliases_target', 'search_aliases', ['target'], unique=False)
    _table('settings',
        sa.Column('key', sa.String(length=255), nullable=False),
        sa.Column('value', sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint('key')
    )
    _table('shared_pockets',
        sa.Column('id', sa.String(length=255), nullable=False),
        sa.Column('name', sa.String(length=255), server_default='ACNH Pocket', nullable=False),
        sa.Column('order_items', sa.Text().with_variant(mysql.LONGTEXT(), 'mariadb').with_variant(mysql.LONGTEXT(), 'mysql'), server_default='[]', nullable=False),
        sa.Column('drop_items', sa.Text().with_variant(mysql.LONGTEXT(), 'mariadb').with_variant(mysql.LONGTEXT(), 'mysql'), server_default='[]', nullable=False),
        sa.Column('created_by', sa.String(length=255), nullable=True),
        sa.Column('views', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_at', sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _table('site_visit_daily',
        sa.Column('day', sa.String(length=10), nullable=False),
        sa.Column('visits', sa.Integer(), server_default='0', nullable=False),
        sa.PrimaryKeyConstraint('day')
    )
    _table('unified_accounts',
        sa.Column('unified_user_id', sa.String(length=128), nullable=False),
        sa.Column('primary_username', sa.String(length=255), nullable=False),
        sa.Column('primary_avatar', sa.String(length=512), nullable=True),
        sa.Column('primary_email', sa.String(length=255), nullable=True),
        sa.Column('primary_provider', sa.String(length=32), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('unified_user_id')
    )
    _table('user_achievements',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('achievement_id', sa.String(length=64), nullable=False),
        sa.Column('earned_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_user_achievements_uid_aid', 'user_achievements', ['user_id', 'achievement_id'], unique=True)
    _table('user_caught_critters',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('critter_name', sa.String(length=128), nullable=False),
        sa.Column('hemisphere', sa.String(length=16), server_default='north', nullable=False),
        sa.Column('caught_at', sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_user_caught_critters_critter_name', 'user_caught_critters', ['critter_name'], unique=False)
    _index('ix_user_caught_critters_user_id', 'user_caught_critters', ['user_id'], unique=False)
    _index('ix_user_critters_uid_name_hemi', 'user_caught_critters', ['user_id', 'critter_name', 'hemisphere'], unique=True)
    _table('user_checkins',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('day', sa.String(length=10), nullable=False),
        sa.Column('is_grace', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_user_checkins_uid_day', 'user_checkins', ['user_id', 'day'], unique=True)
    _table('user_custom_presets',
        sa.Column('id', sa.String(length=255), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('title', sa.String(length=255), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('category', sa.String(length=64), nullable=True),
        sa.Column('tags', sa.Text(), nullable=True),
        sa.Column('order_items', sa.Text().with_variant(mysql.LONGTEXT(), 'mariadb').with_variant(mysql.LONGTEXT(), 'mysql'), nullable=True),
        sa.Column('drop_items', sa.Text().with_variant(mysql.LONGTEXT(), 'mariadb').with_variant(mysql.LONGTEXT(), 'mysql'), nullable=True),
        sa.Column('created_at', sa.String(length=64), nullable=False),
        sa.Column('updated_at', sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_user_custom_presets_user', 'user_custom_presets', ['user_id', 'updated_at'], unique=False)
    _index('ix_user_custom_presets_user_id', 'user_custom_presets', ['user_id'], unique=False)
    _table('user_favorite_islands',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('island_id', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint('user_id', 'island_id')
    )
    _index('ix_user_fav_islands_user_id', 'user_favorite_islands', ['user_id'], unique=False)
    _table('user_features_seen',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('feature_id', sa.String(length=128), nullable=False),
        sa.Column('seen_at', sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint('user_id', 'feature_id')
    )
    _table('user_friends',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('friend_user_id', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('user_id', 'friend_user_id')
    )
    _table('user_in_app_notifications',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('title', sa.String(length=255), nullable=False),
        sa.Column('body', sa.Text(), server_default='', nullable=False),
        sa.Column('type', sa.String(length=32), server_default='info', nullable=False),
        sa.Column('is_read', sa.Integer(), server_default='0', nullable=False),
        sa.Column('timestamp', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_user_in_app_notifications_timestamp', 'user_in_app_notifications', ['timestamp'], unique=False)
    _index('ix_user_in_app_notifications_user_id', 'user_in_app_notifications', ['user_id'], unique=False)
    _index('ix_user_notifications_uid_ts', 'user_in_app_notifications', ['user_id', 'timestamp'], unique=False)
    _table('user_items',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('list_name', sa.String(length=16), nullable=False),
        sa.Column('item_id', sa.String(length=128), nullable=False),
        sa.Column('created_at', sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_user_items_uid_list_item', 'user_items', ['user_id', 'list_name', 'item_id'], unique=True)
    _table('user_moderation_status',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('discord_id', sa.String(length=64), nullable=True),
        sa.Column('action_type', sa.String(length=64), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('mod_id', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('expires_at', sa.BigInteger(), nullable=True),
        sa.Column('is_active', sa.Integer(), server_default='1', nullable=False),
        sa.Column('reverted_at', sa.BigInteger(), nullable=True),
        sa.Column('reverted_by', sa.String(length=255), nullable=True),
        sa.Column('mod_name', sa.String(length=255), nullable=True),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_mod_status_discord', 'user_moderation_status', ['discord_id', 'is_active'], unique=False)
    _index('ix_mod_status_user', 'user_moderation_status', ['user_id', 'is_active'], unique=False)
    _index('ix_user_moderation_status_discord_id', 'user_moderation_status', ['discord_id'], unique=False)
    _index('ix_user_moderation_status_user_id', 'user_moderation_status', ['user_id'], unique=False)
    _table('user_online_presence',
        sa.Column('session_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=True),
        sa.Column('username', sa.String(length=255), nullable=False),
        sa.Column('display_name', sa.String(length=255), nullable=True),
        sa.Column('avatar_url', sa.Text(), nullable=True),
        sa.Column('role', sa.String(length=32), server_default='resident', nullable=True),
        sa.Column('status', sa.String(length=32), server_default='online', nullable=True),
        sa.Column('current_activity', sa.String(length=255), nullable=True),
        sa.Column('current_path', sa.String(length=255), nullable=True, quote=True),  # reserved in MariaDB 12
        sa.Column('current_island', sa.String(length=64), nullable=True),
        sa.Column('ign', sa.String(length=64), nullable=True),
        sa.Column('island_name', sa.String(length=64), nullable=True),
        sa.Column('native_fruit', sa.String(length=32), nullable=True),
        sa.Column('is_guest', sa.Integer(), server_default='0', nullable=True),
        sa.Column('viewing_item', sa.String(length=160), nullable=True),
        sa.Column('ordering_items', sa.Text(), nullable=True),
        sa.Column('sub_tier', sa.Integer(), server_default='0', nullable=True),
        sa.Column('is_booster', sa.Integer(), server_default='0', nullable=True),
        sa.Column('tier_role_id', sa.String(length=32), nullable=True),
        sa.Column('staff_role_id', sa.String(length=32), nullable=True),
        sa.Column('last_heartbeat', sa.BigInteger(), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('session_id')
    )
    _index('ix_presence_last_heartbeat', 'user_online_presence', ['last_heartbeat'], unique=False)
    _index('ix_presence_user_id', 'user_online_presence', ['user_id'], unique=False)
    _table('user_pocket_states',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('order_items', sa.Text().with_variant(mysql.LONGTEXT(), 'mariadb').with_variant(mysql.LONGTEXT(), 'mysql'), server_default='[]', nullable=False),
        sa.Column('drop_items', sa.Text().with_variant(mysql.LONGTEXT(), 'mariadb').with_variant(mysql.LONGTEXT(), 'mysql'), server_default='[]', nullable=False),
        sa.Column('villager', sa.String(length=255), nullable=True),
        sa.Column('updated_at', sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint('user_id')
    )
    _table('user_provider_links',
        sa.Column('provider', sa.String(length=32), nullable=False),
        sa.Column('provider_user_id', sa.String(length=128), nullable=False),
        sa.Column('unified_user_id', sa.String(length=128), nullable=False),
        sa.Column('email', sa.String(length=255), nullable=True),
        sa.Column('username', sa.String(length=255), nullable=True),
        sa.Column('avatar', sa.String(length=512), nullable=True),
        sa.Column('roles_json', sa.Text(), nullable=True),
        sa.Column('raw_profile_json', sa.Text(), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.Column('tier_checked_at', sa.BigInteger(), nullable=True),
        sa.Column('external_ref', sa.String(length=128), nullable=True),
        sa.Column('linked_discord_id', sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint('provider', 'provider_user_id')
    )
    _index('ix_upl_email', 'user_provider_links', ['email'], unique=False)
    _index('ix_upl_linked_discord', 'user_provider_links', ['linked_discord_id'], unique=False)
    _index('ix_upl_unified_uid', 'user_provider_links', ['unified_user_id'], unique=False)
    _table('user_public_passports',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('username', sa.String(length=255), nullable=False),
        sa.Column('is_public', sa.Integer(), server_default='0', nullable=False),
        sa.Column('show_character_and_island', sa.Integer(), server_default='1', nullable=False),
        sa.Column('profile_visibility', sa.Text(), nullable=True),
        sa.Column('featured_islands', sa.Text(), nullable=True),
        sa.Column('pronouns', sa.String(length=64), nullable=True),
        sa.Column('birth_day', sa.String(length=16), nullable=True),
        sa.Column('birth_month', sa.String(length=32), nullable=True),
        sa.Column('native_fruit', sa.String(length=32), nullable=True),
        sa.Column('favourite_colour', sa.String(length=32), nullable=True),
        sa.Column('favourite_song', sa.String(length=128), nullable=True),
        sa.Column('country', sa.String(length=128), nullable=True),
        sa.Column('language', sa.String(length=64), nullable=True),
        sa.Column('personality', sa.String(length=64), nullable=True),
        sa.Column('hobbies', sa.String(length=255), nullable=True),
        sa.Column('favourite_shows_films', sa.String(length=255), nullable=True),
        sa.Column('about_you', sa.Text(), nullable=True),
        sa.Column('favourite_villagers', sa.Text(), nullable=True),
        sa.Column('updated_at', sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint('user_id')
    )
    _index('ix_user_public_passports_username', 'user_public_passports', ['username'], unique=False)
    _table('user_saved_characters',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('ign', sa.String(length=255), nullable=False),
        sa.Column('island_name', sa.String(length=255), nullable=False),
        sa.Column('title', sa.String(length=255), nullable=True),
        sa.Column('icon', sa.String(length=64), nullable=True),
        sa.Column('is_default', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_at', sa.String(length=64), nullable=False),
        sa.Column('updated_at', sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint('user_id', 'id')
    )
    _index('ix_user_saved_characters_user_id', 'user_saved_characters', ['user_id'], unique=False)
    _table('user_settings',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('sub_rules_accepted_at', sa.String(length=64), nullable=True),
        sa.Column('order_rules_accepted_at', sa.String(length=64), nullable=True),
        sa.Column('hide_presence', sa.Integer(), server_default='0', nullable=False),
        sa.Column('catalog_language', sa.String(length=16), nullable=True),
        sa.Column('ui_language', sa.String(length=16), nullable=True),
        sa.Column('passport_frame', sa.String(length=32), nullable=True),
        sa.Column('updated_at', sa.BigInteger(), server_default='0', nullable=False),
        sa.PrimaryKeyConstraint('user_id')
    )
    _table('user_trackers',
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('tracker', sa.String(length=32), nullable=False),
        sa.Column('data', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('user_id', 'tracker')
    )
    _table('user_waves',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('from_user_id', sa.String(length=64), nullable=False),
        sa.Column('from_session_id', sa.String(length=64), nullable=True),
        sa.Column('to_user_id', sa.String(length=64), nullable=True),
        sa.Column('to_session_id', sa.String(length=64), nullable=True),
        sa.Column('status', sa.String(length=32), server_default='pending', nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('expires_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_waves_to_sess', 'user_waves', ['to_session_id', 'status', 'created_at'], unique=False)
    _index('ix_waves_to_uid', 'user_waves', ['to_user_id', 'status', 'created_at'], unique=False)
    _table('villager_injections_log',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('island_name', sa.String(length=128), nullable=False),
        sa.Column('villager_name', sa.String(length=128), nullable=False),
        sa.Column('plot_number', sa.Integer(), nullable=True),
        sa.Column('requested_by_user_id', sa.String(length=64), nullable=True),
        sa.Column('status', sa.String(length=32), server_default='queued', nullable=True),
        sa.Column('response_message', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('idx_villager_inj_island_id', 'villager_injections_log', ['island_name', 'id'], unique=False)
    _index('ix_villager_inj_island_ts', 'villager_injections_log', ['island_name', 'created_at'], unique=False)
    _table('warnings',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=True),
        sa.Column('guild_id', sa.BigInteger(), nullable=True),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('mod_id', sa.BigInteger(), nullable=True),
        sa.Column('timestamp', sa.BigInteger(), nullable=True),
        sa.Column('visit_id', sa.BigInteger(), nullable=True),
        sa.Column('action_type', sa.String(length=64), server_default='WARN', nullable=False),
        sa.Column('web_user_id', sa.String(length=64), nullable=True),
        sa.Column('r1_reminder_sent', sa.Integer(), server_default='0', nullable=False),
        sa.Column('acknowledged_at', sa.BigInteger(), nullable=True),
        sa.Column('mod_name', sa.String(length=255), nullable=True),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_warnings_action_type', 'warnings', ['action_type'], unique=False)
    _index('ix_warnings_guild_id', 'warnings', ['guild_id'], unique=False)
    _index('ix_warnings_timestamp', 'warnings', ['timestamp'], unique=False)
    _index('ix_warnings_user_guild_ts', 'warnings', ['user_id', 'guild_id', 'timestamp'], unique=False)
    _index('ix_warnings_user_id', 'warnings', ['user_id'], unique=False)
    _index('ix_warnings_visit_id', 'warnings', ['visit_id'], unique=False)
    _index('ix_warnings_web_user_id', 'warnings', ['web_user_id'], unique=False)
    _table('website_login_events',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('provider', sa.String(length=16), nullable=True),
        sa.Column('username', sa.String(length=255), nullable=True),
        sa.Column('account_name', sa.String(length=255), nullable=True),
        sa.Column('roles', sa.Text(), server_default='[]', nullable=False),
        sa.Column('is_admin', sa.Integer(), server_default='0', nullable=False),
        sa.Column('is_mod', sa.Integer(), server_default='0', nullable=False),
        sa.Column('ip_address', sa.String(length=64), nullable=True),
        sa.Column('user_agent', sa.Text(), nullable=True),
        sa.Column('return_to', sa.Text(), nullable=True),
        sa.Column('created_at', sa.String(length=40), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    _index('ix_website_login_user_created', 'website_login_events', ['user_id', 'created_at'], unique=False)



# ---------------------------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------------------------

def _inspector():
    return sa.inspect(op.get_bind())


def _columns(table: str) -> set[str]:
    return {c["name"] for c in _inspector().get_columns(table)}


def _has_table(table: str) -> bool:
    return _inspector().has_table(table)


def _try(sql: str, why: str) -> bool:
    """Run one fix-up statement that may legitimately fail (already applied, column gone).

    No savepoint: MySQL commits on every DDL statement, and on MySQL and SQLite a failed
    statement does not abort the surrounding transaction.
    """
    try:
        op.execute(sql)
        return True
    except Exception as exc:
        log.info("Skipped (%s): %s", why, str(exc).splitlines()[0][:200])
        return False


def _set_aside(table: str, why: str) -> None:
    """Drop a table when it is empty, rename it to <table>_legacy when it is not."""
    if not _has_table(table):
        return
    rows = op.get_bind().execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar() or 0
    if rows:
        op.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy")
    else:
        op.execute(f"DROP TABLE {table}")
    log.warning("Set aside %s (%s rows kept): %s", table, rows, why)


def _retire_old_layouts() -> None:
    # Older models created these with columns the code never used, so every write failed
    for table, marker, why in (
        ("incident_workflow", "source_kind", "incident_id/island_name/reason layout"),
        ("website_login_events", "account_name", "logged_in_at/session_id layout"),
    ):
        if _has_table(table) and marker not in _columns(table):
            _set_aside(table, why)
    # A copy of the SysBot telemetry cache's is_online; read from the cache now
    if _has_table("island_bot_status"):
        op.execute("DROP TABLE island_bot_status")
    # category/theme duplicated islands.cat/theme and nothing read it
    _set_aside("island_metadata", "unused copy of islands.cat/theme")
    # Waves were addressed by username; they expire within two minutes, so the rows are not kept
    if _has_table("user_waves") and "from_username" in _columns("user_waves"):
        op.execute("DROP TABLE user_waves")


def _repair_sqlite_rowids() -> None:
    """Early SQLAlchemy builds made these ids BIGINT on SQLite, which does not auto-increment."""
    if op.get_bind().dialect.name != "sqlite":
        return
    for name in ("island_visits", "warnings", "dodo_reveal_messages", "member_identity_events"):
        if not _has_table(name):
            continue
        id_col = next((c for c in _inspector().get_columns(name) if c["name"] == "id"), None)
        if id_col is None or str(id_col["type"]).upper() == "INTEGER":
            continue
        backup = f"{name}__bad_autoinc"
        op.execute(f"DROP TABLE IF EXISTS {backup}")
        op.execute(f"ALTER TABLE {name} RENAME TO {backup}")
        for index in _inspector().get_indexes(backup):
            op.execute(f'DROP INDEX IF EXISTS "{index["name"]}"')
        _md.tables[name].create(op.get_bind())
        shared = [c for c in _md.tables[name].c.keys() if c in _columns(backup)]
        cols = ", ".join(shared)
        op.execute(f"INSERT INTO {name} ({cols}) SELECT {cols} FROM {backup}")
        op.execute(f"DROP TABLE {backup}")
        log.warning("Rebuilt %s with an auto-incrementing id", name)


def _create_or_complete_tables() -> list[str]:
    """Create missing tables; add missing columns to the others. Returns the tables that existed."""
    bind = op.get_bind()
    existed = []
    for table in _TABLES:
        if not _has_table(table.name):
            table.create(bind)
            continue
        existed.append(table.name)
        have = _columns(table.name)
        for column in table.columns:
            if column.name in have:
                continue
            new = column._copy()
            if not new.nullable and new.server_default is None:
                new.nullable = True  # can't add NOT NULL without a default to a table with rows
            op.add_column(table.name, new)
            log.warning("Added %s.%s", table.name, column.name)
    return existed


# Indexes the pre-Alembic startup code created on tables that already existed. Only these are
# added to existing tables here; every database that ran that code has them already. The other
# model indexes were only ever built with a new table, so many older tables (production's among
# them) lack them. Building those on a large table can take a while, so each one belongs in a
# revision of its own, written after checking the live database.
_STARTUP_INDEXES = {
    "ix_auth_tokens_expires_at", "ix_auth_tokens_user_id", "ix_ban_ident_kind_value", "ix_ban_ident_status",
    "ix_bundle_orders_day", "ix_bundle_views_day", "ix_community_loadouts_upvotes", "ix_cp_discord_sync_visit",
    "idx_dodo_reveal_island_id", "idx_island_drops_log_island_id", "ix_island_events_name_ts",
    "ix_island_events_type", "ix_island_visits_dest_ts", "ix_island_visits_review_status",
    "ix_loadout_upvotes_user", "ix_loadout_views_day", "ix_member_identity_events_user_guild_ts",
    "ix_mod_status_discord", "ix_mod_status_user", "ix_order_bot_queue_user_status", "ix_pocket_bundles_cat",
    "ix_presence_last_heartbeat", "ix_presence_user_id", "ix_upl_email", "ix_upl_linked_discord",
    "ix_upl_unified_uid", "ix_user_custom_presets_user", "ix_user_fav_islands_user_id", "ix_user_items_uid_list_item",
    "ix_user_public_passports_username", "ix_user_saved_characters_user_id", "ix_villager_inj_island_ts",
    "idx_villager_inj_island_id", "ix_warnings_web_user_id", "ix_waves_to_sess", "ix_waves_to_uid",
    "uq_island_event_id",
}


def _add_missing_indexes(tables: list[str]) -> None:
    for name in tables:
        table = _md.tables[name]
        insp = _inspector()
        indexes = insp.get_indexes(name)
        uniques = insp.get_unique_constraints(name)
        names = {i["name"] for i in indexes} | {u["name"] for u in uniques if u.get("name")}
        covered = {tuple(i["column_names"]) for i in indexes} | {tuple(u["column_names"]) for u in uniques}
        covered.add(tuple(insp.get_pk_constraint(name).get("constrained_columns") or ()))
        for index in table.indexes:
            if index.name not in _STARTUP_INDEXES or index.name in names:
                continue
            if tuple(c.name for c in index.columns) in covered:
                continue  # the same index under an older name
            try:
                index.create(op.get_bind())
                log.warning("Created index %s on %s", index.name, name)
            except Exception as exc:
                log.warning("Could not create index %s on %s: %s", index.name, name, str(exc).splitlines()[0][:200])


def _drop_copied_columns() -> None:
    # Saved copies of SysBot telemetry; live values are read from the telemetry cache
    for column in ("status", "visitors", "dodo_code"):
        if _has_table("islands") and column in _columns("islands"):
            _try(f"ALTER TABLE islands DROP COLUMN {column}", f"islands.{column}")
    # Derived (len(roles)) and created NOT NULL without a default, so inserts that leave it out failed
    if _has_table("website_login_events") and "role_count" in _columns("website_login_events"):
        if op.get_bind().dialect.name == "sqlite":
            _try("ALTER TABLE website_login_events DROP COLUMN role_count", "role_count")
        else:
            _try("ALTER TABLE website_login_events MODIFY COLUMN role_count INTEGER NULL", "role_count")


def _fix_mysql_columns() -> None:
    if op.get_bind().dialect.name not in ("mysql", "mariadb"):
        return
    for name in ("island_visits", "warnings", "dodo_reveal_messages", "member_identity_events"):
        _try(f"ALTER TABLE {name} MODIFY COLUMN id BIGINT NOT NULL AUTO_INCREMENT", f"{name}.id")
    _try(
        "UPDATE island_visits SET review_status = CASE WHEN authorized = 1 THEN 'authorised' ELSE 'pending' END "
        "WHERE review_status IS NULL OR review_status = ''",
        "review_status backfill",
    )
    _try("ALTER TABLE island_visits MODIFY COLUMN review_status VARCHAR(32) NOT NULL DEFAULT 'pending'",
         "review_status default")
    _try("ALTER TABLE island_visits MODIFY COLUMN has_island_access INTEGER NOT NULL DEFAULT 0",
         "has_island_access default")
    # Large JSON columns: TEXT tops out at 64 KB (error 1406 Data too long)
    for table, column, ddl in (
        ("user_pocket_states", "order_items", "LONGTEXT NOT NULL"),
        ("user_pocket_states", "drop_items", "LONGTEXT NOT NULL"),
        ("pocket_bundles", "order_items", "LONGTEXT NOT NULL"),
        ("pocket_bundles", "drop_items", "LONGTEXT NOT NULL"),
        ("shared_pockets", "order_items", "LONGTEXT NOT NULL"),
        ("shared_pockets", "drop_items", "LONGTEXT NOT NULL"),
        ("user_custom_presets", "order_items", "LONGTEXT NULL"),
        ("user_custom_presets", "drop_items", "LONGTEXT NULL"),
        ("community_loadouts", "order_items", "LONGTEXT NOT NULL"),
        ("community_loadouts", "drop_items", "LONGTEXT NOT NULL"),
        ("auth_tokens", "user_json", "LONGTEXT NOT NULL"),
    ):
        _try(f"ALTER TABLE {table} MODIFY COLUMN {column} {ddl}", f"{table}.{column} LONGTEXT")


def _backfill() -> None:
    # Never touch 'pending': flagged visits keep authorized = 1 for the bot's 24h follow-up
    _try("UPDATE island_visits SET review_status = 'authorised' WHERE authorized = 1 AND review_status IS NULL",
         "review_status")
    _try("UPDATE island_visits SET review_status = 'pending' WHERE review_status IS NULL", "review_status")
    # Sessions saved before auth_tokens.user_id existed
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT token_hash, user_json FROM auth_tokens WHERE user_id IS NULL")).fetchall()
    filled = 0
    for token_hash, user_json in rows:
        try:
            uid = str((json.loads(user_json) or {}).get("user_id") or "").strip()[:128]
        except Exception:
            continue
        if uid:
            bind.execute(sa.text("UPDATE auth_tokens SET user_id = :u WHERE token_hash = :t"), {"u": uid, "t": token_hash})
            filled += 1
    if filled:
        log.warning("Filled auth_tokens.user_id on %d session(s)", filled)


def upgrade() -> None:
    _define_tables()
    _retire_old_layouts()
    _repair_sqlite_rowids()
    existed = _create_or_complete_tables()
    _add_missing_indexes(existed)
    _drop_copied_columns()
    _fix_mysql_columns()
    _backfill()


def downgrade() -> None:
    raise NotImplementedError("The baseline can't be undone: it describes the database the app already had.")
