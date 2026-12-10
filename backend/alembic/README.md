# Alembic Schema Migration & Recovery Guide

## 1. Before Any Migration (Mandatory Backup & Restore Verification)

Never apply schema migrations to a production or staging database without a verified custom-format PostgreSQL backup:

1. **Create a backup using `pg_dump -Fc`:**
   ```bash
   BACKUP_FILE="itsm_pre_migration_$(date -u +%Y%m%dT%H%M%SZ).dump"
   pg_dump -Fc --no-owner --no-acl -h "$POSTGRES_SERVER" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f "$BACKUP_FILE"
   ```
2. **Identify and verify the backup archive before deploying:**
   - Confirm file presence and non-zero size (`ls -lh "$BACKUP_FILE"`).
   - Verify archive table of contents (`pg_restore --list "$BACKUP_FILE" | head -n 40`) and record its SHA-256 checksum (`shasum -a 256 "$BACKUP_FILE"`).
3. **Test restoration into an isolated database:**
   ```bash
   createdb -h localhost -U postgres itsm_restore_verify_test
   pg_restore --no-owner --no-acl --exit-on-error -h localhost -U postgres -d itsm_restore_verify_test "$BACKUP_FILE"
   # Verify row counts & schema before dropping the verification database:
   psql -h localhost -U postgres -d itsm_restore_verify_test -c "SELECT COUNT(*) FROM msp; SELECT COUNT(*) FROM ticket;"
   dropdb -h localhost -U postgres itsm_restore_verify_test
   ```

---

## 2. Fresh Database Installation

```bash
cd backend
python alembic/preflight.py   # Must report FRESH_DB (exit 0)
alembic upgrade head
alembic current               # Must display <head_rev> (head)
```

Creates all 59 ORM tables, deferred foreign keys, custom partial/functional indexes, and the `trg_customer_before_delete` trigger cleanly.

---

## 3. Existing Legacy Database Onboarding (Manual Approval Required)

Preflight (`python alembic/preflight.py`) will **refuse** to proceed (`UNSTAMPED_LEGACY_DB`, exit `2`) if tables already exist without `alembic_version`.

- **Important:** `alembic stamp 0001_baseline_schema` **only records a revision ID in `alembic_version`**—it does **not** inspect, repair, or validate that existing tables, columns, constraints, or triggers match `0001_baseline_schema`.
- **Never stamp a production database merely because tables already exist.** Complete every step below with explicit human approval:
  1. Complete Section 1 (`pg_dump -Fc`, archive check, isolated restore verification).
  2. Perform a complete read-only schema-parity verification comparing the live database tables, columns, constraints, and indexes against `0001_baseline_schema` / ORM `Base.metadata`, and confirm only expected deferred legacy differences remain.
  3. Obtain explicit operator/release approval to onboard the database.
  4. Record the baseline revision manually:
     ```bash
     cd backend
     alembic stamp 0001_baseline_schema
     ```
  5. Verify state and apply reconciliation/forward migrations:
     ```bash
     python alembic/preflight.py   # Must now report MANAGED_DB (exit 0)
     alembic upgrade head
     alembic current
     ```

---

## 4. Recovery & Rollback Procedure

> [!CAUTION]
> **`alembic downgrade base` drops all 59 baseline tables and permanently deletes all data.**
> `alembic downgrade` is **NOT** a production recovery strategy and must **NEVER** be used to recover production data.

If a deployment or migration fails or causes a post-release regression in production:

1. **Stop backend write traffic / containers** so no partial writes occur during restore:
   ```bash
   docker compose stop backend
   ```
2. **Restore the verified pre-migration `pg_dump -Fc` backup** into a clean/recreated target database using `pg_restore` (or target recovery DB followed by verified cutover):
   ```bash
   # Example clean restore from the verified $BACKUP_FILE:
   pg_restore --clean --if-exists --no-owner --no-acl --exit-on-error \
     -h "$POSTGRES_SERVER" -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$BACKUP_FILE"
   ```
3. **Roll back the application Docker image** to the previous known-good release tag / commit and restart containers:
   ```bash
   git checkout <previous-known-good-commit>
   docker compose build backend frontend
   docker compose up -d --force-recreate
   ```
4. **Verify health and Alembic revision (`alembic current` + `GET /`)** before re-opening traffic.

---

## 5. Isolated Test Database Migrations & Pre-Flight

When `ITSM_TESTING=1` (or `--target test` / `-x target=test`), both `alembic/preflight.py` and `alembic/env.py` use the shared `resolve_migration_url()` helper and enforce `settings.assert_safe_test_database()`:

```bash
cd backend
ITSM_TESTING=1 TEST_POSTGRES_DB=itsm_test python alembic/preflight.py --target test
ITSM_TESTING=1 TEST_POSTGRES_DB=itsm_test alembic upgrade head
ITSM_TESTING=1 TEST_POSTGRES_DB=itsm_test alembic check
```

---

## 6. Deployment Workflow

In [.gitlab-ci.yml](file:///Users/nandeeswar/Downloads/ITSM-report_edit/.gitlab-ci.yml), deployment runs strictly in order with `set -euo pipefail`:
1. Build backend image (`docker compose build backend`).
2. Run `python alembic/preflight.py` (never auto-stamps).
3. Run `alembic upgrade head`.
4. Run `alembic current` and verify `(head)`.
5. Only after migration verification succeeds: `docker compose down --remove-orphans` + `docker compose up -d --force-recreate`.
6. Poll backend HTTP health (`/`).
