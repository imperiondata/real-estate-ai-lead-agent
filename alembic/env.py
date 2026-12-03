"""Alembic environment for the V2 agency / tenant schema.

Refuses, before any connection is opened:

- a URL equal to ``LIVE_DATABASE_URL``
- a host containing ``render.com``
- a host starting with ``dpg-``

This tree targets the agency / tenant tables only. It does not autogenerate
against a database that was not created for the run, and it never alters the
V1 ``public`` tables that the existing suite depends on.

The only tenant GUC is ``app.current_tenant_id``. RLS policies are added by the
revisions in this tree; the V1 application ``SessionLocal`` stays as-is.
"""

from __future__ import annotations

import os
from logging.config import fileConfig
from urllib.parse import urlparse

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.tenancy.models import TenantBase

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = TenantBase.metadata


def _refuse_unsafe_url(url: str) -> str:
    """Fail loudly rather than migrate a live or Render database."""
    if not url:
        raise RuntimeError(
            "No database URL. Pass -x db_url=..., set sqlalchemy.url, "
            "or set DATABASE_URL."
        )

    live = os.environ.get("LIVE_DATABASE_URL", "").strip()
    if live and url.strip() == live:
        raise RuntimeError("Refusing to run Alembic against LIVE_DATABASE_URL.")

    host = (urlparse(url).hostname or "").lower()
    if "render.com" in host or host.startswith("dpg-"):
        raise RuntimeError(f"Refusing to run Alembic against Render host {host!r}.")


def _database_url() -> str:
    url = context.get_x_argument(as_dictionary=True).get("db_url")
    if not url:
        url = config.get_main_option("sqlalchemy.url") or ""
    if not url:
        url = os.environ.get("DATABASE_URL", "")
    url = url.strip()
    _refuse_unsafe_url(url)
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg2://", 1)
    return url


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section) or {}
    section["sqlalchemy.url"] = _database_url()

    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
