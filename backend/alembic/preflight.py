"""
Alembic Pre-Flight Database State Validation (Phase 2).

Strictly read-only inspection executed before `alembic upgrade head`.
Distinguishes:
- FRESH_DB            (0 tables, no alembic_version) -> exit 0
- MANAGED_DB          (alembic_version exists with valid revision(s)) -> exit 0
- UNSTAMPED_LEGACY_DB (existing tables, no alembic_version) -> exit 2
- INVALID_REVISION    (empty or unknown revision in alembic_version) -> exit 3
- INSPECTION_FAILED   (connection, URL, or script inspection error) -> exit 4

Never creates, alters, deletes, stamps, or migrates anything.
Never prints database credentials or connection strings.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from typing import Optional

_ALEMBIC_DIR = os.path.abspath(os.path.dirname(__file__))
_BACKEND_DIR = os.path.abspath(os.path.join(_ALEMBIC_DIR, ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine.url import make_url

import app.db.base  # noqa: F401 - register all ORM models on Base.metadata
from app.core.config import settings
from app.db.base_class import Base

_CREDENTIAL_URI_RE = re.compile(r"([a-zA-Z0-9+_-]+://)([^:@/\s]+):([^@/\s]*)@")


def _sanitize_error(msg: str) -> str:
    return _CREDENTIAL_URI_RE.sub(r"\1***:***@", str(msg))


def resolve_migration_url(
    explicit_url: Optional[str] = None,
    target_mode: Optional[str] = None,
) -> str:
    """
    Single shared database URL resolution helper for both `alembic/env.py` and
    `alembic/preflight.py`. Enforces `settings.assert_safe_test_database()` under
    test runtime (`ITSM_TESTING=1` / `TESTING=true` or target='test').
    """
    resolved_explicit = (explicit_url or os.environ.get("ALEMBIC_DATABASE_URL") or "").strip()
    mode = (target_mode or "").strip().lower()

    if settings.is_test_runtime or mode == "test":
        candidate = resolved_explicit if resolved_explicit else None
        return settings.assert_safe_test_database(candidate)

    if resolved_explicit:
        return resolved_explicit
    return settings.get_database_url()


@dataclass(frozen=True)
class PreflightResult:
    state: str
    exit_code: int
    message: str
    database_name: str = ""
    table_count: int = 0
    revisions: tuple[str, ...] = ()
    head_revisions: tuple[str, ...] = ()


def run_preflight(
    explicit_url: Optional[str] = None,
    target_mode: Optional[str] = None,
    alembic_ini_path: Optional[str] = None,
) -> PreflightResult:
    ini_path = alembic_ini_path or os.path.join(_BACKEND_DIR, "alembic.ini")

    try:
        target_url = resolve_migration_url(explicit_url=explicit_url, target_mode=target_mode)
        parsed = make_url(target_url)
        db_label = parsed.database or "<unknown>"
    except Exception as exc:
        return PreflightResult(
            state="INSPECTION_FAILED",
            exit_code=4,
            message=f"INSPECTION_FAILED: Unable to resolve migration database target ({_sanitize_error(str(exc))}).",
        )

    try:
        cfg = Config(ini_path)
        cfg.set_main_option("script_location", _ALEMBIC_DIR)
        script_dir = ScriptDirectory.from_config(cfg)
        known_revisions = {rev.revision for rev in script_dir.walk_revisions()}
        head_revisions = tuple(sorted(script_dir.get_heads()))
    except Exception as exc:
        return PreflightResult(
            state="INSPECTION_FAILED",
            exit_code=4,
            database_name=db_label,
            message=f"INSPECTION_FAILED: Unable to load Alembic script directory ({_sanitize_error(str(exc))}).",
        )

    engine = None
    try:
        engine = create_engine(target_url, pool_pre_ping=False)
        with engine.connect() as conn:
            insp = inspect(conn)
            all_tables = set(insp.get_table_names())
            has_alembic_version = "alembic_version" in all_tables
            non_alembic_tables = all_tables - {"alembic_version"}
            orm_tables = set(Base.metadata.tables.keys())

            if not has_alembic_version:
                if len(non_alembic_tables) == 0:
                    return PreflightResult(
                        state="FRESH_DB",
                        exit_code=0,
                        database_name=db_label,
                        table_count=0,
                        head_revisions=head_revisions,
                        message=(
                            f"FRESH_DB: Database '{db_label}' has 0 tables and no alembic_version. "
                            "Safe to proceed with `alembic upgrade head`."
                        ),
                    )

                missing_orm = sorted(orm_tables - non_alembic_tables)
                return PreflightResult(
                    state="UNSTAMPED_LEGACY_DB",
                    exit_code=2,
                    database_name=db_label,
                    table_count=len(non_alembic_tables),
                    head_revisions=head_revisions,
                    message=(
                        f"UNSTAMPED_LEGACY_DB: Database '{db_label}' already contains {len(non_alembic_tables)} table(s) "
                        f"without an alembic_version table (missing ORM tables: {len(missing_orm)}). "
                        "Refusing automatic migration or automatic stamping.\n"
                        "Required manual onboarding steps:\n"
                        "  1. Take and verify a full backup using `pg_dump -Fc`.\n"
                        "  2. Perform complete schema-parity verification against 0001_baseline_schema.\n"
                        "  3. With explicit human approval, run `alembic stamp 0001_baseline_schema`, "
                        "then execute `alembic upgrade head`."
                    ),
                )

            rows = conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()
            revs = tuple(sorted(str(r[0]).strip() for r in rows if r and r[0] is not None and str(r[0]).strip()))

            if not revs:
                return PreflightResult(
                    state="INVALID_REVISION",
                    exit_code=3,
                    database_name=db_label,
                    table_count=len(non_alembic_tables),
                    head_revisions=head_revisions,
                    message=(
                        f"INVALID_REVISION: alembic_version exists in '{db_label}' but contains no active revision "
                        f"(existing tables: {len(non_alembic_tables)}). Refusing migration."
                    ),
                )

            unknown = [r for r in revs if r not in known_revisions]
            if unknown:
                return PreflightResult(
                    state="INVALID_REVISION",
                    exit_code=3,
                    database_name=db_label,
                    table_count=len(non_alembic_tables),
                    revisions=revs,
                    head_revisions=head_revisions,
                    message=(
                        f"INVALID_REVISION: alembic_version in '{db_label}' contains unknown revision(s) "
                        f"{unknown}. Known revisions: {sorted(known_revisions)}. Refusing migration."
                    ),
                )

            at_head = set(revs) == set(head_revisions)
            status_note = "at head" if at_head else f"pending upgrade to {head_revisions}"
            return PreflightResult(
                state="MANAGED_DB",
                exit_code=0,
                database_name=db_label,
                table_count=len(non_alembic_tables),
                revisions=revs,
                head_revisions=head_revisions,
                message=(
                    f"MANAGED_DB: Database '{db_label}' is managed by Alembic "
                    f"(current={revs}, {status_note}). Safe to proceed."
                ),
            )
    except Exception as exc:
        return PreflightResult(
            state="INSPECTION_FAILED",
            exit_code=4,
            database_name=db_label,
            message=f"INSPECTION_FAILED: Database inspection failed for '{db_label}' ({_sanitize_error(str(exc))}).",
        )
    finally:
        if engine is not None:
            engine.dispose()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Alembic pre-flight database validator.")
    parser.add_argument("--target", default=None, help="Optional target mode (e.g. 'test').")
    args = parser.parse_args(argv)

    result = run_preflight(target_mode=args.target)
    stream = sys.stdout if result.exit_code == 0 else sys.stderr
    print(result.message, file=stream)
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
