"""
Legacy Schema Sync Module (Retired in Phase 3, Data Repair Extracted in Phase 4).

Schema creation and modification are exclusively owned by Alembic migrations
(`alembic upgrade head`).
Explicit one-off tenant data repair now lives in `app.db.repair` (`python -m app.db.repair`).
"""
from __future__ import annotations

from app.db.repair import audit_and_repair_tenant_data as _repair_tenant_data


def sync_schema():
    """
    Disabled in Phase 3: automatic runtime `Base.metadata.create_all()` and DDL
    have been replaced by Alembic (`cd backend && alembic upgrade head`).
    """
    raise RuntimeError(
        "sync_schema() has been retired. Schema creation and modification are managed exclusively "
        "by Alembic (`alembic upgrade head`)."
    )


def audit_and_repair_tenant_data(
    *,
    dry_run: bool = False,
    bootstrap_default_msp: bool = False,
    create_domain_msps: bool = False,
):
    """Compatibility delegate to `app.db.repair.audit_and_repair_tenant_data()`."""
    return _repair_tenant_data(
        dry_run=dry_run,
        bootstrap_default_msp=bootstrap_default_msp,
        create_domain_msps=create_domain_msps,
    )


if __name__ == "__main__":
    print("sync_schema() is retired. Use `alembic upgrade head` for migrations and `python -m app.db.repair` for repairs.")
