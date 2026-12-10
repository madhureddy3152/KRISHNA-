"""
Canonical Test Bootstrap & Runtime Database Safety Guards (Phase 1).

MUST be imported before any `app.*` module or SQLAlchemy engine creation.
Guarantees:
1. `ITSM_TESTING=1` and `TESTING=true` are active prior to loading `app.core.config`,
   `app.db.session`, or `app.main`.
2. Class-level SQLAlchemy `Engine` `do_connect` guard blocks ANY SQLAlchemy engine
   (default or newly created `create_engine(...)`) from connecting to the application
   database, while allowing SQLite, `TEST_DATABASE_URL`, and non-application DBs.
3. Direct PostgreSQL driver wrappers (`psycopg2.connect`, `psycopg.connect`,
   `psycopg.Connection.connect`, `psycopg.AsyncConnection.connect`) block direct
   driver connections targeting the application database without altering production
   connection behavior.
"""
from __future__ import annotations

import functools
import os
import shlex
import sys
from typing import Any, Optional, Tuple
from urllib.parse import urlparse

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

# 1. Activate test runtime flags BEFORE any app.* module is imported
os.environ.setdefault("ITSM_TESTING", "1")
os.environ.setdefault("TESTING", "true")

from sqlalchemy import event
from sqlalchemy.engine import Engine

_LOOPBACK_HOSTS = {"", "localhost", "127.0.0.1", "::1", "[::1]"}
_SQLALCHEMY_GUARD_INSTALLED = False
_PSYCOPG2_GUARD_INSTALLED = False
_PSYCOPG_GUARD_INSTALLED = False

_ORIG_PSYCOPG2_CONNECT = None
_ORIG_PSYCOPG_CONNECT = None
_ORIG_PSYCOPG_CONN_CONNECT = None
_ORIG_PSYCOPG_ASYNC_CONNECT = None


def _is_test_runtime_active() -> bool:
    return (
        os.environ.get("ITSM_TESTING", "").strip().lower() in ("1", "true", "yes")
        or os.environ.get("TESTING", "").strip().lower() in ("1", "true", "yes")
    )


def _normalize_host(raw_host: Optional[str]) -> str:
    host = (raw_host or "").strip().lower()
    return "localhost" if host in _LOOPBACK_HOSTS else host


def _parse_dsn_target(dsn: str) -> Tuple[str, int, str, str]:
    s = dsn.strip()
    if "://" in s:
        parsed = urlparse(s)
        host = _normalize_host(parsed.hostname)
        port = int(parsed.port or 5432)
        db_name = (parsed.path or "").lstrip("/").strip()
        user = (parsed.username or "").strip()
        return (host, port, db_name, user)

    parts: dict[str, str] = {}
    for token in shlex.split(s):
        if "=" in token:
            k, v = token.split("=", 1)
            parts[k.strip().lower()] = v.strip()
    raw_host = parts.get("host") or parts.get("hostaddr") or ""
    host = _normalize_host(raw_host)
    port = int(parts.get("port") or 5432)
    db_name = (parts.get("dbname") or parts.get("database") or "").strip()
    user = (parts.get("user") or "").strip()
    return (host, port, db_name, user)


