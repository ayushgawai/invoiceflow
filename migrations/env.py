"""Alembic environment. Uses MIGRATION_DATABASE_URL (schema owner) or DATABASE_URL."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from invoiceflow import models  # noqa: F401  (registers tables on Base.metadata)
from invoiceflow.db import Base, database_url

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

url = os.environ.get("MIGRATION_DATABASE_URL") or database_url()

with create_engine(url, poolclass=pool.NullPool).connect() as connection:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        render_as_batch=connection.dialect.name == "sqlite",
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()
