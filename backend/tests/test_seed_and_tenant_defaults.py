"""
Phase 4 Tests: Explicit Idempotent Seed CLI, Legacy Repair Opt-In, and Tenant Config Boundaries.

Verifies on the isolated `itsm_test` PostgreSQL database:
1. Migrating a clean DB (`alembic upgrade head`) + `seed_all()` populates global defaults
   (`msp_id IS NULL, customer_id IS NULL`) without creating implicit MSP/Customer/User rows.
2. Double-running `seed_all()` is strictly idempotent (`total_inserted == 0`); `--dry-run` writes 0 rows;
   tenant-scoped configs do not block missing global keys; soft-deleted global rows stay soft-deleted.
3. `--seed-admin` is opt-in, requires credentials, and never overwrites existing user credentials/roles.
4. `IncidentFormConfigService` lazy tenant initialization does NOT resurrect deleted or soft-deleted
   fields, conditional rules, priority matrix cells, or reported-for options on subsequent GETs,
   and does NOT seed configs for soft-deleted MSP/Customer records.
5. `app.db.repair` does NOT implicitly synthesize MSP rows unless `--bootstrap-default-msp` is passed,
   and `python -m app.db.seed --dry-run` works safely under `ITSM_TESTING=1`.
"""
import os
import subprocess
import sys
import unittest
from uuid import uuid4

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
import tests._bootstrap  # noqa: E402, F401

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.core.config import normalize_database_identity, settings
from app.db.repair import run_legacy_data_repairs
from app.db.seed import seed_all
from app.models.admin_config import AdminSystemConfig
from app.models.customer import Customer
from app.models.incident_form_config import (
    IncidentConditionalRule,
    IncidentFormField,
    IncidentPriorityMatrix,
    IncidentReportedForOption,
)
from app.modules.integration.models import IntegrationTemplate
from app.models.msp import MSP
from app.models.notification_matrix import NotificationMatrixConfig
from app.models.user import User
from app.modules.incident_form_config.service import incident_form_config_service
from tests._db_isolation import get_isolated_test_engine


