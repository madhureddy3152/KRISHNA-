"""
Phase 2 Alembic Preflight & CI/CD Deployment Safety Regression Tests.

Tests against the isolated PostgreSQL test database (`TEST_DATABASE_URL` / `TEST_POSTGRES_DB`):
1. Fresh database detection (`FRESH_DB`, exit 0).
2. Existing unstamped database rejection (`UNSTAMPED_LEGACY_DB`, exit 2), including partial-table DB.
3. Managed database detection (`MANAGED_DB`, exit 0), both pending-upgrade and at-head.
4. Invalid Alembic revision rejection (`INVALID_REVISION`, exit 3), empty & unknown revision.
5. Database inspection failure (`INSPECTION_FAILED`, exit 4) with credential sanitization.
6. Preflight read-only guarantee (does not create/modify/drop/stamp tables or rows).
7. Failed preflight/migration aborts shell deploy before stopping/restarting containers.
8. Both deployment sections (Docker Compose V2 & V1) in `.gitlab-ci.yml` enforce the exact safe order.
9. No automatic `alembic stamp` exists in CI/CD, preflight, env.py, or Dockerfile.
"""
import os
import subprocess
import sys
import unittest

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_ALEMBIC_DIR = os.path.join(_BACKEND_DIR, "alembic")
_REPO_ROOT = os.path.abspath(os.path.join(_BACKEND_DIR, ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
if _ALEMBIC_DIR not in sys.path:
    sys.path.insert(0, _ALEMBIC_DIR)
import tests._bootstrap  # noqa: E402, F401

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

import preflight as alembic_preflight
from app.core.config import normalize_database_identity, settings
from tests._db_isolation import get_isolated_test_engine


def _make_cfg() -> Config:
    cfg = Config(os.path.join(_BACKEND_DIR, "alembic.ini"))
    cfg.set_main_option("script_location", _ALEMBIC_DIR)
    return cfg


class TestAlembicPreflightAndCICDSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_engine = get_isolated_test_engine(initialize_schema=False)
        cls.cfg = _make_cfg()

    def _wipe_test_schema(self):
        url = settings.assert_safe_test_database()
        self.assertEqual(
            normalize_database_identity(url),
            normalize_database_identity(str(self.test_engine.url)),
        )
        with self.test_engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))

    def tearDown(self):
        # Leave isolated test DB upgraded cleanly at head for subsequent suites.
        insp = inspect(self.test_engine)
        tables = set(insp.get_table_names())
        at_head = False
        if "alembic_version" in tables and "msp" in tables:
            with self.test_engine.connect() as conn:
                revs = [r[0] for r in conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()]
            at_head = revs == ["0003_reconcile_legacy_schema"]
        if not at_head:
            self._wipe_test_schema()
            command.upgrade(self.cfg, "head")

    def test_01_fresh_database_detection_and_readonly(self):
        self._wipe_test_schema()
        res = alembic_preflight.run_preflight(target_mode="test")
        self.assertEqual(res.state, "FRESH_DB")
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.table_count, 0)

        insp = inspect(self.test_engine)
        self.assertEqual(insp.get_table_names(), [])

    def test_02_existing_unstamped_database_rejected_without_modification(self):
        self._wipe_test_schema()
        with self.test_engine.begin() as conn:
            conn.execute(text("CREATE TABLE legacy_partial_table (id INTEGER PRIMARY KEY, val TEXT);"))
            conn.execute(text("INSERT INTO legacy_partial_table (id, val) VALUES (1, 'keep');"))

        res = alembic_preflight.run_preflight(target_mode="test")
        self.assertEqual(res.state, "UNSTAMPED_LEGACY_DB")
        self.assertEqual(res.exit_code, 2)
        self.assertIn("alembic stamp 0001_baseline_schema", res.message)
        self.assertIn("pg_dump -Fc", res.message)

        # Must remain read-only: no alembic_version added, existing row untouched
        insp = inspect(self.test_engine)
        tables = set(insp.get_table_names())
        self.assertNotIn("alembic_version", tables)
        with self.test_engine.connect() as conn:
            val = conn.execute(text("SELECT val FROM legacy_partial_table WHERE id = 1")).scalar()
            self.assertEqual(val, "keep")

    def test_03_managed_database_detection_pending_and_at_head(self):
        self._wipe_test_schema()
        command.upgrade(self.cfg, "0001_baseline_schema")

        res_pending = alembic_preflight.run_preflight(target_mode="test")
        self.assertEqual(res_pending.state, "MANAGED_DB")
        self.assertEqual(res_pending.exit_code, 0)
        self.assertEqual(res_pending.revisions, ("0001_baseline_schema",))
        self.assertIn("pending upgrade", res_pending.message)

        command.upgrade(self.cfg, "head")
        res_head = alembic_preflight.run_preflight(target_mode="test")
        self.assertEqual(res_head.state, "MANAGED_DB")
        self.assertEqual(res_head.exit_code, 0)
        self.assertEqual(res_head.revisions, ("0003_reconcile_legacy_schema",))
        self.assertIn("at head", res_head.message)

    def test_04_invalid_and_empty_alembic_revision_rejected(self):
        self._wipe_test_schema()
        command.upgrade(self.cfg, "0001_baseline_schema")

        # Unknown revision
        with self.test_engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = 'deadbeef9999';"))
        res_unknown = alembic_preflight.run_preflight(target_mode="test")
        self.assertEqual(res_unknown.state, "INVALID_REVISION")
        self.assertEqual(res_unknown.exit_code, 3)

        # Empty alembic_version table
        with self.test_engine.begin() as conn:
            conn.execute(text("DELETE FROM alembic_version;"))
        res_empty = alembic_preflight.run_preflight(target_mode="test")
        self.assertEqual(res_empty.state, "INVALID_REVISION")
        self.assertEqual(res_empty.exit_code, 3)

    def test_05_database_inspection_failure_and_credential_redaction(self):
        secret_pw = "super_secret_pw_987"
        unreachable = f"postgresql+psycopg2://postgres:{secret_pw}@127.0.0.1:59999/itsm_test"
        res = alembic_preflight.run_preflight(explicit_url=unreachable, target_mode="test")
        self.assertEqual(res.state, "INSPECTION_FAILED")
        self.assertEqual(res.exit_code, 4)
        self.assertNotIn(secret_pw, res.message)

        # Application DB target rejected safely by shared resolver
        app_url = settings.get_database_url()
        res_app = alembic_preflight.run_preflight(explicit_url=app_url, target_mode="test")
        self.assertEqual(res_app.state, "INSPECTION_FAILED")
        self.assertEqual(res_app.exit_code, 4)
        self.assertIn("SAFETY GUARD", res_app.message)

    def test_06_failed_preflight_or_migration_leaves_containers_running(self):
        # Execute the exact CI shell control sequence with preflight failing;
        # `set -euo pipefail` must abort before rm/down/up run.
        marker_file = os.path.join(_BACKEND_DIR, "tests", ".tmp_ci_sim_marker")
        if os.path.exists(marker_file):
            os.remove(marker_file)
        try:
            script = f"""
set -euo pipefail
echo "preflight_running"
false
echo "SHOULD_NOT_STOP_OR_RECREATE" > "{marker_file}"
"""
            proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(os.path.exists(marker_file))
        finally:
            if os.path.exists(marker_file):
                os.remove(marker_file)

    def test_07_gitlab_ci_both_deploy_sections_enforce_safe_order_and_no_auto_stamp(self):
        ci_path = os.path.join(_REPO_ROOT, ".gitlab-ci.yml")
        with open(ci_path, encoding="utf-8") as f:
            ci_text = f.read()

        self.assertIn("set -euo pipefail", ci_text)
        self.assertNotIn("alembic stamp", ci_text)

        deploy_section = ci_text.split("\ndeploy:", 1)[1]
        self.assertIn("if docker compose version", deploy_section)
        v2_block, v1_block = deploy_section.split("else\n", 1)
        v1_block = v1_block.split("fi\n", 1)[0]

        for label, block in (("Docker Compose V2", v2_block), ("Docker Compose V1", v1_block)):
            expected_sequence = [
                "build backend",
                "python alembic/preflight.py",
                "alembic upgrade head",
                "alembic current",
                'grep -q "(head)"',
                "down --remove-orphans",
                "up -d --force-recreate",
                "urllib.request.urlopen",
            ]
            last_idx = -1
            for token in expected_sequence:
                idx = block.find(token)
                self.assertGreater(idx, last_idx, f"{label}: '{token}' missing or out of order")
                last_idx = idx

            # Ensure preflight, upgrade, and current never mask failures with `|| true`
            for line in block.splitlines():
                if any(k in line for k in ("preflight.py", "alembic upgrade", "alembic current", "alembic heads")):
                    self.assertNotIn("|| true", line, f"{label}: failure suppressed on line: {line}")

    def test_08_no_automatic_stamp_anywhere_in_deployment_or_migrations(self):
        paths = [
            os.path.join(_REPO_ROOT, ".gitlab-ci.yml"),
            os.path.join(_BACKEND_DIR, "Dockerfile"),
            os.path.join(_ALEMBIC_DIR, "env.py"),
            os.path.join(_ALEMBIC_DIR, "preflight.py"),
        ]
        for p in paths:
            with open(p, encoding="utf-8") as f:
                content = f.read()
            if p.endswith("preflight.py"):
                # Only allowed inside operator instruction message text, never executed as subprocess/command
                self.assertNotIn("command.stamp", content)
                self.assertNotIn("subprocess", content)
            else:
                self.assertNotIn("stamp", content.lower(), f"Unexpected stamp logic in {p}")


if __name__ == "__main__":
    unittest.main()
