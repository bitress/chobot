"""utils/db_models.py is the only place tables are defined, and migrations/ the only place they change."""

import pathlib
import re

from sqlalchemy import create_engine, inspect
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateIndex, CreateTable

from utils.db_models import Base

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_DIRS = ("api", "bots", "utils")
ALLOWED: set[str] = set()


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


def test_queries_are_sqlalchemy_core():
    """App code runs SQLAlchemy Core (conn.run), compiled for the configured database. Raw SQL
    (conn.execute) is untranslated, so SQLite SQL there would only break on MariaDB."""
    raw = re.compile(r"\.execute(?:many)?\(")
    # database.py is the connection itself; db_backup.py runs Core on SQLAlchemy's own connection
    engine_level = {"utils/database.py", "utils/db_backup.py"}
    offenders = [rel for rel, text in _app_files() if rel not in engine_level and raw.search(text)]
    assert offenders == []


def test_no_hand_written_upserts():
    """Upsert syntax differs between SQLite and MySQL and the raw-SQL translator no longer rewrites
    it: utils.db_core.upsert() / insert_ignore() build the right one for each database."""
    pattern = re.compile(r"ON CONFLICT|INSERT OR (?:IGNORE|REPLACE)|\bREPLACE INTO|INSERT IGNORE|ON DUPLICATE KEY")
    offenders = [rel for rel, text in _app_files() if rel != "utils/db_core.py" and pattern.search(text)]
    assert offenders == []