def _make_alembic_cfg() -> Config:
    cfg = Config(os.path.join(_BACKEND_DIR, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(_BACKEND_DIR, "alembic"))
    return cfg


class TestPhase4SeedAndTenantDefaults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_engine = get_isolated_test_engine(initialize_schema=False)
        cls.SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=cls.test_engine)
        cls.cfg = _make_alembic_cfg()

    def _wipe_and_migrate_test_db(self):
        url = settings.assert_safe_test_database()
        self.assertEqual(
            normalize_database_identity(url),
            normalize_database_identity(str(self.test_engine.url)),
        )
        with self.test_engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
        command.upgrade(self.cfg, "head")

    def tearDown(self):
        self._wipe_and_migrate_test_db()

    def test_01_fresh_migrate_and_seed_populates_only_global_defaults(self):
        self._wipe_and_migrate_test_db()
        with self.SessionFactory() as db:
            self.assertEqual(db.query(MSP).count(), 0)
            self.assertEqual(db.query(Customer).count(), 0)
            self.assertEqual(db.query(User).count(), 0)
            self.assertEqual(db.query(NotificationMatrixConfig).count(), 0)

            dry = seed_all(db, dry_run=True, seed_admin=False)
            self.assertEqual(dry.total_inserted, 0)
            self.assertEqual(dry.total_would_insert, 81)
            self.assertEqual(db.query(NotificationMatrixConfig).count(), 0)
            self.assertEqual(db.query(IncidentFormField).count(), 0)

            summary = seed_all(db, dry_run=False, seed_admin=False)
            self.assertEqual(summary.total_inserted, 81)
            self.assertEqual(db.query(NotificationMatrixConfig).count(), 43)
            self.assertEqual(db.query(AdminSystemConfig).count(), 1)
            self.assertEqual(db.query(IncidentFormField).count(), 13)
            self.assertEqual(db.query(IncidentConditionalRule).count(), 7)
            self.assertEqual(db.query(IncidentPriorityMatrix).count(), 9)
            self.assertEqual(db.query(IncidentReportedForOption).count(), 3)
            self.assertEqual(db.query(IntegrationTemplate).count(), 5)

            # Global defaults must never implicitly synthesize tenants or users
            self.assertEqual(db.query(MSP).count(), 0)
            self.assertEqual(db.query(Customer).count(), 0)
            self.assertEqual(db.query(User).count(), 0)

    def test_02_double_seed_idempotent_and_tenant_rows_do_not_block_global(self):
        self._wipe_and_migrate_test_db()
        with self.SessionFactory() as db:
            first = seed_all(db)
            self.assertEqual(first.total_inserted, 81)

            second = seed_all(db)
            self.assertEqual(second.total_inserted, 0)

            # Soft-delete a global field and hard-delete one global notification rule
            att_field = (
                db.query(IncidentFormField)
                .filter(
                    IncidentFormField.msp_id.is_(None),
                    IncidentFormField.customer_id.is_(None),
                    IncidentFormField.field_name == "attachment",
                )
                .one()
            )
            att_field.is_deleted = True

            db.query(NotificationMatrixConfig).filter(
                NotificationMatrixConfig.msp_id.is_(None),
                NotificationMatrixConfig.customer_id.is_(None),
                NotificationMatrixConfig.role == "admin",
                NotificationMatrixConfig.event_type == "SYSTEM_HEALTH_ALERT",
            ).delete(synchronize_session=False)

            # Also add a tenant-scoped AdminSystemConfig & NotificationMatrixConfig
            msp = MSP(
                id=uuid4(),
                name="Seed Isolation MSP",
                code=f"SEED{uuid4().hex[:6].upper()}",
                slug=f"seed-{uuid4().hex[:6]}",
                domain=f"{uuid4().hex[:6]}.example.com",
            )
            db.add(msp)
            db.flush()
            db.add(AdminSystemConfig(msp_id=msp.id, customer_id=None))
            db.commit()

            third = seed_all(db)
            # Only the missing global notification rule is restored; soft-deleted global field stays deleted
            self.assertEqual(third.sections["notification_matrix"].inserted, 1)
            self.assertEqual(third.sections["incident_form_fields"].inserted, 0)
            db.refresh(att_field)
            self.assertTrue(att_field.is_deleted)

            # Deleting the global AdminSystemConfig while MSP row exists still restores global AdminSystemConfig
            db.query(AdminSystemConfig).filter(
                AdminSystemConfig.msp_id.is_(None),
                AdminSystemConfig.customer_id.is_(None),
            ).delete(synchronize_session=False)
            db.commit()
            fourth = seed_all(db)
            self.assertEqual(fourth.sections["admin_system_config"].inserted, 1)

    def test_03_seed_admin_is_opt_in_and_never_overwrites_existing_user(self):
        self._wipe_and_migrate_test_db()
        with self.SessionFactory() as db:
            with self.assertRaises(ValueError):
                seed_all(db, seed_admin=True, admin_email="", admin_password="")

            res1 = seed_all(
                db,
                seed_admin=True,
                admin_email="bootstrap.admin@example.com",
                admin_password="InitialStrongPassword!123",
                admin_name="Bootstrap Admin",
            )
            self.assertEqual(res1.sections["bootstrap_admin"].inserted, 1)

            admin = db.query(User).filter(User.email == "bootstrap.admin@example.com").one()
            original_hash = admin.hashed_password
            self.assertEqual(admin.role, "admin")
            self.assertEqual(admin.activation_status, "Active")

            # Mutate role/name intentionally and re-run --seed-admin; existing user must remain untouched
            admin.full_name = "Renamed Admin"
            admin.role = "msp_admin"
            db.commit()

            res2 = seed_all(
                db,
                seed_admin=True,
                admin_email="bootstrap.admin@example.com",
                admin_password="DifferentPassword!999",
                admin_name="Overwrite Attempt",
            )
            self.assertEqual(res2.sections["bootstrap_admin"].inserted, 0)
            self.assertEqual(res2.sections["bootstrap_admin"].existing, 1)

            db.refresh(admin)
            self.assertEqual(admin.hashed_password, original_hash)
            self.assertEqual(admin.full_name, "Renamed Admin")
            self.assertEqual(admin.role, "msp_admin")

    def test_04_tenant_form_config_never_resurrects_deleted_or_soft_deleted_configs(self):
        self._wipe_and_migrate_test_db()
        with self.SessionFactory() as db:
            msp = MSP(
                id=uuid4(),
                name="Tenant Config MSP",
                code=f"TCFG{uuid4().hex[:6].upper()}",
                slug=f"tcfg-{uuid4().hex[:6]}",
                domain=f"{uuid4().hex[:6]}.tenant.example",
            )
            db.add(msp)
            db.flush()

            cust = Customer(
                id=uuid4(),
                name="Tenant Config Customer",
                code=f"CUST{uuid4().hex[:6].upper()}",
                slug=f"cust-{uuid4().hex[:6]}",
                msp_id=msp.id,
            )
            deleted_cust = Customer(
                id=uuid4(),
                name="Deleted Customer",
                code=f"DCST{uuid4().hex[:6].upper()}",
                slug=f"dcst-{uuid4().hex[:6]}",
                msp_id=msp.id,
                is_deleted=True,
            )
            db.add_all([cust, deleted_cust])
            db.commit()

            # Initial GET lazily initializes tenant defaults
            initial_bundle = incident_form_config_service.get_full_config(
                db, msp_id=msp.id, customer_id=cust.id
            )
            self.assertEqual(len(initial_bundle["fields"]), 13)
            self.assertEqual(len(initial_bundle["conditional_rules"]), 7)
            self.assertEqual(len(initial_bundle["priority_matrix"]), 9)
            self.assertEqual(len(initial_bundle["reported_for_options"]), 3)

            # 1. Soft-delete ALL conditional rules for customer -> subsequent GET returns []
            for rule in list(initial_bundle["conditional_rules"]):
                self.assertTrue(
                    incident_form_config_service.delete_conditional_rule(
                        db, rule.id, msp_id=msp.id, customer_id=cust.id
                    )
                )
            self.assertEqual(
                incident_form_config_service.get_conditional_rules(db, msp_id=msp.id, customer_id=cust.id),
                [],
            )

            # 2. Delete default reported-for options ('customer' & 'another_employee') -> GET must not recreate them
            opts_by_key = {o.option_key: o for o in initial_bundle["reported_for_options"]}
            self.assertTrue(
                incident_form_config_service.delete_reported_for_option(
                    db, opts_by_key["customer"].id, msp_id=msp.id, customer_id=cust.id
                )
            )
            self.assertTrue(
                incident_form_config_service.delete_reported_for_option(
                    db, opts_by_key["another_employee"].id, msp_id=msp.id, customer_id=cust.id
                )
            )
            remaining_opts = incident_form_config_service.get_reported_for_options(
                db, msp_id=msp.id, customer_id=cust.id
            )
            self.assertEqual([o.option_key for o in remaining_opts], ["myself"])

            # 3. Delete optional field -> GET must not recreate it
            req_name_field = next(f for f in initial_bundle["fields"] if f.field_name == "requester_name")
            self.assertTrue(
                incident_form_config_service.delete_field(
                    db, req_name_field.id, msp_id=msp.id, customer_id=cust.id
                )
            )

            # 4. Soft-delete entire priority matrix -> GET must return [] and not recreate
            db.query(IncidentPriorityMatrix).filter(
                IncidentPriorityMatrix.customer_id == cust.id
            ).update({IncidentPriorityMatrix.is_deleted: True}, synchronize_session=False)
            db.commit()

            refetched = incident_form_config_service.get_full_config(
                db, msp_id=msp.id, customer_id=cust.id
            )
            self.assertNotIn("requester_name", [f.field_name for f in refetched["fields"]])
            self.assertEqual(refetched["conditional_rules"], [])
            self.assertEqual(refetched["priority_matrix"], [])
            self.assertEqual([o.option_key for o in refetched["reported_for_options"]], ["myself"])

            # 5. Soft-deleted customer must NOT receive seeded config rows on GET
            deleted_bundle = incident_form_config_service.get_full_config(
                db, msp_id=msp.id, customer_id=deleted_cust.id
            )
            self.assertEqual(deleted_bundle["fields"], [])
            self.assertEqual(
                db.query(IncidentFormField).filter(IncidentFormField.customer_id == deleted_cust.id).count(),
                0,
            )

    def test_05_cli_dry_run_and_repair_opt_in_msp_bootstrap(self):
        self._wipe_and_migrate_test_db()
        env = os.environ.copy()
        env["ITSM_TESTING"] = "1"
        env["TESTING"] = "true"
        proc = subprocess.run(
            [sys.executable, "-m", "app.db.seed", "--dry-run"],
            cwd=_BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("would_insert=81", proc.stdout)

        with self.SessionFactory() as db:
            # Verify CLI --dry-run did not insert anything
            self.assertEqual(db.query(NotificationMatrixConfig).count(), 0)

            # Repair without --bootstrap-default-msp must NOT create any fake/default MSP
            rep1 = run_legacy_data_repairs(db, dry_run=False, bootstrap_default_msp=False)
            self.assertEqual(rep1.actions["default_msp_bootstrapped"], 0)
            self.assertEqual(db.query(MSP).count(), 0)

            # Explicit opt-in bootstrap_default_msp creates 1 MSP cleanly
            rep2 = run_legacy_data_repairs(db, dry_run=False, bootstrap_default_msp=True)
            self.assertEqual(rep2.actions["default_msp_bootstrapped"], 1)
            self.assertEqual(db.query(MSP).count(), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
