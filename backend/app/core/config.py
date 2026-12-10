from pydantic_settings import BaseSettings
from pydantic import field_validator
from typing import Optional, List, Union, Any
from urllib.parse import urlparse
import json
import logging
import os
import re
from sqlalchemy.engine.url import make_url

_config_logger = logging.getLogger("app.core.config")

_PLACEHOLDER_SECRETS = {
    "your_secret_key_here",
    "your-secret-key",
    "your_jwt_secret_here",
    "changeme",
    "change_me",
    "replace_me",
    "replace_with_a_real_secret",
    "secret",
    "none",
    "null",
    "undefined",
}

_KNOWN_WEAK_DEFAULT_SECRETS = {
    "404e635266556a586e3272357538782f413f4428472b4b6250655368566d5970",
    "supersecretkey_please_change_in_production",
}

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
_RESERVED_POSTGRES_DBS = {"postgres", "template0", "template1", "scaloz_super_admin"}


def normalize_database_identity(raw_url: str) -> tuple[str, str, int, str]:
    """
    Normalizes a SQLAlchemy database URL into (backend, host, port, database)
    so driver aliases (psycopg vs psycopg2), loopback spellings, and query flags
    cannot mask an identical database target.
    """
    parsed = make_url(str(raw_url).strip())
    backend = (parsed.get_backend_name() or "").strip().lower()
    raw_host = (parsed.host or "").strip().lower()
    if backend == "sqlite":
        host = "local"
        port = 0
        db_name = (parsed.database or ":memory:").strip()
        return (backend, host, port, db_name)
    host = "localhost" if raw_host in ("", *_LOOPBACK_HOSTS) else raw_host
    port = int(parsed.port or (5432 if backend == "postgresql" else 0))
    db_name = (parsed.database or "").strip()
    return (backend, host, port, db_name)


def _extract_host(raw_value: Optional[str]) -> Optional[str]:
    if not raw_value:
        return None
    val = str(raw_value).strip()
    if not val:
        return None
    if "://" in val:
        parsed = urlparse(val)
        return parsed.hostname.lower() if parsed.hostname else None
    host = val.split("/")[0].split(":")[0].strip().lower()
    return host or None


def _normalize_origin(raw_value: Optional[str]) -> Optional[str]:
    if not raw_value:
        return None
    cleaned = str(raw_value).strip().rstrip("/")
    if not cleaned or cleaned == "*" or "://" not in cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _parse_str_or_list(v: Any) -> List[str]:
    if isinstance(v, list):
        return [str(item).strip() for item in v if item and str(item).strip()]
    if isinstance(v, str):
        v_str = v.strip()
        if not v_str:
            return []
        if v_str.startswith("["):
            try:
                parsed = json.loads(v_str)
                if isinstance(parsed, list):
                    return [str(item).strip() for item in parsed if item and str(item).strip()]
            except Exception:
                cleaned = v_str.strip("[]'\"").replace('"', "").replace("'", "")
                return [i.strip() for i in cleaned.split(",") if i.strip()]
        return [i.strip() for i in v_str.split(",") if i.strip()]
    return []


def _is_placeholder_secret(val: Optional[str]) -> bool:
    if not val or not str(val).strip():
        return True
    return str(val).strip().lower() in _PLACEHOLDER_SECRETS


def _is_known_weak_secret(val: Optional[str]) -> bool:
    if not val or not str(val).strip():
        return True
    cleaned = str(val).strip()
    return cleaned.lower() in _PLACEHOLDER_SECRETS or cleaned.lower() in _KNOWN_WEAK_DEFAULT_SECRETS or len(cleaned) < 32


