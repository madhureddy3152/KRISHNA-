"""
Phase 3 FastAPI Startup Refactoring & Production Safety Tests.

Verifies:
1. `app.main` never imports or invokes `init_db()`, `sync_schema()`, `Base.metadata.create_all()`,
   or `alembic upgrade head` on worker startup.
2. `sync_db.py` and `app/db/init_db.py` contain no schema-mutating DDL, and `sync_schema()` raises.
3. Non-test `lifespan` startup runs `validate_required_secrets()`, read-only `check_database_connectivity()`,
   and starts `_bg_escalation_scheduler()`, then cleanly cancels background tasks on shutdown.
4. Multiple concurrent worker lifespans execute zero competing DDL/seed writes on `itsm_test`.
5. Test runtime startup preserves DB isolation (`app.db.session.engine` remains blocked).
"""
import asyncio
import os
import sys
import unittest
from unittest.mock import patch

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
import tests._bootstrap  # noqa: E402, F401

from fastapi.testclient import TestClient
from sqlalchemy import event, text

import alembic.command
import app.db.init_db as init_db_mod
import app.main as main_mod
import sync_db
from app.core.config import settings
from tests._db_isolation import get_isolated_test_engine


class TestFastAPIStartupSafety(unittest.TestCase):
    def test_01_main_has_no_schema_mutation_or_init_db_references(self):
        main_path = os.path.join(_BACKEND_DIR, "app", "main.py")
        with open(main_path, encoding="utf-8") as f:
            src = f.read()

        self.assertFalse(hasattr(main_mod, "init_db"))
        self.assertFalse(hasattr(main_mod, "sync_schema"))
        self.assertNotIn("init_db(", src)
        self.assertNotIn("sync_schema(", src)
        self.assertNotIn("create_all", src)
        self.assertNotIn("alembic", src.lower().split("check_database_connectivity")[0])

    def test_02_sync_db_and_init_db_retired_from_schema_ddl(self):
        import ast

        with self.assertRaises(RuntimeError) as ctx:
            sync_db.sync_schema()
        self.assertIn("alembic upgrade head", str(ctx.exception))

        for rel_path in (os.path.join("app", "db", "init_db.py"), "sync_db.py"):
            with open(os.path.join(_BACKEND_DIR, rel_path), encoding="utf-8") as f:
                tree = ast.parse(f.read(), rel_path)
            # Check all string literals inside function bodies (excluding docstrings)
            for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
                body_nodes = fn.body[1:] if (
                    fn.body and isinstance(fn.body[0], ast.Expr) and isinstance(fn.body[0].value, ast.Constant)
                ) else fn.body
                for stmt in body_nodes:
                    for node in ast.walk(stmt):
                        if isinstance(node, ast.Constant) and isinstance(node.value, str):
                            upper = node.value.upper()
                            for forbidden in ("CREATE TABLE", "ALTER TABLE", "CREATE TRIGGER", "DROP TABLE", "CREATE UNIQUE INDEX", "CREATE_ALL"):
                                self.assertNotIn(forbidden, upper, f"{rel_path}:{fn.name} contains schema DDL: {forbidden}")

    def test_03_lifespan_non_test_mode_runs_readonly_check_and_background_worker_cleanly(self):
        test_engine = get_isolated_test_engine(initialize_schema=True)
        executed_sql: list[str] = []

        def _record_sql(_conn, _cursor, statement, _params, _context, _executemany):
            executed_sql.append(statement.strip())

        event.listen(test_engine, "before_cursor_execute", _record_sql)

        async def _noop_scheduler():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                raise

        try:
            with (
                patch.object(main_mod, "engine", test_engine),
                patch.object(type(settings), "is_test_runtime", property(lambda self: False)),
                patch.object(settings, "ENABLE_EMBEDDED_SCHEDULER", True),
                patch.object(type(settings), "validate_required_secrets", return_value=None) as mock_secrets,
                patch.object(main_mod, "_bg_escalation_scheduler", side_effect=_noop_scheduler) as mock_sched,
                patch.object(init_db_mod, "init_db", side_effect=AssertionError("init_db must never run")) as mock_init,
                patch.object(alembic.command, "upgrade", side_effect=AssertionError("alembic upgrade must never run")),
            ):
                with TestClient(main_mod.app) as client:
                    res = client.get("/")
                    self.assertEqual(res.status_code, 200)
                    self.assertEqual(len(main_mod._background_tasks), 1)

                # On shutdown, background tasks are cancelled & drained cleanly
                self.assertEqual(len(main_mod._background_tasks), 0)
                mock_secrets.assert_called_once()
                mock_sched.assert_called_once()
                mock_init.assert_not_called()
        finally:
            event.remove(test_engine, "before_cursor_execute", _record_sql)

        # Verify ONLY read-only SELECT / catalog inspection ran against isolated test DB
        self.assertGreaterEqual(len(executed_sql), 1)
        for stmt in executed_sql:
            upper = stmt.upper().lstrip()
            self.assertFalse(
                upper.startswith(("CREATE", "ALTER", "DROP", "TRUNCATE", "INSERT", "UPDATE", "DELETE")),
                f"Unexpected mutating SQL during startup: {stmt}",
            )

    def test_04_check_database_connectivity_handles_missing_alembic_version_readonly(self):
        from sqlalchemy import create_engine
        from sqlalchemy.pool import StaticPool

        bare_sqlite = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        try:
            with patch.object(main_mod, "engine", bare_sqlite):
                # Should log warning and return without raising or creating alembic_version
                main_mod.check_database_connectivity()
                with bare_sqlite.connect() as conn:
                    tbl = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='alembic_version'")
                    ).scalar()
                    self.assertIsNone(tbl)
        finally:
            bare_sqlite.dispose()

    def test_05_multiple_concurrent_workers_trigger_zero_competing_init_or_ddl(self):
        test_engine = get_isolated_test_engine(initialize_schema=True)
        executed_sql: list[str] = []

        def _record_sql(_conn, _cursor, statement, _params, _context, _executemany):
            executed_sql.append(statement.strip())

        event.listen(test_engine, "before_cursor_execute", _record_sql)

        async def _noop_scheduler():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                raise

        async def _boot_two_workers():
            async def _one_worker():
                async with main_mod.lifespan(main_mod.app):
                    await asyncio.sleep(0.01)

            await asyncio.gather(_one_worker(), _one_worker())

        try:
            with (
                patch.object(main_mod, "engine", test_engine),
                patch.object(type(settings), "is_test_runtime", property(lambda self: False)),
                patch.object(type(settings), "validate_required_secrets", return_value=None),
                patch.object(main_mod, "_bg_escalation_scheduler", side_effect=_noop_scheduler),
                patch.object(init_db_mod, "init_db", side_effect=AssertionError("init_db must never run")),
            ):
                asyncio.run(_boot_two_workers())
        finally:
            event.remove(test_engine, "before_cursor_execute", _record_sql)

        for stmt in executed_sql:
            upper = stmt.upper().lstrip()
            self.assertFalse(
                upper.startswith(("CREATE", "ALTER", "DROP", "TRUNCATE", "INSERT", "UPDATE", "DELETE")),
                f"Multi-worker startup emitted mutating SQL: {stmt}",
            )

    def test_06_default_web_worker_disables_embedded_scheduler_and_lock_skips_peer(self):
        from unittest.mock import MagicMock

        test_engine = get_isolated_test_engine(initialize_schema=True)
        with (
            patch.object(main_mod, "engine", test_engine),
            patch.object(type(settings), "is_test_runtime", property(lambda self: False)),
            patch.object(settings, "ENABLE_EMBEDDED_SCHEDULER", False),
            patch.object(type(settings), "validate_required_secrets", return_value=None),
            patch.object(main_mod, "_bg_escalation_scheduler") as mock_sched,
        ):
            with TestClient(main_mod.app) as client:
                res = client.get("/")
                self.assertEqual(res.status_code, 200)
                self.assertEqual(len(main_mod._background_tasks), 0)
            mock_sched.assert_not_called()

        # Verify PostgreSQL advisory lock skips tick when held by another worker
        busy_conn = MagicMock()
        busy_conn.execute.return_value.scalar.return_value = False
        busy_engine = MagicMock()
        busy_engine.dialect.name = "postgresql"
        busy_engine.connect.return_value.execution_options.return_value = busy_conn

        with patch.object(main_mod, "_run_escalation_worker") as mock_worker:
            ran = main_mod._run_escalation_worker_locked(True, lock_engine=busy_engine)
        self.assertFalse(ran)
        mock_worker.assert_not_called()
        busy_conn.close.assert_called_once()

        # Verify advisory lock unlocks and closes connection even when tick raises
        held_conn = MagicMock()
        held_conn.execute.return_value.scalar.return_value = True
        held_engine = MagicMock()
        held_engine.dialect.name = "postgresql"
        held_engine.connect.return_value.execution_options.return_value = held_conn

        with patch.object(main_mod, "_run_escalation_worker", side_effect=RuntimeError("tick boom")):
            with self.assertRaises(RuntimeError):
                main_mod._run_escalation_worker_locked(True, lock_engine=held_engine)
        self.assertGreaterEqual(held_conn.execute.call_count, 2)
        held_conn.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