def _extract_pg_target(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Tuple[str, int, str]:
    host = "localhost"
    port = 5432
    db_name = ""
    user = ""

    dsn = kwargs.get("dsn") or kwargs.get("conninfo")
    if dsn is None and args and isinstance(args[0], str):
        dsn = args[0]

    if isinstance(dsn, str) and dsn.strip():
        host, port, db_name, user = _parse_dsn_target(dsn)

    if kwargs.get("host") or kwargs.get("hostaddr"):
        host = _normalize_host(str(kwargs.get("host") or kwargs.get("hostaddr") or ""))
    if kwargs.get("port") is not None:
        port = int(kwargs["port"] or 5432)
    if kwargs.get("dbname") is not None:
        db_name = str(kwargs["dbname"] or "").strip()
    elif kwargs.get("database") is not None:
        db_name = str(kwargs["database"] or "").strip()
    if kwargs.get("user") is not None:
        user = str(kwargs["user"] or "").strip()

    if not db_name and user:
        db_name = user

    return (host, port, db_name)


def _get_app_db_identity() -> Optional[Tuple[str, str, int, str]]:
    try:
        from app.core.config import normalize_database_identity, settings
        return normalize_database_identity(settings.get_database_url())
    except Exception:
        return None


def _matches_application_db(host: str, port: int, db_name: str) -> bool:
    app_id = _get_app_db_identity()
    if not app_id or app_id[0] != "postgresql":
        return False
    _, app_host, app_port, app_db = app_id
    if not app_db or not db_name:
        return False
    return (
        _normalize_host(host) == _normalize_host(app_host)
        and int(port or 5432) == int(app_port or 5432)
        and db_name.strip().lower() == app_db.strip().lower()
    )


def _assert_target_not_application_db(host: str, port: int, db_name: str, source: str) -> None:
    if not _is_test_runtime_active():
        return
    if _matches_application_db(host, port, db_name):
        raise RuntimeError(
            f"SAFETY GUARD ({source}): Test process attempted to connect to the application "
            f"database '{db_name}' ({host}:{port}). Configure and use TEST_DATABASE_URL instead."
        )


def _sqlalchemy_do_connect_guard(dialect: Any, conn_rec: Any, cargs: list[Any], cparams: dict[str, Any]) -> None:
    if not _is_test_runtime_active():
        return
    if getattr(dialect, "name", "") != "postgresql":
        return
    host, port, db_name = _extract_pg_target(tuple(cargs or ()), dict(cparams or {}))
    _assert_target_not_application_db(host, port, db_name, source="SQLAlchemy Engine")


def install_sqlalchemy_engine_guard() -> None:
    """Installs a global class-level SQLAlchemy Engine do_connect listener."""
    global _SQLALCHEMY_GUARD_INSTALLED
    if _SQLALCHEMY_GUARD_INSTALLED:
        return
    if not event.contains(Engine, "do_connect", _sqlalchemy_do_connect_guard):
        event.listen(Engine, "do_connect", _sqlalchemy_do_connect_guard)
    _SQLALCHEMY_GUARD_INSTALLED = True


def install_direct_driver_guards() -> None:
    """
    Wraps psycopg2.connect and psycopg connect methods during test execution
    so direct PostgreSQL driver calls targeting the application database fail before connecting.
    """
    global _PSYCOPG2_GUARD_INSTALLED, _PSYCOPG_GUARD_INSTALLED
    global _ORIG_PSYCOPG2_CONNECT, _ORIG_PSYCOPG_CONNECT, _ORIG_PSYCOPG_CONN_CONNECT, _ORIG_PSYCOPG_ASYNC_CONNECT

    if not _PSYCOPG2_GUARD_INSTALLED:
        try:
            import psycopg2

            _ORIG_PSYCOPG2_CONNECT = psycopg2.connect

            @functools.wraps(_ORIG_PSYCOPG2_CONNECT)
            def _guarded_psycopg2_connect(*args: Any, **kwargs: Any):
                host, port, db_name = _extract_pg_target(args, kwargs)
                _assert_target_not_application_db(host, port, db_name, source="psycopg2.connect")
                return _ORIG_PSYCOPG2_CONNECT(*args, **kwargs)

            psycopg2.connect = _guarded_psycopg2_connect
            _PSYCOPG2_GUARD_INSTALLED = True
        except ImportError:
            pass

    if not _PSYCOPG_GUARD_INSTALLED:
        try:
            import psycopg

            _ORIG_PSYCOPG_CONNECT = psycopg.connect
            _ORIG_PSYCOPG_CONN_CONNECT = psycopg.Connection.connect.__func__
            _ORIG_PSYCOPG_ASYNC_CONNECT = psycopg.AsyncConnection.connect.__func__

            @functools.wraps(_ORIG_PSYCOPG_CONNECT)
            def _guarded_psycopg_connect(conninfo: str = "", *args: Any, **kwargs: Any):
                check_args = (conninfo, *args) if conninfo else args
                host, port, db_name = _extract_pg_target(check_args, kwargs)
                _assert_target_not_application_db(host, port, db_name, source="psycopg.connect")
                return _ORIG_PSYCOPG_CONNECT(conninfo, *args, **kwargs)

            def _guarded_psycopg_cls_connect(cls, conninfo: str = "", *args: Any, **kwargs: Any):
                check_args = (conninfo, *args) if conninfo else args
                host, port, db_name = _extract_pg_target(check_args, kwargs)
                _assert_target_not_application_db(host, port, db_name, source="psycopg.Connection.connect")
                return _ORIG_PSYCOPG_CONN_CONNECT(cls, conninfo, *args, **kwargs)

            async def _guarded_psycopg_async_cls_connect(cls, conninfo: str = "", *args: Any, **kwargs: Any):
                check_args = (conninfo, *args) if conninfo else args
                host, port, db_name = _extract_pg_target(check_args, kwargs)
                _assert_target_not_application_db(host, port, db_name, source="psycopg.AsyncConnection.connect")
                return await _ORIG_PSYCOPG_ASYNC_CONNECT(cls, conninfo, *args, **kwargs)

            psycopg.connect = _guarded_psycopg_connect
            psycopg.Connection.connect = classmethod(_guarded_psycopg_cls_connect)
            psycopg.AsyncConnection.connect = classmethod(_guarded_psycopg_async_cls_connect)
            _PSYCOPG_GUARD_INSTALLED = True
        except ImportError:
            pass


def bootstrap_test_environment() -> None:
    os.environ.setdefault("ITSM_TESTING", "1")
    os.environ.setdefault("TESTING", "true")
    install_sqlalchemy_engine_guard()
    install_direct_driver_guards()


bootstrap_test_environment()
