"""
Regression tests for Phase 1 PostgreSQL Test Database Isolation & Safety Guards.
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

import psycopg
import psycopg2
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

import tests._bootstrap as test_bootstrap
from app.core.config import Settings, normalize_database_identity, settings
from app.db.base_class import Base
from tests._db_isolation import (
    create_isolated_test_database,
    get_isolated_test_engine,
    install_application_db_guard,
    isolated_app_client_context,
)


class TestDatabaseIsolationGuards(unittest.TestCase):
    def test_bootstrap_activates_flags_and_guards_before_app_modules(self):
        self.assertEqual(os.environ.get("ITSM_TESTING"), "1")
        self.assertTrue(settings.is_test_runtime)
        self.assertTrue(test_bootstrap._SQLALCHEMY_GUARD_INSTALLED)
        self.assertTrue(test_bootstrap._PSYCOPG2_GUARD_INSTALLED)
        self.assertTrue(test_bootstrap._PSYCOPG_GUARD_INSTALLED)

    def test_no_fallback_to_application_database_url(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TEST_DATABASE_URL", None)
            os.environ.pop("TEST_POSTGRES_DB", None)
            cfg = Settings(
                _env_file=None,
                ENVIRONMENT="development",
                POSTGRES_SERVER="localhost",
                POSTGRES_USER="postgres",
                POSTGRES_PASSWORD="localpassword",
                POSTGRES_DB="itsm",
                SECRET_KEY="x" * 32,
            )
            with self.assertRaises(RuntimeError) as ctx:
                cfg.get_test_database_url()
            self.assertIn("TEST_DATABASE_URL", str(ctx.exception))

    def test_guard_rejects_matching_application_database_and_aliases(self):
        cfg = Settings(
            _env_file=None,
            ENVIRONMENT="development",
            POSTGRES_SERVER="localhost",
            POSTGRES_USER="postgres",
            POSTGRES_PASSWORD="pw",
            POSTGRES_DB="itsm",
            TEST_DATABASE_URL="postgresql+psycopg://postgres:pw@127.0.0.1:5432/itsm?sslmode=disable",
            SECRET_KEY="x" * 32,
        )
        with self.assertRaises(RuntimeError) as ctx:
            cfg.assert_safe_test_database(cfg.TEST_DATABASE_URL)
        self.assertIn("matches the configured application database", str(ctx.exception))

        self.assertEqual(
            normalize_database_identity("postgresql+psycopg2://u:p@localhost:5432/itsm"),
            normalize_database_identity("postgresql+psycopg://u:p@127.0.0.1:5432/itsm"),
        )

    def test_guard_rejects_strict_production_and_reserved_dbs(self):
        prod_cfg = Settings(
            _env_file=None,
            ENVIRONMENT="production",
            DEPLOYMENT_MODE="production",
            DATABASE_URI="postgresql+psycopg2://postgres:pw@prod-db.internal:5432/itsm",
            TEST_DATABASE_URL="postgresql+psycopg2://postgres:pw@localhost:5432/itsm_test",
            SECRET_KEY="x" * 40,
        )
        with self.assertRaises(RuntimeError) as ctx_prod:
            prod_cfg.assert_safe_test_database(prod_cfg.TEST_DATABASE_URL)
        self.assertIn("strict production", str(ctx_prod.exception))

        reserved_cfg = Settings(
            _env_file=None,
            ENVIRONMENT="development",
            POSTGRES_SERVER="localhost",
            POSTGRES_DB="itsm",
            SECRET_KEY="x" * 32,
        )
        for bad_name in ("postgres", "scaloz_super_admin", "itsm_staging"):
            bad_url = f"postgresql+psycopg2://postgres:pw@localhost:5432/{bad_name}"
            with self.assertRaises(RuntimeError):
                reserved_cfg.assert_safe_test_database(bad_url)

    def test_application_engine_sql_blocked_during_tests(self):
        install_application_db_guard()
        from app.db.session import engine as app_engine

        with self.assertRaises(RuntimeError) as ctx:
            with app_engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        self.assertIn("SAFETY GUARD", str(ctx.exception))

    def test_alternative_sqlalchemy_engine_to_app_db_blocked(self):
        app_url = settings.get_database_url()
        _, app_host, app_port, app_db = normalize_database_identity(app_url)
        candidates = [
            app_url,
            f"postgresql+psycopg2://postgres:wrongpw@127.0.0.1:{app_port}/{app_db}",
            f"postgresql+psycopg://postgres:wrongpw@localhost:{app_port}/{app_db.upper()}",
        ]
        for url in candidates:
            alt_engine = create_engine(url)
            try:
                with self.assertRaises(RuntimeError) as ctx:
                    with alt_engine.connect() as conn:
                        conn.execute(text("SELECT 1"))
                self.assertIn("SAFETY GUARD", str(ctx.exception))
            finally:
                alt_engine.dispose()

        # Non-application DB identity passes the guard (only hits driver/socket, mocked here)
        with patch.object(test_bootstrap, "_ORIG_PSYCOPG2_CONNECT", return_value="NON_APP_CONN") as mock_pg2:
            raw_conn = psycopg2.connect(host=app_host, port=app_port, dbname="scaloz_super_admin", user="postgres", password="pw")
            self.assertEqual(raw_conn, "NON_APP_CONN")
            mock_pg2.assert_called_once()

    def test_direct_psycopg2_and_psycopg_to_app_db_blocked_and_non_app_allowed(self):
        app_url = settings.get_database_url()
        _, app_host, app_port, app_db = normalize_database_identity(app_url)

        # psycopg2 blocked across URI, keyword args, and libpq conninfo string
        for fn in (
            lambda: psycopg2.connect(app_url),
            lambda: psycopg2.connect(host="127.0.0.1", port=app_port, dbname=app_db, user="postgres", password="pw"),
            lambda: psycopg2.connect(f"host=localhost port={app_port} dbname={app_db} user=postgres"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                fn()
            self.assertIn("SAFETY GUARD", str(ctx.exception))

        # psycopg.connect, Connection.connect, and AsyncConnection.connect blocked
        libpq_dsn = f"host=127.0.0.1 port={app_port} dbname={app_db} user=postgres"
        with self.assertRaises(RuntimeError) as ctx2:
            psycopg.connect(libpq_dsn)
        self.assertIn("SAFETY GUARD", str(ctx2.exception))

        with self.assertRaises(RuntimeError) as ctx3:
            psycopg.Connection.connect(host="localhost", port=app_port, dbname=app_db, user="postgres")
        self.assertIn("SAFETY GUARD", str(ctx3.exception))

        async def _try_async():
            await psycopg.AsyncConnection.connect(host="127.0.0.1", port=app_port, dbname=app_db, user="postgres")

        with self.assertRaises(RuntimeError) as ctx4:
            asyncio.run(_try_async())
        self.assertIn("SAFETY GUARD", str(ctx4.exception))

        # Verify non-app DB target is NOT blocked by psycopg wrapper
        with patch.object(test_bootstrap, "_ORIG_PSYCOPG_CONNECT", return_value="ALLOWED_PG3") as mock_pg3:
            conn = psycopg.connect(host=app_host, port=app_port, dbname="itsm_other_db", user="postgres")
            self.assertEqual(conn, "ALLOWED_PG3")
            mock_pg3.assert_called_once()

    def test_sqlite_engine_allowed(self):
        sqlite_engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        try:
            with sqlite_engine.connect() as conn:
                val = conn.execute(text("SELECT 1")).scalar()
                self.assertEqual(val, 1)
        finally:
            sqlite_engine.dispose()

    def test_isolated_postgresql_engine_connection_succeeds(self):
        test_engine = get_isolated_test_engine(initialize_schema=True)
        with test_engine.connect() as conn:
            db_name = conn.execute(text("SELECT current_database()")).scalar()
        _, _, _, app_db = normalize_database_identity(settings.get_database_url())
        self.assertNotEqual(db_name.lower(), app_db.lower())
        self.assertIn("test", db_name.lower())

    def test_testclient_startup_cannot_invoke_init_db_or_app_db(self):
        import app.db.init_db as init_db_mod
        import app.main as main_mod

        self.assertFalse(hasattr(main_mod, "init_db"))
        with patch.object(init_db_mod, "init_db", side_effect=AssertionError("init_db must not execute")) as mock_init:
            with TestClient(main_mod.app) as client:
                res = client.get("/")
                self.assertEqual(res.status_code, 200)
            mock_init.assert_not_called()

    def test_isolated_app_client_context_blocks_init_db_and_routes_sessionlocal(self):
        import app.db.init_db as init_db_mod
        import app.db.session as session_mod
        import app.main as main_mod

        sqlite_test_engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=sqlite_test_engine)

        with isolated_app_client_context(test_engine=sqlite_test_engine) as (db, client):
            res = client.get("/")
            self.assertEqual(res.status_code, 200)
            self.assertIs(session_mod.SessionLocal.kw["bind"], sqlite_test_engine)
            with self.assertRaises(AssertionError):
                init_db_mod.init_db()

        self.assertIs(session_mod.SessionLocal.kw["bind"], session_mod.engine)

    def test_create_isolated_test_database_guarded_against_app_db(self):
        with patch.dict(os.environ, {"TEST_DATABASE_URL": "postgresql+psycopg2://postgres:pw@localhost:5432/itsm"}):
            with self.assertRaises(RuntimeError) as ctx:
                create_isolated_test_database(drop_existing=False)
            self.assertIn("SAFETY GUARD", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