class Settings(BaseSettings):
    PROJECT_NAME: str = "Enterprise ITSM Platform"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "production"
    DEPLOYMENT_MODE: Optional[str] = None
    TESTING: bool = False
    ALLOW_UNVERIFIED_SSO_DEV_FALLBACK: bool = False
    VERIFY_SSL_CERTIFICATES: bool = True
    SCALOZ_SSO_ALLOWED_ALGORITHMS: str = "RS256,RS384,RS512,ES256,ES384,HS256,HS384,HS512"
    BACKEND_CORS_ORIGINS: Union[List[str], str] = []
    BACKEND_CORS_ORIGIN_REGEX: Optional[str] = None
    TRUSTED_PROXY_HOSTS: Union[List[str], str] = ["127.0.0.1", "::1"]
    ENABLE_EMBEDDED_SCHEDULER: bool = False

    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Any) -> List[str]:
        origins: List[str] = []
        for item in _parse_str_or_list(v):
            if item == "*":
                _config_logger.warning("Ignoring wildcard '*' in BACKEND_CORS_ORIGINS.")
                continue
            normalized = _normalize_origin(item)
            if normalized:
                if normalized not in origins:
                    origins.append(normalized)
            elif item not in origins:
                origins.append(item.rstrip("/"))
        return origins

    @field_validator("TRUSTED_PROXY_HOSTS", mode="before")
    @classmethod
    def assemble_trusted_proxy_hosts(cls, v: Any) -> List[str]:
        hosts = [h for h in _parse_str_or_list(v) if h != "*"]
        if any(h == "*" for h in _parse_str_or_list(v)):
            _config_logger.warning("Ignoring wildcard '*' in TRUSTED_PROXY_HOSTS.")
        return hosts or ["127.0.0.1", "::1"]
    
    # Database Configuration (Environment Driven)
    DB_HOST: Optional[str] = None
    DB_PORT: int = 5432
    DB_USER: Optional[str] = None
    DB_PASSWORD: Optional[str] = None
    DB_NAME: Optional[str] = None
    DB_SSL: Optional[str] = None
    DATABASE_URI: Optional[str] = None
    POSTGRES_SERVER: Optional[str] = "localhost"
    POSTGRES_USER: Optional[str] = "postgres"
    POSTGRES_PASSWORD: Optional[str] = None
    POSTGRES_DB: Optional[str] = "itsm"

    # Dedicated Isolated Test Database Configuration (no fallback to application DATABASE_URL)
    TEST_DATABASE_URL: Optional[str] = None
    TEST_POSTGRES_SERVER: Optional[str] = None
    TEST_POSTGRES_PORT: int = 5432
    TEST_POSTGRES_USER: Optional[str] = None
    TEST_POSTGRES_PASSWORD: Optional[str] = None
    TEST_POSTGRES_DB: Optional[str] = None

    # Database Connection Pool Settings
    DB_POOL_SIZE: int = 20
    DB_MAX_OVERFLOW: int = 30
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800

    # Security & Scaloz Workspace SSO (Environment Driven - no hardcoded secret fallbacks)
    SECRET_KEY: Optional[str] = None
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7 # 7 days
    DEFAULT_TEMP_PASSWORD: str = "DYNAMIC"

    # Scaloz Workspace SSO Configuration
    SCALOZ_WORKSPACE_URL: Optional[str] = None
    SCALOZ_SSO_SECRET: Optional[str] = None
    SCALOZ_SSO_ISSUER: str = "scaloz-iam"
    SCALOZ_SSO_AUDIENCE: str = "scaloz-api"
    SCALOZ_SSO_JWKS_URL: Optional[str] = None
    SCALOZ_SSO_PUBLIC_KEY: Optional[str] = None
    SCALOZ_PRODUCT_ID: Optional[str] = "itsm"

    # Scaloz Workspace Reverse Provisioning Configuration
    WORKSPACE_API_URL: Optional[str] = None
    WORKSPACE_SYSTEM_JWT: Optional[str] = None
    WORKSPACE_JWT_SECRET: Optional[str] = None
    WORKSPACE_TENANT_CODE: Optional[str] = ""
    WORKSPACE_JWT_ALGORITHM: str = "HS256"
    WORKSPACE_PRODUCT_CODE: str = "itsm"
    SUPER_ADMIN_DB_NAME: str = "scaloz_super_admin"
    WORKSPACE_SSO_ISSUER: str = "scaloz-iam"
    WORKSPACE_SSO_AUDIENCE: str = "scaloz-api"

    # Scaloz Workspace / Super Admin Dedicated Database Configuration
    SUPER_ADMIN_DB_HOST: Optional[str] = None
    SUPER_ADMIN_DB_PORT: int = 5432
    SUPER_ADMIN_DB_USER: Optional[str] = None
    SUPER_ADMIN_DB_PASSWORD: Optional[str] = None
    SUPER_ADMIN_DB_DATABASE: Optional[str] = None
    SUPER_ADMIN_DB_SSL: Optional[str] = None

    # SMTP Email Configuration (Environment Driven)
    SMTP_HOST: Optional[str] = None
    SMTP_PORT: int = 587
    SMTP_USER: Optional[str] = None
    SMTP_PASSWORD: Optional[str] = None
    SMTP_PASS: Optional[str] = None
    SMTP_FROM: Optional[str] = None
    EMAILS_FROM_EMAIL: Optional[str] = None
    EMAILS_FROM_NAME: str = "Enterprise ITSM Service Desk"
    
    # Portal, Backend & Webhook URLs (Environment Driven)
    FRONTEND_URL: Optional[str] = None
    PORTAL_URL: Optional[str] = None
    BACKEND_URL: Optional[str] = None
    API_URL: Optional[str] = None

    # Multi-Tenant URL Architecture
    # Base domain for wildcard subdomain routing e.g. "opsiq.scaloz.com"
    # xevyte.opsiq.scaloz.com → MSP slug = "xevyte"
    OPSIQ_BASE_DOMAIN: str = "opsiq.scaloz.com"

    # MSP Organization & Admin Seeding (Environment Driven)
    MSP_NAME: str = "MSP Service Provider"
    MSP_CODE: str = "MSP"
    MSP_DOMAIN: str = "example.com"
    MSP_SLUG: Optional[str] = None  # auto-derived from MSP_CODE.lower() if not set
    ADMIN_EMAIL: Optional[str] = None
    ADMIN_PASSWORD: Optional[str] = None
    ADMIN_NAME: Optional[str] = None

    # Super Admin (Platform-level) Seeding
    SUPER_ADMIN_EMAIL: Optional[str] = None
    SUPER_ADMIN_PASSWORD: Optional[str] = None
    SUPER_ADMIN_NAME: str = "Platform Super Admin"
    
    class Config:
        env_file = (".env", "backend/.env")
        extra = "ignore"
        
    def get_database_url(self) -> str:
        if self.DATABASE_URI:
            return self.DATABASE_URI
        
        user = self.DB_USER or self.POSTGRES_USER or "postgres"
        password = self.DB_PASSWORD or self.POSTGRES_PASSWORD or ""
        host = self.DB_HOST or self.POSTGRES_SERVER or "db"
        port = self.DB_PORT or 5432
        db_name = self.DB_NAME or self.POSTGRES_DB or "postgres"
        
        ssl_param = "?sslmode=require" if (self.DB_SSL and self.DB_SSL.lower() in ("true", "require", "1")) else ""
        return f"postgresql+psycopg2://{user}:{password}@{host}:{port}/{db_name}{ssl_param}"

    @property
    def is_test_runtime(self) -> bool:
        return (
            bool(self.TESTING)
            or os.environ.get("TESTING", "").strip().lower() in ("1", "true", "yes")
            or os.environ.get("ITSM_TESTING", "").strip().lower() in ("1", "true", "yes")
        )

    def get_test_database_url(self) -> str:
        """
        Resolves the dedicated isolated test database URL strictly from TEST_DATABASE_URL
        or TEST_POSTGRES_DB. Never falls back to DATABASE_URI, POSTGRES_DB, or get_database_url().
        """
        env_url = os.environ.get("TEST_DATABASE_URL", "").strip()
        if env_url:
            return env_url
        if self.TEST_DATABASE_URL and self.TEST_DATABASE_URL.strip():
            return self.TEST_DATABASE_URL.strip()

        test_db = (os.environ.get("TEST_POSTGRES_DB") or self.TEST_POSTGRES_DB or "").strip()
        if test_db:
            user = (os.environ.get("TEST_POSTGRES_USER") or self.TEST_POSTGRES_USER or self.DB_USER or self.POSTGRES_USER or "postgres").strip()
            password = os.environ.get("TEST_POSTGRES_PASSWORD")
            if password is None:
                password = self.TEST_POSTGRES_PASSWORD if self.TEST_POSTGRES_PASSWORD is not None else (self.DB_PASSWORD or self.POSTGRES_PASSWORD or "")
            host = (os.environ.get("TEST_POSTGRES_SERVER") or self.TEST_POSTGRES_SERVER or self.DB_HOST or self.POSTGRES_SERVER or "localhost").strip()
            port = int(os.environ.get("TEST_POSTGRES_PORT") or self.TEST_POSTGRES_PORT or 5432)
            return f"postgresql+psycopg2://{user}:{password}@{host}:{port}/{test_db}"

        raise RuntimeError(
            "TEST_DATABASE_URL (or TEST_POSTGRES_DB) must be explicitly configured for isolated PostgreSQL tests. "
            "Falling back to the application DATABASE_URL is forbidden."
        )

    def assert_safe_test_database(self, candidate_url: Optional[str] = None) -> str:
        """
        Strict safety guard that rejects running tests against strict production deployments,
        the configured application database, or reserved non-test PostgreSQL databases.
        """
        if self.is_strict_production_deployment:
            raise RuntimeError(
                "SAFETY GUARD: Refusing to run database tests when strict production deployment mode is active."
            )

        target_url = (candidate_url if candidate_url is not None else self.get_test_database_url()).strip()
        if not target_url:
            raise RuntimeError("SAFETY GUARD: Test database URL cannot be empty.")

        target_id = normalize_database_identity(target_url)
        app_id = normalize_database_identity(self.get_database_url())

        if target_id == app_id:
            raise RuntimeError(
                "SAFETY GUARD: Test database matches the configured application database. "
                "Refusing to execute tests against application data."
            )

        if target_id[0] == "postgresql":
            db_name = target_id[3]
            if not db_name:
                raise RuntimeError("SAFETY GUARD: PostgreSQL test database URL must include a database name.")
            if db_name.lower() in _RESERVED_POSTGRES_DBS:
                raise RuntimeError(f"SAFETY GUARD: Refusing reserved PostgreSQL database '{db_name}' for tests.")
            if target_id[:3] == app_id[:3] and db_name.lower() == app_id[3].lower():
                raise RuntimeError(
                    "SAFETY GUARD: Test database name matches the application database name on the same host."
                )
            if "test" not in db_name.lower():
                raise RuntimeError(
                    f"SAFETY GUARD: PostgreSQL test database '{db_name}' must explicitly include 'test' in its name (e.g. 'itsm_test')."
                )

        return target_url

    @property
    def portal_base_url(self) -> str:
        return (self.FRONTEND_URL or self.PORTAL_URL or "").rstrip("/")

    def get_effective_portal_url(self) -> str:
        return self.portal_base_url

    @property
    def effective_backend_url(self) -> str:
        # If BACKEND_URL or API_URL is explicitly set to a non-localhost URL, use it
        if self.BACKEND_URL and not self.BACKEND_URL.startswith("http://localhost") and not self.BACKEND_URL.startswith("http://127.0.0.1"):
            return self.BACKEND_URL.rstrip("/")
        if self.API_URL and not self.API_URL.startswith("http://localhost") and not self.API_URL.startswith("http://127.0.0.1"):
            return self.API_URL.rstrip("/")
        if self.PORTAL_URL and not self.PORTAL_URL.startswith("http://localhost") and not self.PORTAL_URL.startswith("http://127.0.0.1"):
            return self.PORTAL_URL.rstrip("/")
        if self.FRONTEND_URL and not self.FRONTEND_URL.startswith("http://localhost") and not self.FRONTEND_URL.startswith("http://127.0.0.1"):
            return self.FRONTEND_URL.rstrip("/")
        
        return (self.BACKEND_URL or self.API_URL or self.PORTAL_URL or self.FRONTEND_URL or "http://localhost:8000").rstrip("/")

    @property
    def effective_smtp_password(self) -> Optional[str]:
        return self.SMTP_PASSWORD or self.SMTP_PASS

    @property
    def effective_from_email(self) -> str:
        return self.EMAILS_FROM_EMAIL or self.SMTP_FROM or self.SMTP_USER or ""

    @property
    def is_local_dev(self) -> bool:
        return (self.ENVIRONMENT or "production").strip().lower() in ("development", "local", "dev")

    @property
    def allow_insecure_sso_fallback(self) -> bool:
        if self.ALLOW_UNVERIFIED_SSO_DEV_FALLBACK:
            _config_logger.warning(
                "ALLOW_UNVERIFIED_SSO_DEV_FALLBACK is disabled; unverified SSO tokens are always rejected."
            )
        return False

    @property
    def approved_cors_origins(self) -> List[str]:
        explicit = [o for o in (_normalize_origin(x) or x for x in (self.BACKEND_CORS_ORIGINS or [])) if o and o != "*"]
        if explicit:
            return list(dict.fromkeys(explicit))
        derived: List[str] = []
        for candidate in (self.FRONTEND_URL, self.PORTAL_URL):
            norm = _normalize_origin(candidate)
            if norm and norm not in derived:
                derived.append(norm)
        if not self.is_strict_production_deployment:
            for dev_origin in (
                "http://localhost:3000",
                "http://127.0.0.1:3000",
                "http://localhost:5173",
                "http://127.0.0.1:5173",
            ):
                if dev_origin not in derived:
                    derived.append(dev_origin)
        return derived

    @property
    def approved_cors_origin_regex(self) -> Optional[str]:
        raw_regex = (self.BACKEND_CORS_ORIGIN_REGEX or "").strip()
        if raw_regex:
            if raw_regex in (".*", ".+", "^.*$", "https?://.*", "^https?://.*$"):
                _config_logger.warning("Ignoring unsafe wildcard BACKEND_CORS_ORIGIN_REGEX.")
                return None
            return raw_regex
        if self.BACKEND_CORS_ORIGINS:
            return None
        base_domain = (self.OPSIQ_BASE_DOMAIN or "").strip().lower().lstrip("*.")
        if base_domain and "." in base_domain and "://" not in base_domain:
            return rf"^https://([a-z0-9-]+\.)?{re.escape(base_domain)}$"
        return None

    def is_cors_origin_allowed(self, origin: Optional[str]) -> bool:
        normalized = _normalize_origin(origin)
        if not normalized:
            return False
        if normalized in self.approved_cors_origins:
            return True
        origin_regex = self.approved_cors_origin_regex
        if origin_regex:
            try:
                return bool(re.fullmatch(origin_regex, normalized, flags=re.IGNORECASE))
            except re.error:
                return False
        return False

    @property
    def trusted_proxy_hosts_list(self) -> List[str]:
        hosts = [str(h).strip() for h in (self.TRUSTED_PROXY_HOSTS or []) if str(h).strip() and str(h).strip() != "*"]
        return hosts or ["127.0.0.1", "::1"]

    @property
    def ssl_verify_enabled(self) -> bool:
        # Enforce strict certificate verification in production; allow disabling only in explicit local dev mode
        if self.VERIFY_SSL_CERTIFICATES is False and self.is_local_dev:
            return False
        return True

    @property
    def is_strict_production_deployment(self) -> bool:
        """
        Determines whether strict production secret enforcement applies without relying solely on ENVIRONMENT.
        Explicit DEPLOYMENT_MODE takes precedence. When DEPLOYMENT_MODE is unset and ENVIRONMENT is not local dev,
        local workstation loopback setups (all configured URLs & DB host explicitly loopback) are distinguished from
        production/container/remote deployments.
        """
        mode = (self.DEPLOYMENT_MODE or "").strip().lower()
        if mode in ("production", "prod", "staging", "live"):
            return True
        if mode in ("local", "dev", "development", "test", "testing"):
            return False
        if self.is_local_dev:
            return False

        configured_urls = [
            url for url in (
                self.FRONTEND_URL,
                self.PORTAL_URL,
                self.BACKEND_URL,
                self.API_URL,
                self.SCALOZ_WORKSPACE_URL,
                self.WORKSPACE_API_URL,
                self.SCALOZ_SSO_JWKS_URL,
            )
            if url and str(url).strip()
        ]
        if not configured_urls:
            return True

        url_hosts = [_extract_host(u) for u in configured_urls]
        if any(h not in _LOOPBACK_HOSTS for h in url_hosts):
            return True

        db_hosts = [
            _extract_host(v)
            for v in (
                self.DATABASE_URI,
                self.DB_HOST,
                self.POSTGRES_SERVER,
                self.SUPER_ADMIN_DB_HOST,
            )
            if v and str(v).strip()
        ]
        if any(h not in _LOOPBACK_HOSTS for h in db_hosts):
            return True

        return False

    def validate_required_secrets(self) -> None:
        """
        Validates mandatory JWT secrets at startup without logging any secret values.
        Always rejects missing, empty, placeholder, and coupled ITSM/Workspace secrets.
        Enforces strong cryptographic secrets in strict production deployments.
        """
        errors: List[str] = []
        strict_prod = self.is_strict_production_deployment

        secret_key = (self.SECRET_KEY or "").strip()
        sso_secret = (self.SCALOZ_SSO_SECRET or "").strip()
        ws_jwt_secret = (self.WORKSPACE_JWT_SECRET or "").strip()
        has_sso_asymmetric = bool(
            (self.SCALOZ_SSO_JWKS_URL and self.SCALOZ_SSO_JWKS_URL.strip())
            or (self.SCALOZ_SSO_PUBLIC_KEY and self.SCALOZ_SSO_PUBLIC_KEY.strip())
        )
        has_ws_integration = bool(
            (self.SCALOZ_WORKSPACE_URL and self.SCALOZ_WORKSPACE_URL.strip())
            or (self.WORKSPACE_API_URL and self.WORKSPACE_API_URL.strip())
            or has_sso_asymmetric
            or sso_secret
            or ws_jwt_secret
        )

        # 1. ITSM internal session secret
        if _is_placeholder_secret(secret_key):
            errors.append("SECRET_KEY is missing, empty, or set to an example placeholder.")
        elif strict_prod and _is_known_weak_secret(secret_key):
            errors.append("SECRET_KEY fails strict production strength requirements (known default/weak or <32 chars).")
        elif _is_known_weak_secret(secret_key):
            _config_logger.warning("Local startup using non-production SECRET_KEY; rotate before production deployment.")

        # 2. Keep ITSM SECRET_KEY independent from Workspace JWT secrets
        if secret_key and sso_secret and secret_key == sso_secret:
            errors.append("SECRET_KEY must be independent from SCALOZ_SSO_SECRET.")
        if secret_key and ws_jwt_secret and secret_key == ws_jwt_secret:
            errors.append("SECRET_KEY must be independent from WORKSPACE_JWT_SECRET.")

        # 3. Workspace SSO verification secret / key material
        if strict_prod or has_ws_integration:
            if not has_sso_asymmetric:
                if _is_placeholder_secret(sso_secret):
                    errors.append(
                        "Workspace SSO verification secret is missing or placeholder (set SCALOZ_SSO_SECRET, SCALOZ_SSO_PUBLIC_KEY, or SCALOZ_SSO_JWKS_URL)."
                    )
                elif strict_prod and _is_known_weak_secret(sso_secret):
                    errors.append("SCALOZ_SSO_SECRET fails strict production strength requirements (known default/weak or <32 chars).")
                elif _is_known_weak_secret(sso_secret):
                    _config_logger.warning("Local startup using non-production SCALOZ_SSO_SECRET; rotate before production deployment.")
            elif sso_secret and _is_placeholder_secret(sso_secret):
                errors.append("SCALOZ_SSO_SECRET is set to an invalid placeholder value.")

        # 4. Workspace system JWT signing secret
        has_static_ws_jwt = bool(self.WORKSPACE_SYSTEM_JWT and self.WORKSPACE_SYSTEM_JWT.strip())
        if (strict_prod or (self.WORKSPACE_API_URL and self.WORKSPACE_API_URL.strip()) or (self.SCALOZ_WORKSPACE_URL and self.SCALOZ_WORKSPACE_URL.strip())) and not has_static_ws_jwt:
            if _is_placeholder_secret(ws_jwt_secret):
                errors.append("WORKSPACE_JWT_SECRET is missing, empty, or set to an example placeholder.")
            elif strict_prod and _is_known_weak_secret(ws_jwt_secret):
                errors.append("WORKSPACE_JWT_SECRET fails strict production strength requirements (known default/weak or <32 chars).")
            elif _is_known_weak_secret(ws_jwt_secret):
                _config_logger.warning("Local startup using non-production WORKSPACE_JWT_SECRET; rotate before production deployment.")

        if errors:
            raise RuntimeError("Startup security configuration error: " + " | ".join(errors))

settings = Settings()
