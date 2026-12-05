# Database migrations

The schema lives in `utils/db_models.py`. Alembic records each change to it as a revision in
`migrations/versions/`, and the app applies pending ones at startup (`utils/database.py`
`ensure_schema()`, called from `main.py` and on the first connection). The database URL comes from
the app's own settings (`DB_BACKEND`, `DATABASE_URL`, `SQLITE_DB_PATH`); `alembic.ini` holds none.

## Changing the schema

1. Edit the model in `utils/db_models.py`.
2. Against a database that is up to date (`alembic upgrade head`), run
   `alembic revision --autogenerate -m "add x to y"`.
3. Read the generated file. Autogenerate misses renames (it writes a drop and an add) and
   server-side defaults it can't compare; fix those by hand. Data backfills go in `upgrade()` too.
4. Run the tests: `tests/test_migrations.py` fails when the models and the migrations disagree.

Production runs MariaDB. MySQL commits after every DDL statement, so a revision that fails
halfway is not rolled back: write each step so it can run again (check before you add or drop).
Building an index on a large table (`island_visits` has about a million rows) takes a while and
runs at startup, so give it a revision of its own.

## Commands

    alembic current            # revision the database is at
    alembic history            # all revisions
    alembic upgrade head       # apply pending revisions (the app does this at startup)

## 0001 baseline

The first revision replaced the `CREATE TABLE` / `ALTER TABLE` statements that modules used to run
at startup. It works on any database the app has run on: it creates missing tables, adds missing
columns, and adds only the indexes that old startup code created (so production's large tables
are not re-indexed on deploy). Its table definitions are a frozen copy of the models at that time.

Indexes the models declare but older tables may lack (they were only built with a new table):
check the live database, then add the ones that matter in their own revision.
