"""
Phase 2 Alembic Migration Architecture Regression Tests.

Verifies on the isolated PostgreSQL test database (TEST_DATABASE_URL / TEST_POSTGRES_DB):
1. Safety guard in alembic/env.py blocks application DB and missing test DB config.
2. Fresh installation (`alembic upgrade head`) creates all 59 ORM tables,
   14 custom partial/functional/integration indexes, and `trg_customer_before_delete`.
3. `trg_customer_before_delete` executes cleanly on customer deletion.
4. `alembic check` reports zero drift after `upgrade head`.
5. Existing database onboarding (`alembic stamp 0001_baseline_schema` -> `alembic upgrade head`)
   reconciles missing ORM indexes without modifying or losing existing rows.
6. Full `downgrade -1` -> `downgrade base` -> `upgrade head` roundtrip succeeds.
"""
import os
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
import tests._bootstrap  # noqa: E402, F401

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from app.core.config import normalize_database_identity, settings
from app.db.base_class import Base
from tests._db_isolation import get_isolated_test_engine


def _make_alembic_cfg() -> Config:
    ini_path = os.path.join(_BACKEND_DIR, "alembic.ini")
    cfg = Config(ini_path)
    cfg.set_main_option("script_location", os.path.join(_BACKEND_DIR, "alembic"))
    return cfg


