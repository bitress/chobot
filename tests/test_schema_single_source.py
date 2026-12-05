"""utils/db_models.py is the only place tables are defined, and migrations/ the only place they change."""

import pathlib
import re

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateIndex, CreateTable

from utils.db_models import Base

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_DIRS = ("api", "bots", "utils")
# The one-off SQLite -> MySQL copy tool builds tables from whatever the source database holds
ALLOWED = {"utils/db_migration.py"}


def _app_files():
    for d in APP_DIRS:
        for path in (ROOT / d).rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if rel not in ALLOWED:
                yield rel, path.read_text(encoding="utf-8")


def test_no_create_table_outside_the_models():
    offenders = [rel for rel, text in _app_files() if re.search(r"CREATE TABLE IF NOT EXISTS", text, re.I)]
    assert offenders == []


def test_no_schema_changes_outside_the_migrations():
    offenders = [rel for rel, text in _app_files()
                 if re.search(r"(ADD COLUMN|DROP COLUMN|MODIFY COLUMN|CREATE (UNIQUE )?INDEX)", text)]
    assert offenders == []


def test_every_table_the_code_writes_is_declared():
    tables = set(Base.metadata.tables)
    written = set()
    for _rel, text in _app_files():
        # Uppercase SQL followed by a column list, SET or VALUES: not "update the panel" in prose
        written |= set(re.findall(
            r"\b(?:INSERT(?: OR \w+)? INTO|INSERT IGNORE INTO|REPLACE INTO|UPDATE)\s+`?(\w+)`?\s*(?:\(|SET\b|VALUES\b|SELECT\b)",
            text,
        ))
    # Old tables read once to move their rows over, then renamed aside
    legacy = {"user_collection_items", "user_wishlist_items", "user_sub_rules_accepted",
              "user_order_rules_accepted", "user_privacy_settings", "user_catalog_prefs", "user_passport_progress"}
    names = {t for t in written if re.fullmatch(r"[a-z][a-z0-9_]*", t)}  # skips words in prose ("Update Status")
    assert names - tables - legacy == set()


def test_schema_builds_on_sqlite_and_compiles_for_mysql():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    assert set(inspect(engine).get_table_names()) == set(Base.metadata.tables)
    for table in Base.metadata.tables.values():
        str(CreateTable(table).compile(dialect=mysql.dialect()))
        for index in table.indexes:
            str(CreateIndex(index).compile(dialect=mysql.dialect()))


# Upserts written as SQLite SQL only work on MySQL through the regex rewrite in utils/database.py
# (_adapt_sql). New code uses utils/db_core.upsert() / insert_ignore(); this count may only go down.
DIALECT_UPSERTS_LEFT = 44


def test_no_new_hand_written_upserts():
    pattern = re.compile(r"ON CONFLICT|INSERT OR (?:IGNORE|REPLACE)|\bREPLACE INTO")
    found = sum(len(pattern.findall(text)) for rel, text in _app_files()
                if rel not in {"utils/database.py", "utils/db_core.py"})
    assert found <= DIALECT_UPSERTS_LEFT, (
        f"{found} hand-written upserts (limit {DIALECT_UPSERTS_LEFT}): use utils.db_core.upsert / insert_ignore")
    if found < DIALECT_UPSERTS_LEFT:
        pytest.fail(f"Down to {found}: lower DIALECT_UPSERTS_LEFT in this file to {found}")
