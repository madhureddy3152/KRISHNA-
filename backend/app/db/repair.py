"""
Explicit One-Off Legacy Data Repair & Backfill CLI (Phase 4 Refactoring).

Extracts legacy data-repair / backfill operations previously embedded in `init_db()`
and `sync_db.audit_and_repair_tenant_data()` into an explicit, opt-in maintenance tool.

Usage:
    python -m app.db.repair [--dry-run] [--bootstrap-default-msp] [--create-domain-msps]

Safety guarantees:
- Contains ZERO schema DDL (`CREATE TABLE`, `ALTER TABLE`, etc.).
- Never creates implicit/fake MSP records unless `--bootstrap-default-msp` or
  `--create-domain-msps` is explicitly requested by an operator.
- `--dry-run` inspects and reports counts of rows needing repair without mutating data.
- Respects `ITSM_TESTING=1` / `TESTING=true` via `open_seed_session()`.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import logging
import sys
from typing import Any, Dict, Optional

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.seed import open_seed_session
from app.models.msp import MSP
from app.models.user import User

logger = logging.getLogger(__name__)

_LEGACY_UNUSED_FORM_FIELDS = [
    "assignment_group",
    "assigned_to",
    "asset",
    "location",
    "department",
    "business_service",
    "due_date",
    "watch_list",
    "cc_email",
    "tags",
]

_TENANT_MSP_BACKFILL_TABLES = [
    "users",
    "user",
    "assignment_groups",
    "group_members",
    "group_managers",
    "categories",
    "subcategories",
    "support_levels",
    "assignment_routing_rule",
    "sla",
    "contract",
    "sla_contract",
    "escalation_rules",
    "ticket",
    "worknote",
    "customer_comments",
    "ticket_timelines",
    "ticket_attachments",
    "in_app_notifications",
    "knowledge_articles",
    "admin_system_configs",
    "incident_form_field",
    "incident_conditional_rule",
    "incident_priority_matrix",
    "incident_reported_for_option",
]


@dataclass
class RepairReport:
    dry_run: bool = False
    actions: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"dry_run": self.dry_run, "actions": dict(self.actions)}


def _apply_or_count(
    db: Session,
    dry_run: bool,
    count_sql: str,
    update_sql: str,
    params: Optional[Dict[str, Any]] = None,
) -> int:
    bind_params = params or {}
    if dry_run:
        return int(db.execute(text(count_sql), bind_params).scalar() or 0)
    res = db.execute(text(update_sql), bind_params)
    return int(res.rowcount or 0)


def run_legacy_data_repairs(
    db: Session,
    *,
    dry_run: bool = False,
    bootstrap_default_msp: bool = False,
    create_domain_msps: bool = False,
) -> RepairReport:
    """
    Execute idempotent data-only legacy normalization and tenant backfills.
    Never modifies database schema.
    """
    report = RepairReport(dry_run=dry_run)

    # 1. Tenant slugs / subdomains
    report.actions["msp_slug_backfill"] = _apply_or_count(
        db,
        dry_run,
        "SELECT COUNT(*) FROM msp WHERE slug IS NULL AND code IS NOT NULL;",
        "UPDATE msp SET slug = LOWER(code) WHERE slug IS NULL AND code IS NOT NULL;",
    )
    report.actions["msp_subdomain_backfill"] = _apply_or_count(
        db,
        dry_run,
        "SELECT COUNT(*) FROM msp WHERE subdomain IS NULL AND slug IS NOT NULL;",
        "UPDATE msp SET subdomain = slug WHERE subdomain IS NULL AND slug IS NOT NULL;",
    )
    report.actions["customer_slug_backfill"] = _apply_or_count(
        db,
        dry_run,
        "SELECT COUNT(*) FROM customer WHERE slug IS NULL AND code IS NOT NULL;",
        "UPDATE customer SET slug = LOWER(code) WHERE slug IS NULL AND code IS NOT NULL;",
    )

    # 2. User type & admin activation normalization
    report.actions["user_type_customer_backfill"] = _apply_or_count(
        db,
        dry_run,
        "SELECT COUNT(*) FROM \"user\" WHERE (customer_id IS NOT NULL OR role = 'customer_admin') AND user_type != 'customer';",
        "UPDATE \"user\" SET user_type = 'customer' WHERE (customer_id IS NOT NULL OR role = 'customer_admin') AND user_type != 'customer';",
    )
    report.actions["user_type_msp_backfill"] = _apply_or_count(
        db,
        dry_run,
        "SELECT COUNT(*) FROM \"user\" WHERE user_type IS NULL OR user_type = '';",
        "UPDATE \"user\" SET user_type = 'msp' WHERE user_type IS NULL OR user_type = '';",
    )
    report.actions["admin_activation_status_backfill"] = _apply_or_count(
        db,
        dry_run,
        "SELECT COUNT(*) FROM \"user\" WHERE role IN ('admin', 'msp_admin') AND (activation_status IS NULL OR activation_status = 'Pending Activation');",
        "UPDATE \"user\" SET activation_status = 'Active' WHERE role IN ('admin', 'msp_admin') AND (activation_status IS NULL OR activation_status = 'Pending Activation');",
    )

    # 3. Assignment groups & legacy ticket statuses
    report.actions["assignment_group_routing_timestamp_backfill"] = _apply_or_count(
        db,
        dry_run,
        "SELECT COUNT(*) FROM assignment_groups WHERE routing_method_updated_at IS NULL;",
        "UPDATE assignment_groups SET routing_method_updated_at = updated_at WHERE routing_method_updated_at IS NULL;",
    )
    report.actions["assignment_group_owner_customer_backfill"] = _apply_or_count(
        db,
        dry_run,
        "SELECT COUNT(*) FROM assignment_groups WHERE customer_id IS NOT NULL AND (owner_type IS NULL OR owner_type != 'CUSTOMER');",
        "UPDATE assignment_groups SET owner_type = 'CUSTOMER' WHERE customer_id IS NOT NULL AND (owner_type IS NULL OR owner_type != 'CUSTOMER');",
    )
    report.actions["assignment_group_owner_msp_backfill"] = _apply_or_count(
        db,
        dry_run,
        "SELECT COUNT(*) FROM assignment_groups WHERE customer_id IS NULL AND (owner_type IS NULL OR owner_type != 'MSP');",
        "UPDATE assignment_groups SET owner_type = 'MSP' WHERE customer_id IS NULL AND (owner_type IS NULL OR owner_type != 'MSP');",
    )
    report.actions["ticket_pending_msp_backfill"] = _apply_or_count(
        db,
        dry_run,
        "SELECT COUNT(*) FROM ticket WHERE assigned_group = 'Pending MSP' OR status = 'Pending MSP';",
        "UPDATE ticket SET waiting_for_msp = TRUE, assigned_group = 'General', status = 'New' WHERE assigned_group = 'Pending MSP' OR status = 'Pending MSP';",
    )

    # 4. Legacy global incident form field deprecation (mark removed system columns as soft-deleted)
    report.actions["legacy_form_fields_soft_deleted"] = _apply_or_count(
        db,
        dry_run,
        "SELECT COUNT(*) FROM incident_form_field WHERE field_name = ANY(:names) AND is_deleted = FALSE;",
        "UPDATE incident_form_field SET is_deleted = TRUE, is_visible = FALSE WHERE field_name = ANY(:names) AND is_deleted = FALSE;",
        {"names": _LEGACY_UNUSED_FORM_FIELDS},
    )

    # 5. Match unassigned MSP-staff users to existing MSPs (create MSP only when explicitly requested)
    unassigned_msp_users = (
        db.query(User)
        .filter(
            User.msp_id.is_(None),
            User.customer_id.is_(None),
            User.is_deleted == False,
        )
        .all()
    )
    linked_users = 0
    created_domain_msps = 0
    for u in unassigned_msp_users:
        if not u.email or "@" not in u.email:
            continue
        domain_part = u.email.split("@")[1].strip().lower()
        prefix = domain_part.split(".")[0]
        matching_msp = (
            db.query(MSP)
            .filter(
                (MSP.domain.ilike(domain_part))
                | (MSP.slug.ilike(prefix))
                | (MSP.code.ilike(prefix))
                | (MSP.name.ilike(f"%{prefix}%"))
            )
            .first()
        )
        if not matching_msp and create_domain_msps:
            clean_slug = prefix.replace("_", "-")
            clean_code = prefix.replace("-", "_").upper()
            company_name = f"{clean_slug.replace('-', ' ').title()} MSP"
            created_domain_msps += 1
            if not dry_run:
                matching_msp = MSP(
                    name=company_name,
                    code=clean_code,
                    slug=clean_slug,
                    subdomain=clean_slug,
                    domain=domain_part,
                    license_tier="enterprise",
                    status="active",
                )
                db.add(matching_msp)
                db.flush()
        if matching_msp:
            linked_users += 1
            if not dry_run:
                u.msp_id = matching_msp.id
                db.add(u)
    report.actions["unassigned_msp_users_linked"] = linked_users
    report.actions["domain_msps_created"] = created_domain_msps

    if not dry_run:
        db.commit()

    # 6. Orphan tenant msp_id backfill & incident counters
    msp_res = db.execute(text("SELECT id FROM msp LIMIT 1;")).fetchone()
    default_msp_id = msp_res[0] if msp_res else None
    report.actions["default_msp_bootstrapped"] = 0

    if not default_msp_id and bootstrap_default_msp:
        report.actions["default_msp_bootstrapped"] = 1
        if not dry_run:
            slug = (settings.MSP_CODE or "default").strip().lower().replace("_", "-")
            new_msp = MSP(
                name=settings.MSP_NAME,
                code=settings.MSP_CODE,
                slug=slug,
                subdomain=slug,
                domain=settings.MSP_DOMAIN,
                is_active=True,
                status="active",
                license_tier="enterprise",
                is_deleted=False,
            )
            db.add(new_msp)
            db.flush()
            default_msp_id = new_msp.id
            db.commit()

    inspector = inspect(db.get_bind())
    if default_msp_id is not None:
        report.actions["orphan_customers_linked"] = _apply_or_count(
            db,
            dry_run,
            "SELECT COUNT(*) FROM customer WHERE msp_id IS NULL;",
            "UPDATE customer SET msp_id = :mid WHERE msp_id IS NULL;",
            {"mid": str(default_msp_id)},
        )

        tenant_rows_repaired = 0
        for tbl in _TENANT_MSP_BACKFILL_TABLES:
            if not inspector.has_table(tbl):
                continue
            db_cols = {c["name"] for c in inspector.get_columns(tbl)}
            if "msp_id" not in db_cols:
                continue
            if "customer_id" in db_cols:
                tenant_rows_repaired += _apply_or_count(
                    db,
                    dry_run,
                    f'SELECT COUNT(*) FROM "{tbl}" t JOIN customer c ON t.customer_id = c.id WHERE t.msp_id IS NULL AND c.msp_id IS NOT NULL;',
                    f'UPDATE "{tbl}" t SET msp_id = c.msp_id FROM customer c WHERE t.customer_id = c.id AND t.msp_id IS NULL AND c.msp_id IS NOT NULL;',
                )
            tenant_rows_repaired += _apply_or_count(
                db,
                dry_run,
                f'SELECT COUNT(*) FROM "{tbl}" WHERE msp_id IS NULL;',
                f'UPDATE "{tbl}" SET msp_id = :mid WHERE msp_id IS NULL;',
                {"mid": str(default_msp_id)},
            )
        report.actions["tenant_rows_msp_backfilled"] = tenant_rows_repaired
    else:
        report.actions["orphan_customers_linked"] = 0
        report.actions["tenant_rows_msp_backfilled"] = 0

    # 7. Incident counter backfill for existing MSPs
    msp_rows = db.execute(text("SELECT id FROM msp;")).fetchall()
    counters_synced = 0
    for msp_row in msp_rows:
        m_id = str(msp_row[0])
        for t_type, prefix in [("incident", "INC"), ("service_request", "SR")]:
            max_ticket = db.execute(
                text(
                    f"""
                    SELECT MAX(
                        NULLIF(
                            regexp_replace(ticket_number, '^{prefix}0*', ''),
                            ''
                        )::integer
                    )
                    FROM ticket
                    WHERE msp_id = :mid AND ticket_number ~ '^{prefix}[0-9]+$' AND is_deleted = false;
                    """
                ),
                {"mid": m_id},
            ).scalar()
            initial_last_num = max_ticket if max_ticket is not None else 0
            counters_synced += 1
            if not dry_run:
                db.execute(
                    text(
                        """
                        INSERT INTO incident_counters (id, msp_id, ticket_type, last_number, created_at, updated_at)
                        VALUES (gen_random_uuid(), :mid, :ttype, :last_num, NOW(), NOW())
                        ON CONFLICT (msp_id, ticket_type)
                        DO UPDATE SET last_number = EXCLUDED.last_number, updated_at = NOW();
                        """
                    ),
                    {"mid": m_id, "ttype": t_type, "last_num": initial_last_num},
                )
    report.actions["incident_counters_synced"] = counters_synced

    if not dry_run:
        db.commit()

    return report


def audit_and_repair_tenant_data(
    *,
    dry_run: bool = False,
    bootstrap_default_msp: bool = False,
    create_domain_msps: bool = False,
) -> RepairReport:
    """Managed-session wrapper for CLI and backward-compatible `sync_db` delegation."""
    session, dispose_fn = open_seed_session()
    try:
        return run_legacy_data_repairs(
            session,
            dry_run=dry_run,
            bootstrap_default_msp=bootstrap_default_msp,
            create_domain_msps=create_domain_msps,
        )
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
        if dispose_fn is not None:
            dispose_fn()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Explicit one-off ITSM legacy data repair & tenant backfill utility (no DDL)."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report rows needing repair without modifying any records.",
    )
    parser.add_argument(
        "--bootstrap-default-msp",
        action="store_true",
        help="Opt-in: create fallback MSP from MSP_NAME/MSP_CODE/MSP_DOMAIN if no MSP exists.",
    )
    parser.add_argument(
        "--create-domain-msps",
        action="store_true",
        help="Opt-in: synthesize missing MSP records from unassigned MSP users' email domains.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        report = audit_and_repair_tenant_data(
            dry_run=args.dry_run,
            bootstrap_default_msp=args.bootstrap_default_msp,
            create_domain_msps=args.create_domain_msps,
        )
    except Exception as exc:
        logger.error("Repair failed: %s", exc)
        return 1

    print(f"Repair complete (dry_run={args.dry_run}): {report.actions}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
