"""
Shared PostgreSQL Test Database Isolation Harness (Phase 1).

Provides:
- Hard safety guard blocking SQL execution on the application database engine during tests
- Guarded isolated PostgreSQL engine & sessionmaker from TEST_DATABASE_URL (never DATABASE_URL)
- Isolated TestClient(app) context manager overriding get_db, rebinding SessionLocal,
  and blocking production init_db() startup initialization
- Explicit guarded CLI helpers (--create-test-db / --reset-test-db)
"""
from __future__ import annotations

import argparse
import os
import sys
from contextlib import contextmanager
from typing import Dict, Iterator, Optional
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import Session, sessionmaker

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import tests._bootstrap  # noqa: E402, F401 - activate ITSM_TESTING and engine/driver guards before app imports
from tests._bootstrap import bootstrap_test_environment  # noqa: E402

import app.db.base  # noqa: E402, F401 - ensure all ORM models are registered on Base.metadata
from app.core.config import settings  # noqa: E402
from app.db.base_class import Base  # noqa: E402

_APP_DB_GUARD_INSTALLED = False
_TEST_ENGINES: Dict[str, Engine] = {}
_SCHEMA_INITIALIZED_URLS: set[str] = set()


def _blocked_app_db_listener(*_args, **_kwargs) -> None:
    if settings.is_test_runtime:
        raise RuntimeError(
            "SAFETY GUARD: Test code attempted to execute SQL against the application database engine. "
            "Use the isolated TEST_DATABASE_URL session/engine instead."
        )


def install_application_db_guard() -> None:
    """
    Ensures global SQLAlchemy Engine + direct driver guards from tests._bootstrap
    and explicit app.db.session.engine hooks are installed.
    """
    global _APP_DB_GUARD_INSTALLED
    bootstrap_test_environment()
    if _APP_DB_GUARD_INSTALLED:
        return

    from app.db.session import engine as app_engine

    if not event.contains(app_engine, "do_connect", _blocked_app_db_listener):
        event.listen(app_engine, "do_connect", _blocked_app_db_listener)
    if not event.contains(app_engine, "before_cursor_execute", _blocked_app_db_listener):
        event.listen(app_engine, "before_cursor_execute", _blocked_app_db_listener)
    _APP_DB_GUARD_INSTALLED = True


def _blocked_init_db(*_args, **_kwargs) -> None:
    raise AssertionError(
        "SAFETY GUARD: Tests must never execute production app.db.init_db.init_db() startup initialization."
    )


def get_isolated_test_engine(initialize_schema: bool = True) -> Engine:
    """
    Returns an isolated SQLAlchemy Engine bound strictly to TEST_DATABASE_URL.
    Never falls back to the application DATABASE_URL.
    """
    install_application_db_guard()
    test_url = settings.assert_safe_test_database()

    if test_url not in _TEST_ENGINES:
        _TEST_ENGINES[test_url] = create_engine(
            test_url,
            pool_pre_ping=True,
        )

    test_engine = _TEST_ENGINES[test_url]
    if initialize_schema and test_url not in _SCHEMA_INITIALIZED_URLS:
        Base.metadata.create_all(bind=test_engine)
        _SCHEMA_INITIALIZED_URLS.add(test_url)
    return test_engine


def get_isolated_session_factory(initialize_schema: bool = True) -> sessionmaker:
    test_engine = get_isolated_test_engine(initialize_schema=initialize_schema)
    return sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


def create_isolated_test_session(initialize_schema: bool = True) -> Session:
    factory = get_isolated_session_factory(initialize_schema=initialize_schema)
    return factory()


def activate_isolated_session_local(test_case, test_engine: Optional[Engine] = None) -> None:
    """
    Temporarily binds app.db.session.SessionLocal to the isolated test engine for the duration
    of a unittest.TestCase so background tasks/workers stay isolated on TEST_DATABASE_URL.
    """
    import app.db.session as session_mod

    engine = test_engine or get_isolated_test_engine(initialize_schema=True)
    prev_bind = session_mod.SessionLocal.kw.get("bind", session_mod.engine)
    session_mod.SessionLocal.configure(bind=engine)
    test_case.addCleanup(lambda: session_mod.SessionLocal.configure(bind=prev_bind))


@contextmanager
def isolated_app_client_context(
    test_engine: Optional[Engine] = None,
) -> Iterator[tuple[Session, object]]:
    """
    Provides an isolated (db_session, TestClient(app)) pair where:
    - get_db dependency is overridden to use the isolated test DB
    - app.db.session.SessionLocal is temporarily bound to the isolated test engine
      so background tasks/dispatchers cannot write to the application DB
    - app.main.init_db and app.db.init_db.init_db are blocked during TestClient startup
    """
    from fastapi.testclient import TestClient
    import app.main as main_mod
    import app.db.session as session_mod
    import app.db.init_db as init_db_mod
    from app.api.deps import get_db

    engine = test_engine or get_isolated_test_engine(initialize_schema=True)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = TestingSessionLocal()

    def override_get_db():
        req_db = TestingSessionLocal()
        try:
            yield req_db
        finally:
            req_db.close()

    prev_override = main_mod.app.dependency_overrides.get(get_db)
    main_mod.app.dependency_overrides[get_db] = override_get_db
    session_mod.SessionLocal.configure(bind=engine)

    try:
        with patch.object(init_db_mod, "init_db", side_effect=_blocked_init_db):
            with TestClient(main_mod.app) as client:
                yield db, client
    finally:
        db.close()
        session_mod.SessionLocal.configure(bind=session_mod.engine)
        if prev_override is not None:
            main_mod.app.dependency_overrides[get_db] = prev_override
        else:
            main_mod.app.dependency_overrides.pop(get_db, None)


