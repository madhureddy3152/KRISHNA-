"""
Compatibility Wrapper for Legacy Manual `init_db()` Entry Point (Phase 4 Refactoring).

Schema DDL was removed in Phase 3 (`alembic upgrade head` is exclusive owner).
In Phase 4, seeding and one-off legacy data repair were cleanly separated into:
- `python -m app.db.seed` (`app.db.seed.seed_all`) — global system defaults + optional `--seed-admin`
- `python -m app.db.repair` (`app.db.repair.audit_and_repair_tenant_data`) — explicit tenant backfills

FastAPI startup (`app/main.py` lifespan) never invokes `init_db()`.
"""
from __future__ import annotations

import os
import warnings

from app.db.seed import seed_all


def init_db():
    """
    Deprecated compatibility wrapper delegating to `app.db.seed.seed_all()`.
    Does not execute schema DDL and does not synthesize implicit MSP/Customer tenants.
    """
    warnings.warn(
        "app.db.init_db.init_db() is deprecated; use `python -m app.db.seed` instead.",
        DeprecationWarning,
        stacklevel=2,
    )
    has_admin_env = bool(os.environ.get("ADMIN_EMAIL", "").strip() and os.environ.get("ADMIN_PASSWORD", ""))
    return seed_all(seed_admin=has_admin_env)


if __name__ == "__main__":
    init_db()
