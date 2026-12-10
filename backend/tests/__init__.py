"""
Test package initializer.
Delegates immediately to `tests._bootstrap` so `ITSM_TESTING=1`, SQLAlchemy Engine
guards, and direct PostgreSQL driver guards activate before any `app.*` import.
"""
import tests._bootstrap  # noqa: F401