class TestAlembicMigrations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_engine = get_isolated_test_engine(initialize_schema=False)
        cls.cfg = _make_alembic_cfg()

    def _wipe_public_schema_on_test_db(self):
        # Strictly targets the validated isolated test engine (never app DB).
        url = settings.assert_safe_test_database()
        self.assertEqual(
            normalize_database_identity(url),
            normalize_database_identity(str(self.test_engine.url)),
        )
        with self.test_engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))

    def tearDown(self):
        # Leave isolated test DB migrated at head for any subsequent test suites.
        insp = inspect(self.test_engine)
        if "alembic_version" not in insp.get_table_names() or "msp" not in insp.get_table_names():
            self._wipe_public_schema_on_test_db()
            command.upgrade(self.cfg, "head")

    def test_01_fresh_upgrade_check_indexes_and_trigger(self):
        self._wipe_public_schema_on_test_db()
        command.upgrade(self.cfg, "head")

        insp = inspect(self.test_engine)
        db_tables = set(insp.get_table_names())
        orm_tables = set(Base.metadata.tables.keys())
        self.assertTrue(orm_tables.issubset(db_tables), f"Missing tables: {orm_tables - db_tables}")
        self.assertIn("alembic_version", db_tables)

        with self.test_engine.connect() as conn:
            ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            self.assertEqual(ver, "0003_reconcile_legacy_schema")

            custom_idx_names = {
                r[0]
                for r in conn.execute(
                    text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
                ).fetchall()
            }
            expected_custom = {
                "ix_categories_customer_name_unique",
                "ix_categories_msp_name_unique",
                "ix_customer_msp_slug",
                "ix_group_managers_unique_active",
                "ix_group_members_unique_active",
                "uq_active_incident_problem_link",
                "ix_ticket_msp_ticket_number",
                "ix_ticket_active_escalation",
                "ix_int_cred_integration_id",
                "ix_int_log_incident_id",
                "uq_event_source_external_tenant",
            }
            self.assertTrue(expected_custom.issubset(custom_idx_names))

            trig = conn.execute(
                text(
                    "SELECT trigger_name FROM information_schema.triggers "
                    "WHERE trigger_schema = 'public' AND event_object_table = 'customer'"
                )
            ).scalar()
            self.assertEqual(trig, "trg_customer_before_delete")

        # Verify trigger functionally soft-deletes customer users when customer is deleted
        msp_id = str(uuid4())
        cust_id = str(uuid4())
        user_id = str(uuid4())
        with self.test_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO msp (id, name, code, domain, status) "
                    "VALUES (:id, 'MigMSP', :code, :dom, 'active')"
                ),
                {"id": msp_id, "code": f"M_{uuid4().hex[:6]}", "dom": f"{uuid4().hex[:6]}.test"},
            )
            conn.execute(
                text(
                    "INSERT INTO customer (id, msp_id, name, code, status) "
                    "VALUES (:id, :msp_id, 'MigCust', :code, 'active')"
                ),
                {"id": cust_id, "msp_id": msp_id, "code": f"C_{uuid4().hex[:6]}"},
            )
            conn.execute(
                text(
                    'INSERT INTO "user" (id, email, msp_id, customer_id, is_active, is_deleted, user_type) '
                    "VALUES (:id, :em, :msp_id, :cid, true, false, 'customer')"
                ),
                {"id": user_id, "em": f"u-{uuid4().hex[:6]}@mig.test", "msp_id": msp_id, "cid": cust_id},
            )
            conn.execute(text("DELETE FROM customer WHERE id = :cid"), {"cid": cust_id})
            row = conn.execute(
                text('SELECT is_active, is_deleted, activation_status FROM "user" WHERE id = :id'),
                {"id": user_id},
            ).fetchone()
            self.assertEqual((row[0], row[1], row[2]), (False, True, "Disabled"))

        # Confirm zero pending operations against Base.metadata
        command.check(self.cfg)

    def test_02_existing_db_stamp_and_upgrade_reconciles_indexes_preserving_data(self):
        self._wipe_public_schema_on_test_db()
        command.upgrade(self.cfg, "0001_baseline_schema")

        # Simulate pre-Alembic legacy DB: drop alembic_version + drop two ORM indexes, insert data
        msp_id = str(uuid4())
        with self.test_engine.begin() as conn:
            conn.execute(text("DROP TABLE alembic_version;"))
            conn.execute(text("DROP INDEX IF EXISTS ix_ticket_category_id;"))
            conn.execute(text("DROP INDEX IF EXISTS ix_problems_problem_manager_id;"))
            conn.execute(
                text(
                    "INSERT INTO msp (id, name, code, domain, status) "
                    "VALUES (:id, 'ExistingMSP', :code, :dom, 'active')"
                ),
                {"id": msp_id, "code": f"EX_{uuid4().hex[:6]}", "dom": f"{uuid4().hex[:6]}.existing"},
            )

        # Existing DB onboarding: stamp baseline -> upgrade head
        command.stamp(self.cfg, "0001_baseline_schema")
        command.upgrade(self.cfg, "head")

        with self.test_engine.connect() as conn:
            msp_name = conn.execute(text("SELECT name FROM msp WHERE id = :id"), {"id": msp_id}).scalar()
            self.assertEqual(msp_name, "ExistingMSP")
            idxs = {
                r[0]
                for r in conn.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")).fetchall()
            }
            self.assertIn("ix_ticket_category_id", idxs)
            self.assertIn("ix_problems_problem_manager_id", idxs)
            ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            self.assertEqual(ver, "0003_reconcile_legacy_schema")

    def test_03_downgrade_and_reupgrade_roundtrip(self):
        self._wipe_public_schema_on_test_db()
        command.upgrade(self.cfg, "head")

        command.downgrade(self.cfg, "0002_reconcile_legacy_indexes")
        command.downgrade(self.cfg, "0001_baseline_schema")
        command.downgrade(self.cfg, "base")

        insp = inspect(self.test_engine)
        remaining = [t for t in insp.get_table_names() if t != "alembic_version"]
        self.assertEqual(remaining, [])

        command.upgrade(self.cfg, "head")
        insp_after = inspect(self.test_engine)
        self.assertEqual(len([t for t in insp_after.get_table_names() if t != "alembic_version"]), 59)

    def test_04_alembic_env_rejects_app_db_under_test_runtime(self):
        import subprocess

        app_url = settings.get_database_url()
        alembic_bin = os.path.join(_BACKEND_DIR, "venv", "bin", "alembic")
        if not os.path.exists(alembic_bin):
            alembic_bin = sys.executable

        cmd_base = [alembic_bin] if alembic_bin.endswith("alembic") else [sys.executable, "-m", "alembic"]

        # 1. Refuses -x db_url pointing at application DB when ITSM_TESTING=1
        env_with_guard = dict(os.environ)
        env_with_guard["ITSM_TESTING"] = "1"
        env_with_guard["TESTING"] = "true"
        proc_app = subprocess.run(
            [*cmd_base, "-x", f"db_url={app_url}", "current"],
            cwd=_BACKEND_DIR,
            env=env_with_guard,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc_app.returncode, 0)
        self.assertIn("SAFETY GUARD", proc_app.stderr + proc_app.stdout)

        # 2. Refuses missing TEST_DATABASE_URL / TEST_POSTGRES_DB when ITSM_TESTING=1
        env_missing = dict(env_with_guard)
        env_missing.pop("TEST_DATABASE_URL", None)
        env_missing.pop("TEST_POSTGRES_DB", None)
        env_missing.pop("ALEMBIC_DATABASE_URL", None)
        proc_missing = subprocess.run(
            [*cmd_base, "current"],
            cwd=_BACKEND_DIR,
            env=env_missing,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc_missing.returncode, 0)
        self.assertIn("TEST_DATABASE_URL", proc_missing.stderr + proc_missing.stdout)


if __name__ == "__main__":
    unittest.main()
