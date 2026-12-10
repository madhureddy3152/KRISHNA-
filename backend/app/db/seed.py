"""
Explicit Idempotent Database Seed CLI & Library (Phase 4 Refactoring).

Separates application bootstrapping / global system default seeding from:
1. FastAPI runtime startup (`app/main.py` lifespan never runs DDL or seeding).
2. Alembic schema migrations (`alembic upgrade head`).
3. One-off legacy tenant data repairs (`python -m app.db.repair`).

Usage:
    python -m app.db.seed [--dry-run] [--seed-admin]

Safety guarantees:
- Seeds only global system defaults (`msp_id IS NULL, customer_id IS NULL`) plus system
  integration templates (`is_system = True`).
- Checks natural keys without filtering out soft-deleted rows (`is_deleted`), so
  intentionally soft-deleted defaults are never resurrected and tenant-scoped rows
  neither block nor duplicate global defaults.
- Never creates implicit/fake MSP or Customer records.
- Opt-in `--seed-admin` creates an admin user from `ADMIN_EMAIL` / `ADMIN_PASSWORD`
  only when that email does not already exist (never overwrites existing credentials).
- Respects `ITSM_TESTING=1` / `TESTING=true` by routing CLI sessions exclusively to the
  validated isolated test database (`settings.assert_safe_test_database()`).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import logging
import os
import sys
from typing import Any, Callable, Dict, Optional

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.db.base  # noqa: F401 - register all SQLAlchemy models
from app.core.config import settings
from app.core.security import get_password_hash
from app.db.session import SessionLocal
from app.models.admin_config import AdminSystemConfig
from app.models.incident_form_config import (
    IncidentConditionalRule,
    IncidentFormField,
    IncidentPriorityMatrix,
    IncidentReportedForOption,
)
from app.modules.integration.models import IntegrationTemplate
from app.models.notification_matrix import NotificationMatrixConfig
from app.models.user import User
from app.modules.incident_form_config.service import (
    DEFAULT_FIELDS,
    DEFAULT_PRIORITY_MATRIX,
    DEFAULT_REPORTED_FOR,
    DEFAULT_RULES,
)
from app.modules.integration.templates_seed import SEED_TEMPLATES, seed_integration_templates

logger = logging.getLogger(__name__)

# Canonical 43 global Notification Matrix rules: (role, event_type, email_enabled, in_app_enabled, is_mandatory)
DEFAULT_NOTIFICATION_MATRIX: tuple[tuple[str, str, bool, bool, bool], ...] = (
    # Requester
    ("requester", "INCIDENT_CREATED", True, True, True),
    ("requester", "PUBLIC_COMMENT_ADDED", True, True, False),
    ("requester", "PENDING_CUSTOMER", True, True, False),
    ("requester", "WORK_RESUMED", True, True, False),
    ("requester", "INCIDENT_RESOLVED", True, True, False),
    ("requester", "INCIDENT_CLOSED", True, True, False),
    ("requester", "INCIDENT_REOPENED", True, True, False),
    ("requester", "ON_HOLD", True, True, False),
    ("requester", "TEAM_TRANSFER", True, True, False),
    ("requester", "AUTO_CLOSE_REMINDER", True, True, False),
    # Agent
    ("agent", "INCIDENT_CREATED", True, True, False),
    ("agent", "INCIDENT_ASSIGNED", True, True, False),
    ("agent", "FIRST_RESPONSE", True, True, False),
    ("agent", "PUBLIC_COMMENT_ADDED", True, True, False),
    ("agent", "COMMENT_WITH_ATTACHMENTS", True, True, False),
    ("agent", "PENDING_CUSTOMER", True, True, False),
    ("agent", "ON_HOLD", True, True, False),
    ("agent", "INCIDENT_RESOLVED", True, True, False),
    ("agent", "INCIDENT_CLOSED", True, True, False),
    ("agent", "INCIDENT_REOPENED", True, True, False),
    ("agent", "REASSIGNMENT", True, True, False),
    ("agent", "CUSTOMER_REPLIED", True, True, False),
    ("agent", "TEAM_TRANSFER", True, True, False),
    ("agent", "INCIDENT_ESCALATED", True, True, False),
    ("agent", "USER_MENTIONED", True, True, False),
    ("agent", "TICKET_UNASSIGNED", False, True, False),
    # Manager
    ("manager", "INCIDENT_CREATED", True, True, False),
    ("manager", "INCIDENT_ASSIGNED", True, True, False),
    ("manager", "FIRST_RESPONSE", True, True, False),
    ("manager", "PUBLIC_COMMENT_ADDED", True, True, False),
    ("manager", "COMMENT_WITH_ATTACHMENTS", True, True, False),
    ("manager", "PENDING_CUSTOMER", True, True, False),
    ("manager", "ON_HOLD", True, True, False),
    ("manager", "INCIDENT_RESOLVED", True, True, False),
    ("manager", "INCIDENT_CLOSED", True, True, False),
    ("manager", "INCIDENT_REOPENED", True, True, False),
    ("manager", "SLA_BREACHED", True, True, False),
    ("manager", "SLA_WARNING", True, True, False),
    ("manager", "UNASSIGNED_THRESHOLD_EXCEEDED", True, True, False),
    ("manager", "NEGATIVE_CSAT_RECEIVED", True, True, False),
    # Admin
    ("admin", "SYSTEM_HEALTH_ALERT", True, True, False),
    ("admin", "AGENT_ADDED", True, True, False),
    ("admin", "AUTOMATION_FAILURE", True, True, False),
)


@dataclass
class SectionReport:
    inserted: int = 0
    existing: int = 0
    would_insert: int = 0

    def as_dict(self) -> Dict[str, int]:
        return {
            "inserted": self.inserted,
            "existing": self.existing,
            "would_insert": self.would_insert,
        }


@dataclass
class SeedSummary:
    dry_run: bool = False
    sections: Dict[str, SectionReport] = field(default_factory=dict)

    def record(self, section: str, report: SectionReport) -> None:
        self.sections[section] = report

    @property
    def total_inserted(self) -> int:
        return sum(s.inserted for s in self.sections.values())

    @property
    def total_would_insert(self) -> int:
        return sum(s.would_insert for s in self.sections.values())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "total_inserted": self.total_inserted,
            "total_would_insert": self.total_would_insert,
            "sections": {k: v.as_dict() for k, v in self.sections.items()},
        }


def open_seed_session() -> tuple[Session, Optional[Callable[[], None]]]:
    """
    Open a database session aligned with runtime mode.
    When `ITSM_TESTING=1` / `TESTING=true` is active, strictly targets the guarded
    isolated test database URL (`settings.assert_safe_test_database()`).
    """
    if settings.is_test_runtime:
        safe_url = settings.assert_safe_test_database()
        test_engine = create_engine(safe_url, pool_pre_ping=True)
        factory = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)
        return factory(), test_engine.dispose
    return SessionLocal(), None


def _global_scope(model):
    """Filter strictly for global default rows (neither MSP- nor Customer-scoped)."""
    return (model.msp_id.is_(None), model.customer_id.is_(None))


def seed_notification_matrix(db: Session, *, dry_run: bool = False) -> SectionReport:
    """Seed global NotificationMatrixConfig entries keyed by (role, event_type)."""
    existing_keys = set(
        db.query(NotificationMatrixConfig.role, NotificationMatrixConfig.event_type)
        .filter(*_global_scope(NotificationMatrixConfig))
        .all()
    )
    report = SectionReport()
    to_add = []
    for role, event_type, email_enabled, in_app_enabled, is_mandatory in DEFAULT_NOTIFICATION_MATRIX:
        if (role, event_type) in existing_keys:
            report.existing += 1
            continue
        if dry_run:
            report.would_insert += 1
        else:
            to_add.append(
                NotificationMatrixConfig(
                    role=role,
                    event_type=event_type,
                    email_enabled=email_enabled,
                    in_app_enabled=in_app_enabled,
                    is_mandatory=is_mandatory,
                    msp_id=None,
                    customer_id=None,
                )
            )
            report.inserted += 1
    if to_add:
        db.add_all(to_add)
        db.commit()
    return report


def seed_global_admin_config(db: Session, *, dry_run: bool = False) -> SectionReport:
    """Seed the global AdminSystemConfig fallback row (`msp_id IS NULL, customer_id IS NULL`)."""
    existing = (
        db.query(AdminSystemConfig.id)
        .filter(*_global_scope(AdminSystemConfig))
        .first()
    )
    report = SectionReport()
    if existing:
        report.existing = 1
        return report
    if dry_run:
        report.would_insert = 1
        return report
    db.add(
        AdminSystemConfig(
            msp_id=None,
            customer_id=None,
            reopen_sla_policy="continue",
            reopen_assignment_policy="previous_engineer",
            auto_close_enabled=True,
            auto_close_days=5,
            acknowledgement_sla_enabled=True,
            acknowledgement_target_minutes=15,
            default_business_hours_mode="24x7",
        )
    )
    db.commit()
    report.inserted = 1
    return report


def seed_global_incident_form_fields(db: Session, *, dry_run: bool = False) -> SectionReport:
    """Seed global IncidentFormField defaults keyed by `field_name` (ignoring `is_deleted`)."""
    existing_names = {
        row[0]
        for row in db.query(IncidentFormField.field_name)
        .filter(*_global_scope(IncidentFormField))
        .all()
    }
    report = SectionReport()
    to_add = []
    for fn, fl, ft, sec, order, vis, req, width, ph in DEFAULT_FIELDS:
        if fn in existing_names:
            report.existing += 1
            continue
        if dry_run:
            report.would_insert += 1
        else:
            to_add.append(
                IncidentFormField(
                    msp_id=None,
                    customer_id=None,
                    field_name=fn,
                    field_label=fl,
                    field_type=ft,
                    section=sec,
                    display_order=order,
                    is_visible=vis,
                    is_required=req,
                    width=width,
                    placeholder=ph,
                )
            )
            report.inserted += 1
    if to_add:
        db.add_all(to_add)
        db.commit()
    return report


def seed_global_incident_conditional_rules(db: Session, *, dry_run: bool = False) -> SectionReport:
    """Seed global IncidentConditionalRule defaults keyed by `rule_name`."""
    existing_names = {
        row[0]
        for row in db.query(IncidentConditionalRule.rule_name)
        .filter(*_global_scope(IncidentConditionalRule))
        .all()
    }
    report = SectionReport()
    to_add = []
    for idx, (name, tf, tv, tgt, act) in enumerate(DEFAULT_RULES):
        if name in existing_names:
            report.existing += 1
            continue
        if dry_run:
            report.would_insert += 1
        else:
            to_add.append(
                IncidentConditionalRule(
                    msp_id=None,
                    customer_id=None,
                    rule_name=name,
                    trigger_field=tf,
                    trigger_value=tv,
                    target_field=tgt,
                    action=act,
                    priority_order=idx + 1,
                    is_active=True,
                )
            )
            report.inserted += 1
    if to_add:
        db.add_all(to_add)
        db.commit()
    return report


def seed_global_priority_matrix(db: Session, *, dry_run: bool = False) -> SectionReport:
    """Seed global IncidentPriorityMatrix defaults keyed by `(impact, urgency)`."""
    existing_pairs = set(
        db.query(IncidentPriorityMatrix.impact, IncidentPriorityMatrix.urgency)
        .filter(*_global_scope(IncidentPriorityMatrix))
        .all()
    )
    report = SectionReport()
    to_add = []
    for imp, urg, pri, code, color in DEFAULT_PRIORITY_MATRIX:
        if (imp, urg) in existing_pairs:
            report.existing += 1
            continue
        if dry_run:
            report.would_insert += 1
        else:
            to_add.append(
                IncidentPriorityMatrix(
                    msp_id=None,
                    customer_id=None,
                    impact=imp,
                    urgency=urg,
                    priority=pri,
                    priority_code=code,
                    color=color,
                )
            )
            report.inserted += 1
    if to_add:
        db.add_all(to_add)
        db.commit()
    return report


def seed_global_reported_for_options(db: Session, *, dry_run: bool = False) -> SectionReport:
    """Seed global IncidentReportedForOption defaults keyed by `option_key`."""
    existing_keys = {
        row[0]
        for row in db.query(IncidentReportedForOption.option_key)
        .filter(*_global_scope(IncidentReportedForOption))
        .all()
    }
    report = SectionReport()
    to_add = []
    for key, label, icon, order, active in DEFAULT_REPORTED_FOR:
        if key in existing_keys:
            report.existing += 1
            continue
        if dry_run:
            report.would_insert += 1
        else:
            to_add.append(
                IncidentReportedForOption(
                    msp_id=None,
                    customer_id=None,
                    option_key=key,
                    option_label=label,
                    option_icon=icon,
                    display_order=order,
                    is_active=active,
                )
            )
            report.inserted += 1
    if to_add:
        db.add_all(to_add)
        db.commit()
    return report


def seed_system_integration_templates(db: Session, *, dry_run: bool = False) -> SectionReport:
    """Seed system IntegrationTemplate catalog records idempotently by `name`."""
    expected_names = [t["name"] for t in SEED_TEMPLATES]
    existing_names = {
        row[0]
        for row in db.query(IntegrationTemplate.name)
        .filter(IntegrationTemplate.name.in_(expected_names))
        .all()
    }
    report = SectionReport(existing=len(existing_names))
    missing_count = len(expected_names) - len(existing_names)
    if dry_run:
        report.would_insert = missing_count
        return report
    if missing_count > 0:
        seed_integration_templates(db)
        report.inserted = missing_count
    return report


def seed_bootstrap_admin(
    db: Session,
    *,
    admin_email: Optional[str] = None,
    admin_password: Optional[str] = None,
    admin_name: Optional[str] = None,
    dry_run: bool = False,
) -> SectionReport:
    """
    Opt-in initial administrator user bootstrap.
    Creates the user ONLY if `email` does not already exist; never overwrites an existing user.
    """
    resolved_email = (admin_email if admin_email is not None else os.environ.get("ADMIN_EMAIL", "")).strip()
    resolved_password = admin_password if admin_password is not None else os.environ.get("ADMIN_PASSWORD", "")
    resolved_name = (admin_name if admin_name is not None else os.environ.get("ADMIN_NAME", "MSP Administrator")).strip() or "MSP Administrator"

    if not resolved_email or not resolved_password:
        raise ValueError(
            "ADMIN_EMAIL and ADMIN_PASSWORD must be provided (via arguments or environment) when --seed-admin is enabled."
        )

    existing = db.query(User.id).filter(User.email == resolved_email).first()
    report = SectionReport()
    if existing:
        report.existing = 1
        return report
    if dry_run:
        report.would_insert = 1
        return report

    db.add(
        User(
            email=resolved_email,
            full_name=resolved_name,
            hashed_password=get_password_hash(resolved_password),
            role="admin",
            user_type="msp",
            is_active=True,
            is_superuser=False,
            activation_status="Active",
            assignment_group_id=None,
            must_change_password=False,
        )
    )
    db.commit()
    report.inserted = 1
    return report


def seed_all(
    db: Optional[Session] = None,
    *,
    dry_run: bool = False,
    seed_admin: bool = False,
    admin_email: Optional[str] = None,
    admin_password: Optional[str] = None,
    admin_name: Optional[str] = None,
) -> SeedSummary:
    """
    Execute all global database seeders idempotently.
    Does not create implicit tenants (`MSP`, `Customer`) or execute schema DDL.
    """
    owns_session = db is None
    dispose_fn = None
    session = db
    if owns_session:
        session, dispose_fn = open_seed_session()

    assert session is not None
    summary = SeedSummary(dry_run=dry_run)
    try:
        seeders: list[tuple[str, Callable[[], SectionReport]]] = [
            ("notification_matrix", lambda: seed_notification_matrix(session, dry_run=dry_run)),
            ("admin_system_config", lambda: seed_global_admin_config(session, dry_run=dry_run)),
            ("incident_form_fields", lambda: seed_global_incident_form_fields(session, dry_run=dry_run)),
            ("incident_conditional_rules", lambda: seed_global_incident_conditional_rules(session, dry_run=dry_run)),
            ("incident_priority_matrix", lambda: seed_global_priority_matrix(session, dry_run=dry_run)),
            ("incident_reported_for_options", lambda: seed_global_reported_for_options(session, dry_run=dry_run)),
            ("integration_templates", lambda: seed_system_integration_templates(session, dry_run=dry_run)),
        ]
        if seed_admin:
            seeders.append(
                (
                    "bootstrap_admin",
                    lambda: seed_bootstrap_admin(
                        session,
                        admin_email=admin_email,
                        admin_password=admin_password,
                        admin_name=admin_name,
                        dry_run=dry_run,
                    ),
                )
            )

        for name, fn in seeders:
            report = fn()
            summary.record(name, report)
            logger.info(
                "seed[%s] dry_run=%s inserted=%d existing=%d would_insert=%d",
                name,
                dry_run,
                report.inserted,
                report.existing,
                report.would_insert,
            )
        return summary
    except Exception:
        session.rollback()
        raise
    finally:
        if owns_session:
            session.close()
            if dispose_fn is not None:
                dispose_fn()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Idempotent ITSM global database seeder (no schema DDL, no implicit tenants)."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect missing global defaults without modifying the database.",
    )
    parser.add_argument(
        "--seed-admin",
        action="store_true",
        help="Create initial MSP admin user from ADMIN_EMAIL / ADMIN_PASSWORD if absent.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        summary = seed_all(dry_run=args.dry_run, seed_admin=args.seed_admin)
    except ValueError as exc:
        logger.error("Seed configuration error: %s", exc)
        return 2
    except Exception as exc:
        logger.error("Seed execution failed: %s", exc)
        return 1

    action_word = "would_insert" if args.dry_run else "inserted"
    for name, sec in summary.sections.items():
        count = sec.would_insert if args.dry_run else sec.inserted
        print(f"  {name}: {action_word}={count}, existing={sec.existing}")
    print(
        f"Seed complete (dry_run={args.dry_run}): "
        f"{action_word}={summary.total_would_insert if args.dry_run else summary.total_inserted}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