def seed_isolated_rbac_fixtures(db: Session) -> dict:
    """
    Creates minimal self-contained MSP, Customer, Admin, Agent, End User,
    Category/SubCategory, and Integration Templates inside an isolated test DB
    for functional integration tests so they do not depend on pre-populated DB state.
    Returns created IDs for explicit teardown.
    """
    from app.core.security import get_password_hash
    from app.models.category import Category, SubCategory
    from app.models.customer import Customer
    from app.models.msp import MSP
    from app.models.user import User
    from app.modules.integration.templates_seed import seed_integration_templates

    uid = uuid4().hex[:6]
    msp = MSP(
        id=uuid4(),
        name=f"Isolated Test MSP {uid}",
        slug=f"iso-msp-{uid}",
        code=f"ISO_{uid.upper()}",
        domain=f"iso-{uid}.test.local",
        status="active",
        is_active=True,
    )
    db.add(msp)
    db.flush()

    customer = Customer(
        id=uuid4(),
        name=f"Isolated Test Customer {uid}",
        slug=f"iso-cust-{uid}",
        code=f"ICUST_{uid.upper()}",
        domain=f"cust-{uid}.test.local",
        msp_id=msp.id,
        status="active",
        is_active=True,
        is_deleted=False,
    )
    db.add(customer)
    db.flush()

    pw_hash = get_password_hash("TestPass123!")
    admin = User(
        id=uuid4(),
        email=f"iso-admin-{uid}@iso-{uid}.test.local",
        full_name="Isolated MSP Admin",
        hashed_password=pw_hash,
        role="msp_admin",
        msp_id=msp.id,
        customer_id=None,
        is_active=True,
        is_deleted=False,
        activation_status="Active",
        must_change_password=False,
    )
    agent = User(
        id=uuid4(),
        email=f"iso-agent-{uid}@iso-{uid}.test.local",
        full_name="Isolated Agent",
        hashed_password=pw_hash,
        role="agent",
        msp_id=msp.id,
        customer_id=None,
        is_active=True,
        is_deleted=False,
        activation_status="Active",
        must_change_password=False,
    )
    end_user = User(
        id=uuid4(),
        email=f"iso-user-{uid}@cust-{uid}.test.local",
        full_name="Isolated End User",
        hashed_password=pw_hash,
        role="user",
        msp_id=msp.id,
        customer_id=customer.id,
        is_active=True,
        is_deleted=False,
        activation_status="Active",
        must_change_password=False,
    )
    db.add_all([admin, agent, end_user])

    cat_software = Category(
        id=uuid4(),
        name="Software",
        msp_id=msp.id,
        customer_id=None,
        is_active=True,
        is_deleted=False,
    )
    cat_siem = Category(
        id=uuid4(),
        name="Security & SIEM",
        msp_id=msp.id,
        customer_id=None,
        is_active=True,
        is_deleted=False,
    )
    db.add_all([cat_software, cat_siem])
    db.flush()

    sub_app = SubCategory(
        id=uuid4(),
        category_id=cat_software.id,
        name="Application Support",
        msp_id=msp.id,
        customer_id=None,
        is_active=True,
        is_deleted=False,
    )
    sub_sec = SubCategory(
        id=uuid4(),
        category_id=cat_siem.id,
        name="SIEM Alert",
        msp_id=msp.id,
        customer_id=None,
        is_active=True,
        is_deleted=False,
    )
    db.add_all([sub_app, sub_sec])
    seed_integration_templates(db)
    db.commit()

    return {
        "msp": msp,
        "customer": customer,
        "admin": admin,
        "agent": agent,
        "end_user": end_user,
    }


def create_isolated_test_database(drop_existing: bool = False) -> str:
    """
    Explicitly creates (or resets when drop_existing=True) ONLY the validated PostgreSQL
    TEST_DATABASE_URL database and initializes Base.metadata tables inside it.
    Protected by settings.assert_safe_test_database().
    """
    test_url = settings.assert_safe_test_database()
    parsed = make_url(test_url)
    if parsed.get_backend_name() != "postgresql":
        raise RuntimeError(f"Expected PostgreSQL TEST_DATABASE_URL, got '{parsed.get_backend_name()}'.")

    db_name = parsed.database
    assert db_name and '"' not in db_name, "Invalid test database identifier"

    admin_url = parsed.set(database="postgres")
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :db_name"),
                {"db_name": db_name},
            ).scalar()
            if drop_existing and exists:
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :db_name AND pid <> pg_backend_pid()"
                    ),
                    {"db_name": db_name},
                )
                conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
                exists = False
            if not exists:
                conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    finally:
        admin_engine.dispose()

    _SCHEMA_INITIALIZED_URLS.discard(test_url)
    if test_url in _TEST_ENGINES:
        _TEST_ENGINES.pop(test_url).dispose()

    engine = get_isolated_test_engine(initialize_schema=True)
    return str(engine.url)


def reset_isolated_test_database() -> str:
    """Explicit, guarded test database recreation."""
    return create_isolated_test_database(drop_existing=True)


def _main() -> None:
    parser = argparse.ArgumentParser(description="Explicit guarded test database manager.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--create-test-db", action="store_true", help="Create TEST_DATABASE_URL database and schema")
    group.add_argument("--reset-test-db", action="store_true", help="Drop and recreate TEST_DATABASE_URL database")
    args = parser.parse_args()

    if args.create_test_db:
        url = create_isolated_test_database(drop_existing=False)
        print(f"Isolated test database ready: {make_url(url).database}")
    elif args.reset_test_db:
        url = reset_isolated_test_database()
        print(f"Isolated test database reset: {make_url(url).database}")


if __name__ == "__main__":
    _main()
