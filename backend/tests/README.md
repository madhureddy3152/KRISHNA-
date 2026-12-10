# ITSM Backend Test Execution Guide (Phase 1 Isolation)

All tests require an explicitly isolated test database (`TEST_DATABASE_URL` or `TEST_POSTGRES_DB`) for PostgreSQL suites and must never target the application database.

## 1. Create / Reset Isolated PostgreSQL Test Database

Run from `backend/`:

```bash
TEST_POSTGRES_DB=itsm_test venv/bin/python tests/_db_isolation.py --create-test-db
# Or to drop and recreate itsm_test:
TEST_POSTGRES_DB=itsm_test venv/bin/python tests/_db_isolation.py --reset-test-db
```

The command validates `TEST_POSTGRES_DB` / `TEST_DATABASE_URL` via `settings.assert_safe_test_database()` before connecting to PostgreSQL.

## 2. Canonical Test Commands

Run from `backend/`:

- **Full `unittest` discovery suite (standard discovery or with explicit `-t .`):**
  ```bash
  TEST_POSTGRES_DB=itsm_test venv/bin/python -m unittest discover -s tests -v
  # or
  TEST_POSTGRES_DB=itsm_test venv/bin/python -m unittest discover -s tests -t . -v
  ```

- **Individual `unittest` module:**
  ```bash
  TEST_POSTGRES_DB=itsm_test venv/bin/python -m unittest tests.test_api_token_rbac_security -v
  # or
  TEST_POSTGRES_DB=itsm_test venv/bin/python -m unittest tests.test_incident_notifications -v
  ```

- **Standalone integration scripts (from `backend/`):**
  ```bash
  TEST_POSTGRES_DB=itsm_test venv/bin/python tests/test_six_bug_fixes.py
  TEST_POSTGRES_DB=itsm_test venv/bin/python tests/test_phase2_outbound_and_templates.py
  TEST_POSTGRES_DB=itsm_test venv/bin/python tests/test_phase3_oauth2_and_hmac.py
  TEST_POSTGRES_DB=itsm_test venv/bin/python tests/test_dynamic_integration_platform.py
  ```
