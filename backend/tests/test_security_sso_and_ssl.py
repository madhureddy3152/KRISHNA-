import base64
import hashlib
import hmac
import json
import os
import sys
import time
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from jose import jwt

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import os as _os
import sys as _sys

_BACKEND_DIR = _os.path.abspath(_os.path.join(_os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in _sys.path:
    _sys.path.insert(0, _BACKEND_DIR)
import tests._bootstrap  # noqa: E402, F401

from app.core.config import Settings, settings
from app.core.security import create_access_token
from app.modules.auth import sso
from app.modules.integration.mapping_engine import render_template
from app.modules.user_management.repository import GroupManager, GroupMember, UserManagementRepository
from app.services import workspace_provisioning


class TestSSOAndSSLSecurity(unittest.TestCase):
    """Security regression tests for JWT SSO verification, SSL enforcement, ReDoS safety, and repository imports."""

    @classmethod
    def setUpClass(cls):
        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.private_pem = cls.private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        cls.public_pem = cls.private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("utf-8")
        cls.hmac_secret = "unit-test-super-secret-key-32-chars!"

    def _base_claims(self, offset_sec: int = 0) -> dict:
        now = int(time.time()) + offset_sec
        return {
            "workspace_user_id": "ws-user-123",
            "workspace_organization_id": "ws-org-456",
            "email": "alice@example.com",
            "name": "Alice Security",
            "iss": "scaloz-iam",
            "aud": "scaloz-api",
            "iat": now,
            "nbf": now - 10,
            "exp": now + 300,
            "products": ["itsm"],
        }

    def test_valid_hs256_token_passes_verification(self):
        token = jwt.encode(self._base_claims(), self.hmac_secret, algorithm="HS256")
        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "ALLOW_UNVERIFIED_SSO_DEV_FALLBACK", False),
            patch.object(settings, "SCALOZ_SSO_JWKS_URL", None),
            patch.object(settings, "SCALOZ_SSO_PUBLIC_KEY", None),
            patch.object(settings, "SCALOZ_SSO_SECRET", self.hmac_secret),
            patch.object(settings, "SCALOZ_SSO_ISSUER", "scaloz-iam"),
            patch.object(settings, "SCALOZ_SSO_AUDIENCE", "scaloz-api"),
        ):
            res = sso.verify_scaloz_workspace_token(token)
            self.assertEqual(res["workspace_user_id"], "ws-user-123")
            self.assertEqual(res["email"], "alice@example.com")

    def test_valid_rs256_token_passes_verification(self):
        token = jwt.encode(self._base_claims(), self.private_pem, algorithm="RS256")
        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "ALLOW_UNVERIFIED_SSO_DEV_FALLBACK", False),
            patch.object(settings, "SCALOZ_SSO_JWKS_URL", None),
            patch.object(settings, "SCALOZ_SSO_PUBLIC_KEY", self.public_pem),
            patch.object(settings, "SCALOZ_SSO_ISSUER", "scaloz-iam"),
            patch.object(settings, "SCALOZ_SSO_AUDIENCE", "scaloz-api"),
        ):
            res = sso.verify_scaloz_workspace_token(token)
            self.assertEqual(res["workspace_user_id"], "ws-user-123")

    def test_invalid_signature_rejected_in_production_even_with_valid_claims(self):
        forged_token = jwt.encode(self._base_claims(), "wrong-secret", algorithm="HS256")
        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "ALLOW_UNVERIFIED_SSO_DEV_FALLBACK", True),
            patch.object(settings, "SCALOZ_SSO_JWKS_URL", None),
            patch.object(settings, "SCALOZ_SSO_PUBLIC_KEY", None),
            patch.object(settings, "SCALOZ_SSO_SECRET", self.hmac_secret),
            patch.object(settings, "SCALOZ_SSO_ISSUER", "scaloz-iam"),
            patch.object(settings, "SCALOZ_SSO_AUDIENCE", "scaloz-api"),
        ):
            self.assertFalse(settings.allow_insecure_sso_fallback)
            with self.assertRaises(HTTPException) as ctx:
                sso.verify_scaloz_workspace_token(forged_token)
            self.assertEqual(ctx.exception.status_code, 401)

    def test_unverified_sso_fallback_always_rejected_even_in_dev(self):
        forged_token = jwt.encode(self._base_claims(), "wrong-secret", algorithm="HS256")
        with (
            patch.object(settings, "ENVIRONMENT", "development"),
            patch.object(settings, "ALLOW_UNVERIFIED_SSO_DEV_FALLBACK", True),
            patch.object(settings, "SCALOZ_SSO_JWKS_URL", None),
            patch.object(settings, "SCALOZ_SSO_PUBLIC_KEY", None),
            patch.object(settings, "SCALOZ_SSO_SECRET", self.hmac_secret),
        ):
            self.assertFalse(settings.allow_insecure_sso_fallback)
            with self.assertRaises(HTTPException) as forged_ctx:
                sso.verify_scaloz_workspace_token(forged_token)
            self.assertEqual(forged_ctx.exception.status_code, 401)

        with (
            patch.object(settings, "ENVIRONMENT", "development"),
            patch.object(settings, "ALLOW_UNVERIFIED_SSO_DEV_FALLBACK", True),
            patch.object(settings, "SCALOZ_SSO_JWKS_URL", None),
            patch.object(settings, "SCALOZ_SSO_PUBLIC_KEY", None),
            patch.object(settings, "SCALOZ_SSO_SECRET", None),
        ):
            with self.assertRaises(HTTPException) as nokey_ctx:
                sso.verify_scaloz_workspace_token(forged_token)
            self.assertEqual(nokey_ctx.exception.status_code, 401)

    def test_product_entitlement_enforced_strictly(self):
        invalid_claims_sets = [
            {"products": ["hrms"]},
            {},  # Missing product claims completely
            {"role": "admin", "products": ["hrms"]},  # Admin for non-ITSM product must fail
            {"products": ["*"]},  # Wildcard must not grant ITSM access
            {"products": ["time"]},  # Non-ITSM product alias must fail
        ]
        for extra in invalid_claims_sets:
            claims = self._base_claims()
            claims.pop("products", None)
            claims.update(extra)
            token = jwt.encode(claims, self.hmac_secret, algorithm="HS256")
            with (
                patch.object(settings, "ENVIRONMENT", "production"),
                patch.object(settings, "SCALOZ_SSO_JWKS_URL", None),
                patch.object(settings, "SCALOZ_SSO_PUBLIC_KEY", None),
                patch.object(settings, "SCALOZ_SSO_SECRET", self.hmac_secret),
                patch.object(settings, "SCALOZ_SSO_ISSUER", "scaloz-iam"),
                patch.object(settings, "SCALOZ_SSO_AUDIENCE", "scaloz-api"),
            ):
                with self.assertRaises(HTTPException) as exc_ctx:
                    sso.verify_scaloz_workspace_token(token)
                self.assertEqual(exc_ctx.exception.status_code, 403, msg=f"Expected 403 for {extra}")

        # Valid ITSM product via `apps` claim passes
        valid_apps_claims = self._base_claims()
        valid_apps_claims.pop("products", None)
        valid_apps_claims["apps"] = ["itsm"]
        valid_apps_token = jwt.encode(valid_apps_claims, self.hmac_secret, algorithm="HS256")
        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "SCALOZ_SSO_JWKS_URL", None),
            patch.object(settings, "SCALOZ_SSO_PUBLIC_KEY", None),
            patch.object(settings, "SCALOZ_SSO_SECRET", self.hmac_secret),
            patch.object(settings, "SCALOZ_SSO_ISSUER", "scaloz-iam"),
            patch.object(settings, "SCALOZ_SSO_AUDIENCE", "scaloz-api"),
        ):
            verified = sso.verify_scaloz_workspace_token(valid_apps_token)
            self.assertEqual(verified["workspace_user_id"], "ws-user-123")

    def test_expired_nbf_issuer_audience_checks(self):
        base_patches = (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "ALLOW_UNVERIFIED_SSO_DEV_FALLBACK", False),
            patch.object(settings, "SCALOZ_SSO_JWKS_URL", None),
            patch.object(settings, "SCALOZ_SSO_PUBLIC_KEY", None),
            patch.object(settings, "SCALOZ_SSO_SECRET", self.hmac_secret),
            patch.object(settings, "SCALOZ_SSO_ISSUER", "scaloz-iam"),
            patch.object(settings, "SCALOZ_SSO_AUDIENCE", "scaloz-api"),
        )
        with base_patches[0], base_patches[1], base_patches[2], base_patches[3], base_patches[4], base_patches[5], base_patches[6]:
            expired_claims = self._base_claims()
            expired_claims["exp"] = int(time.time()) - 120
            expired_tok = jwt.encode(expired_claims, self.hmac_secret, algorithm="HS256")
            with self.assertRaises(HTTPException):
                sso.verify_scaloz_workspace_token(expired_tok)

            future_nbf = self._base_claims()
            future_nbf["nbf"] = int(time.time()) + 600
            nbf_tok = jwt.encode(future_nbf, self.hmac_secret, algorithm="HS256")
            with self.assertRaises(HTTPException):
                sso.verify_scaloz_workspace_token(nbf_tok)

            wrong_iss = self._base_claims()
            wrong_iss["iss"] = "evil-issuer"
            iss_tok = jwt.encode(wrong_iss, self.hmac_secret, algorithm="HS256")
            with self.assertRaises(HTTPException):
                sso.verify_scaloz_workspace_token(iss_tok)

            wrong_aud = self._base_claims()
            wrong_aud["aud"] = "other-api"
            aud_tok = jwt.encode(wrong_aud, self.hmac_secret, algorithm="HS256")
            with self.assertRaises(HTTPException):
                sso.verify_scaloz_workspace_token(aud_tok)

    def test_alg_none_disallowed_alg_and_key_confusion_rejected(self):
        # Craft unsigned alg=none JWT
        hdr = base64.urlsafe_b64encode(json.dumps({"alg": "none", "typ": "JWT"}).encode()).rstrip(b"=").decode()
        pld = base64.urlsafe_b64encode(json.dumps(self._base_claims()).encode()).rstrip(b"=").decode()
        alg_none_token = f"{hdr}.{pld}."

        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "ALLOW_UNVERIFIED_SSO_DEV_FALLBACK", False),
            patch.object(settings, "SCALOZ_SSO_JWKS_URL", None),
            patch.object(settings, "SCALOZ_SSO_PUBLIC_KEY", None),
            patch.object(settings, "SCALOZ_SSO_SECRET", self.hmac_secret),
        ):
            with self.assertRaises(HTTPException):
                sso.verify_scaloz_workspace_token(alg_none_token)

        # Restrict allowlist to RS256 only and reject HS256
        hs_tok = jwt.encode(self._base_claims(), self.hmac_secret, algorithm="HS256")
        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "SCALOZ_SSO_ALLOWED_ALGORITHMS", "RS256"),
            patch.object(settings, "SCALOZ_SSO_SECRET", self.hmac_secret),
        ):
            with self.assertRaises(HTTPException):
                sso.verify_scaloz_workspace_token(hs_tok)

        # Asymmetric/HMAC confusion attack: SCALOZ_SSO_PUBLIC_KEY set, attacker signs HS256 with public PEM bytes
        confused_hdr = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
        confused_pld = base64.urlsafe_b64encode(json.dumps(self._base_claims()).encode()).rstrip(b"=").decode()
        signing_input = f"{confused_hdr}.{confused_pld}".encode()
        confused_sig = base64.urlsafe_b64encode(
            hmac.new(self.public_pem.encode(), signing_input, hashlib.sha256).digest()
        ).rstrip(b"=").decode()
        confused_tok = f"{confused_hdr}.{confused_pld}.{confused_sig}"
        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "SCALOZ_SSO_JWKS_URL", None),
            patch.object(settings, "SCALOZ_SSO_PUBLIC_KEY", self.public_pem),
        ):
            with self.assertRaises(HTTPException):
                sso.verify_scaloz_workspace_token(confused_tok)

    def test_fetch_jwks_blocks_insecure_http_in_production(self):
        with (
            patch.object(sso, "_jwks_cache", None),
            patch.object(settings, "ENVIRONMENT", "production"),
        ):
            res = sso.fetch_jwks("http://internal.example.com/.well-known/jwks.json")
            self.assertEqual(res, {})

    def test_ssl_verify_enabled_policy(self):
        prod_disabling_attempt = Settings(ENVIRONMENT="production", VERIFY_SSL_CERTIFICATES=False)
        self.assertTrue(prod_disabling_attempt.ssl_verify_enabled)

        prod_default = Settings(ENVIRONMENT="production")
        self.assertTrue(prod_default.ssl_verify_enabled)

        dev_disabled = Settings(ENVIRONMENT="development", VERIFY_SSL_CERTIFICATES=False)
        self.assertFalse(dev_disabled.ssl_verify_enabled)

        local_default = Settings(ENVIRONMENT="local", VERIFY_SSL_CERTIFICATES=True)
        self.assertTrue(local_default.ssl_verify_enabled)

    def test_no_hardcoded_verify_false_in_services(self):
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        targets = [
            os.path.join(repo_root, "app/modules/integration/outbound_dispatcher.py"),
            os.path.join(repo_root, "app/services/workspace_provisioning.py"),
        ]
        for path in targets:
            with open(path, "r", encoding="utf-8") as fh:
                content = fh.read()
            self.assertNotIn("verify=False", content, msg=f"Unexpected hardcoded verify=False in {path}")
            self.assertIn("settings.ssl_verify_enabled", content)

    def test_mapping_engine_template_rendering_and_redos_resistance(self):
        self.assertEqual(
            render_template("Alert {{ user.name|Guest }} on {{ host }}", {"user": {"name": "Bob"}, "host": "db-01"}),
            "Alert Bob on db-01",
        )
        self.assertEqual(render_template("Alert {{ user.name|Guest }}", {}), "Alert Guest")

        # Adversarial unclosed template string must complete in milliseconds without catastrophic backtracking
        adversarial = "{{ " + ("a." * 5000) + ("   " * 2000)
        start = time.monotonic()
        rendered = render_template(adversarial, {})
        elapsed = time.monotonic() - start
        self.assertEqual(rendered, adversarial)
        self.assertLess(elapsed, 0.25)

    def test_user_management_repository_imports(self):
        self.assertIsNotNone(GroupMember)
        self.assertIsNotNone(GroupManager)
        self.assertTrue(hasattr(UserManagementRepository, "create"))

    def test_config_has_no_hardcoded_default_jwt_secrets(self):
        bare_settings = Settings(_env_file=None)
        self.assertIsNone(bare_settings.SECRET_KEY)
        self.assertIsNone(bare_settings.SCALOZ_SSO_SECRET)
        self.assertIsNone(bare_settings.WORKSPACE_JWT_SECRET)

    def test_startup_validation_rejects_missing_empty_and_placeholder_secrets(self):
        missing = Settings(_env_file=None)
        with self.assertRaises(RuntimeError) as ctx:
            missing.validate_required_secrets()
        self.assertIn("SECRET_KEY", str(ctx.exception))

        placeholder = Settings(
            _env_file=None,
            SECRET_KEY="your_secret_key_here",
            SCALOZ_SSO_SECRET="changeme",
            WORKSPACE_JWT_SECRET="   ",
        )
        with self.assertRaises(RuntimeError) as ctx2:
            placeholder.validate_required_secrets()
        msg = str(ctx2.exception)
        self.assertIn("SECRET_KEY", msg)
        self.assertNotIn("your_secret_key_here", msg)
        self.assertNotIn("changeme", msg)

    def test_strict_production_vs_local_deployment_mode_distinction(self):
        # Local loopback workstation config with existing non-prod strings passes without modifying .env
        local_loopback = Settings(
            _env_file=None,
            ENVIRONMENT="production",
            DATABASE_URI="postgresql://postgres:local@localhost:5432/itsm",
            FRONTEND_URL="http://localhost:5173",
            BACKEND_URL="http://localhost:8000",
            SCALOZ_WORKSPACE_URL="http://localhost:8085",
            WORKSPACE_API_URL="http://localhost:8085",
            SECRET_KEY="supersecretkey_please_change_in_production",
            SCALOZ_SSO_SECRET="404E635266556A586E3272357538782F413F4428472B4B6250655368566D5970",
            WORKSPACE_JWT_SECRET="404E635266556A586E3272357538782F413F4428472B4B6250655368566D5970",
        )
        self.assertFalse(local_loopback.is_strict_production_deployment)
        local_loopback.validate_required_secrets()

        # Remote production host with known default secrets MUST fail
        remote_prod = Settings(
            _env_file=None,
            ENVIRONMENT="production",
            FRONTEND_URL="https://itsm.scaloz.com",
            DB_HOST="prod-rds.internal",
            SECRET_KEY="supersecretkey_please_change_in_production",
            SCALOZ_SSO_SECRET="404E635266556A586E3272357538782F413F4428472B4B6250655368566D5970",
            WORKSPACE_JWT_SECRET="404E635266556A586E3272357538782F413F4428472B4B6250655368566D5970",
        )
        self.assertTrue(remote_prod.is_strict_production_deployment)
        with self.assertRaises(RuntimeError) as ctx:
            remote_prod.validate_required_secrets()
        self.assertIn("strict production strength", str(ctx.exception))
        self.assertNotIn("supersecretkey_please_change_in_production", str(ctx.exception))
        self.assertNotIn("404E6352", str(ctx.exception))

        # Explicit DEPLOYMENT_MODE="production" overrides localhost URLs
        explicit_prod = Settings(
            _env_file=None,
            ENVIRONMENT="production",
            DEPLOYMENT_MODE="production",
            FRONTEND_URL="http://localhost:5173",
            SECRET_KEY="short-weak-key",
            SCALOZ_SSO_SECRET="404E635266556A586E3272357538782F413F4428472B4B6250655368566D5970",
            WORKSPACE_JWT_SECRET="another-short-key",
        )
        self.assertTrue(explicit_prod.is_strict_production_deployment)
        with self.assertRaises(RuntimeError):
            explicit_prod.validate_required_secrets()

        # Valid strong independent secrets succeed in strict production
        valid_prod = Settings(
            _env_file=None,
            ENVIRONMENT="production",
            DEPLOYMENT_MODE="production",
            FRONTEND_URL="https://itsm.scaloz.com",
            SECRET_KEY="prod-itsm-session-secret-key-9f8e7d6c5b4a3210",
            SCALOZ_SSO_SECRET="prod-workspace-sso-secret-key-0123456789abcdef",
            WORKSPACE_JWT_SECRET="prod-workspace-sso-secret-key-0123456789abcdef",
        )
        valid_prod.validate_required_secrets()

    def test_itsm_secret_key_independent_and_no_cross_fallback(self):
        # Coupled secrets must be rejected by startup validation
        sentinel_secret = "shared-sentinel-secret-value-for-test-1234567890"
        coupled = Settings(
            _env_file=None,
            DEPLOYMENT_MODE="production",
            SECRET_KEY=sentinel_secret,
            SCALOZ_SSO_SECRET=sentinel_secret,
            WORKSPACE_JWT_SECRET=sentinel_secret,
        )
        with self.assertRaises(RuntimeError) as ctx:
            coupled.validate_required_secrets()
        self.assertIn("independent", str(ctx.exception))
        self.assertNotIn(sentinel_secret, str(ctx.exception))

        # SSO verifier must never accept tokens signed with ITSM SECRET_KEY when SCALOZ_SSO_SECRET is unset
        itsm_only_token = jwt.encode(self._base_claims(), "itsm-only-secret-key-32-characters!", algorithm="HS256")
        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "ALLOW_UNVERIFIED_SSO_DEV_FALLBACK", False),
            patch.object(settings, "SCALOZ_SSO_JWKS_URL", None),
            patch.object(settings, "SCALOZ_SSO_PUBLIC_KEY", None),
            patch.object(settings, "SCALOZ_SSO_SECRET", None),
            patch.object(settings, "SECRET_KEY", "itsm-only-secret-key-32-characters!"),
        ):
            with self.assertRaises(HTTPException) as auth_exc:
                sso.verify_scaloz_workspace_token(itsm_only_token)
            self.assertEqual(auth_exc.exception.status_code, 401)

        # System JWT generator must never fall back to ITSM SECRET_KEY
        with (
            patch.object(settings, "WORKSPACE_SYSTEM_JWT", None),
            patch.object(settings, "WORKSPACE_JWT_SECRET", None),
            patch.object(settings, "SCALOZ_SSO_SECRET", None),
            patch.object(settings, "SECRET_KEY", "itsm-only-secret-key-32-characters!"),
        ):
            with self.assertRaises(RuntimeError) as sys_exc:
                workspace_provisioning.get_system_jwt_token()
            self.assertNotIn("itsm-only-secret-key", str(sys_exc.exception))

        # create_access_token fails loudly when SECRET_KEY is unset
        with patch.object(settings, "SECRET_KEY", None):
            with self.assertRaises(RuntimeError):
                create_access_token("user-1")

    def test_loaded_local_env_preserves_workspace_itsm_sso(self):
        # Loaded local backend/.env must pass startup validation and keep Workspace <-> ITSM JWT flow intact
        settings.validate_required_secrets()
        self.assertNotEqual(settings.SECRET_KEY, settings.SCALOZ_SSO_SECRET)
        self.assertEqual(settings.SCALOZ_SSO_SECRET, settings.WORKSPACE_JWT_SECRET)
        sys_token = workspace_provisioning.get_system_jwt_token()
        verified = sso.verify_scaloz_workspace_token(sys_token)
        self.assertEqual(verified["workspace_user_id"], "system_sync")

    def test_cors_restricts_unapproved_origins_and_ignores_wildcards(self):
        from starlette.requests import Request as StarletteRequest
        import app.main as main_mod

        strict_cors = Settings(
            _env_file=None,
            DEPLOYMENT_MODE="production",
            BACKEND_CORS_ORIGINS=["*", "https://portal.example.com"],
            BACKEND_CORS_ORIGIN_REGEX="https?://.*",
            SECRET_KEY="prod-itsm-session-secret-key-9f8e7d6c5b4a3210",
        )
        self.assertEqual(strict_cors.approved_cors_origins, ["https://portal.example.com"])
        self.assertIsNone(strict_cors.approved_cors_origin_regex)
        self.assertTrue(strict_cors.is_cors_origin_allowed("https://portal.example.com"))
        self.assertFalse(strict_cors.is_cors_origin_allowed("https://evil.example.com"))

        with patch.object(main_mod, "settings", strict_cors):
            evil_req = StarletteRequest({"type": "http", "method": "GET", "path": "/", "headers": [(b"origin", b"https://evil.example.com")]})
            good_req = StarletteRequest({"type": "http", "method": "GET", "path": "/", "headers": [(b"origin", b"https://portal.example.com")]})
            self.assertEqual(main_mod._build_cors_headers(evil_req), {})
            self.assertEqual(
                main_mod._build_cors_headers(good_req).get("Access-Control-Allow-Origin"),
                "https://portal.example.com",
            )

    def test_trusted_proxy_wildcard_rejected_and_compose_blocks_direct_backend(self):
        import asyncio
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

        wildcard_attempt = Settings(_env_file=None, TRUSTED_PROXY_HOSTS="*")
        self.assertEqual(wildcard_attempt.trusted_proxy_hosts_list, ["127.0.0.1", "::1"])
        self.assertNotIn("*", wildcard_attempt.trusted_proxy_hosts_list)

        captured_scope = {}

        async def _dummy_asgi(scope, receive, send):
            captured_scope.update(scope)

        mw = ProxyHeadersMiddleware(_dummy_asgi, trusted_hosts=wildcard_attempt.trusted_proxy_hosts_list)
        untrusted_scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "client": ("198.51.100.42", 44444),
            "scheme": "http",
            "headers": [(b"x-forwarded-for", b"203.0.113.9"), (b"x-forwarded-proto", b"https")],
        }
        async def _noop_io():
            return {"type": "http.request", "body": b""}
        async def _noop_send(_msg):
            return None

        asyncio.run(mw(untrusted_scope, _noop_io, _noop_send))
        self.assertEqual(captured_scope["client"][0], "198.51.100.42")
        self.assertEqual(captured_scope["scheme"], "http")

        compose_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "docker-compose.yml"))
        with open(compose_path, "r", encoding="utf-8") as fh:
            compose_txt = fh.read()
        self.assertNotIn("5000:8000", compose_txt)
        self.assertIn("scheduler:", compose_txt)
        self.assertIn("ENABLE_EMBEDDED_SCHEDULER=false", compose_txt)

    def test_internal_500_errors_return_reference_id_without_raw_exception_text(self):
        import asyncio
        from starlette.requests import Request as StarletteRequest
        from starlette.exceptions import HTTPException as StarletteHTTPException
        import app.main as main_mod

        req = StarletteRequest({"type": "http", "method": "GET", "path": "/api/v1/boom", "headers": []})
        resp = asyncio.run(main_mod.global_exception_handler(req, RuntimeError("SENSITIVE_DB_PASSWORD_OR_TRACE")))
        body = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(resp.status_code, 500)
        self.assertTrue(str(body.get("reference_id", "")).startswith("ERR-"))
        self.assertNotIn("SENSITIVE_DB_PASSWORD_OR_TRACE", resp.body.decode("utf-8"))
        self.assertIn(body["reference_id"], body["detail"])

        http_500_resp = asyncio.run(
            main_mod.http_exception_handler(req, StarletteHTTPException(status_code=500, detail="RAW_INTERNAL_HOST_LEAK"))
        )
        body_500 = json.loads(http_500_resp.body.decode("utf-8"))
        self.assertEqual(http_500_resp.status_code, 500)
        self.assertTrue(str(body_500.get("reference_id", "")).startswith("ERR-"))
        self.assertNotIn("RAW_INTERNAL_HOST_LEAK", http_500_resp.body.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
