"""Alembic environment for the harness PostgreSQL authority store.

The URL is resolved in this order: the ``sqlalchemy.url`` main option (set by
``punty.store.postgres.alembic_config``), then ``PUNTY_DB_URL``.
Migrations are hand-written, so no target metadata is registered.
"""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def _resolve_url() -> str:
    configured = config.get_main_option("sqlalchemy.url", None)
    if configured:
        return configured
    env_url = os.getenv("PUNTY_DB_URL")
    if not env_url:
        raise RuntimeError("set sqlalchemy.url or PUNTY_DB_URL before running migrations")
    from punty.store.postgres import sqlalchemy_url

    return sqlalchemy_url(env_url)


def run_migrations_offline() -> None:
    context.configure(
        url=_resolve_url(),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section) or {}
    section["sqlalchemy.url"] = _resolve_url()
    connectable = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, transaction_per_migration=True)
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
