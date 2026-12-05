"""Alembic environment: runs migrations on the app's own database (utils/database.py).

Two ways in:
- the app: utils.database.ensure_schema() passes an open connection in config.attributes["connection"];
- the CLI: `alembic upgrade head`, `alembic revision --autogenerate -m "..."` (connects with the app's settings).
"""

from logging.config import fileConfig

from alembic import context

from utils.database import get_backend, get_engine
from utils.db_models import Base

config = context.config
target_metadata = Base.metadata


def _configure_and_run(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        # SQLite can't ALTER most things in place; batch mode copies the table instead
        render_as_batch=get_backend() == "sqlite",
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        _configure_and_run(connection)
        return
    if config.config_file_name:
        fileConfig(config.config_file_name, disable_existing_loggers=False)
    with get_engine().connect() as connection:
        _configure_and_run(connection)
        connection.commit()


if context.is_offline_mode():
    raise SystemExit("Offline (--sql) mode is not supported: migrations inspect the live database.")
run_migrations_online()
