"""
Alembic Environment Configuration (Phase 2).

Resolves target database URL dynamically from application settings or explicit
isolated test configuration:
- When running inside test runtime (`ITSM_TESTING=1` / `TESTING=true` or `-x target=test`),
  enforces `settings.assert_safe_test_database()` so migrations can NEVER hit the
  application database during tests.
- Supports explicit `-x db_url=...` / `ALEMBIC_DATABASE_URL` overrides (validated against
  the app DB guard whenever test runtime is active).
- Registers all 59 SQLAlchemy ORM models via `app.db.base`.
- Filters only intentional PostgreSQL partial/functional/helper indexes declared outside
  standard ORM column `index=True` definitions so `alembic check` remains deterministic.
"""
from __future__ import annotations

import os
import sys
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

_ALEMBIC_DIR = os.path.abspath(os.path.dirname(__file__))
_BACKEND_DIR = os.path.abspath(os.path.join(_ALEMBIC_DIR, ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
if _ALEMBIC_DIR not in sys.path:
    sys.path.insert(0, _ALEMBIC_DIR)

import app.db.base  # noqa: E402, F401 - register all ORM models on Base.metadata
from app.db.base_class import Base  # noqa: E402
from preflight import resolve_migration_url as _resolve_shared_migration_url  # noqa: E402

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

# Custom PostgreSQL partial / functional indexes & non-ORM helper indexes managed explicitly in 0001.
_EXPLICIT_CUSTOM_INDEXES = {
    ("categories", "ix_categories_customer_name_unique"),
    ("categories", "ix_categories_msp_name_unique"),
    ("customer", "ix_customer_msp_slug"),
    ("group_managers", "ix_group_managers_unique_active"),
    ("group_members", "ix_group_members_unique_active"),
    ("integration_credentials", "ix_int_cred_integration_id"),
    ("integration_event_logs", "ix_int_log_incident_id"),
    ("integration_event_logs", "ix_integration_event_logs_external_id"),
    ("integration_event_logs", "ix_integration_event_logs_source_system"),
    ("integrations", "ix_integrations_type"),
    ("problem_incidents", "uq_active_incident_problem_link"),
    ("ticket", "ix_ticket_active_escalation"),
    ("ticket", "ix_ticket_msp_ticket_number"),
}


def resolve_migration_url() -> str:
    x_args = context.get_x_argument(as_dictionary=True)
    return _resolve_shared_migration_url(
        explicit_url=x_args.get("db_url"),
        target_mode=x_args.get("target"),
    )


def include_object(obj, name, type_, reflected, compare_to):
    if type_ == "index" and reflected:
        tbl_name = getattr(getattr(obj, "table", None), "name", None)
        if (tbl_name, name) in _EXPLICIT_CUSTOM_INDEXES and compare_to is None:
            return False
    return True


def run_migrations_offline() -> None:
    url = resolve_migration_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        include_object=include_object,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    configuration = config.get_section(config.config_ini_section, {}) or {}
    configuration["sqlalchemy.url"] = resolve_migration_url()

    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            include_object=include_object,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
