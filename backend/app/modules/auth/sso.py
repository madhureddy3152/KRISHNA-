import logging
from typing import Dict, Any, Optional
from fastapi import HTTPException, status
from jose import jwt, JWTError, jwt as jose_jwt
import urllib.request
import json
from app.core.config import settings

logger = logging.getLogger("scaloz_sso")

_jwks_cache: Optional[Dict[str, Any]] = None

_ASYMMETRIC_ALGORITHMS = {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512"}
_SYMMETRIC_ALGORITHMS = {"HS256", "HS384", "HS512"}


def _allowed_algorithms_set() -> set[str]:
    configured = {
        a.strip().upper()
        for a in (getattr(settings, "SCALOZ_SSO_ALLOWED_ALGORITHMS", "") or "").split(",")
        if a.strip()
    }
    return configured or (_ASYMMETRIC_ALGORITHMS | _SYMMETRIC_ALGORITHMS)


def fetch_jwks(jwks_url: str) -> Dict[str, Any]:
    global _jwks_cache
    if _jwks_cache:
        return _jwks_cache
    if not jwks_url.lower().startswith("https://") and not settings.is_local_dev:
        logger.error("Blocked non-HTTPS JWKS URL in non-development environment.")
        return {}
    try:
        req = urllib.request.Request(jwks_url, headers={"User-Agent": "ITSM-Backend-SSO"})
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))
            _jwks_cache = data
            return data
    except Exception as e:
        logger.error(f"Failed to fetch JWKS from {jwks_url}: {e}")
        return {}


def _extract_product_codes(payload: Dict[str, Any]) -> list[str]:
    """Extract normalized product/app codes from Workspace SSO claims."""
    codes: list[str] = []
    product_claim_keys = (
        "products",
        "authorized_products",
        "product",
        "apps",
        "applications",
        "assigned_products",
        "assignedProducts",
        "selected_products",
        "selectedProducts",
        "tenant_products",
        "tenantProducts",
        "productCode",
        "product_code",
    )
    for key in product_claim_keys:
        raw_val = payload.get(key)
        if not raw_val:
            continue
        if isinstance(raw_val, list):
            for item in raw_val:
                if isinstance(item, dict):
                    if item.get("enabled") is False or item.get("active") is False:
                        continue
                    code = item.get("code") or item.get("productCode") or item.get("name") or item.get("product_code")
                    if code:
                        norm = str(code).split(":")[0].strip().lower()
                        if norm and norm not in codes:
                            codes.append(norm)
                elif item:
                    norm = str(item).split(":")[0].strip().lower()
                    if norm and norm not in codes:
                        codes.append(norm)
        elif isinstance(raw_val, str) and raw_val.strip():
            for part in raw_val.split(","):
                norm = part.split(":")[0].strip().lower()
                if norm and norm not in codes:
                    codes.append(norm)
    return codes


def verify_scaloz_workspace_token(token: str) -> Dict[str, Any]:
    """
    Validates a Scaloz Workspace issued SSO token.
    Enforces signature, algorithm allowlist, issuer, audience, expiration, not-before, and ITSM product authorization.
    Tokens without a valid cryptographic signature are always refused.
    """
    unauthorized_exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired Scaloz Workspace SSO token",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if not token or not isinstance(token, str):
        raise unauthorized_exc

    try:
        token_header = jose_jwt.get_unverified_header(token)
    except Exception as e:
        logger.warning(f"SSO token header parse failed: {e}")
        raise unauthorized_exc

    header_alg = str(token_header.get("alg") or "").strip().upper()
    allowed_algs = _allowed_algorithms_set()
    if not header_alg or header_alg == "NONE" or header_alg not in allowed_algs:
        logger.warning(f"Rejected SSO token with disallowed algorithm: '{header_alg}'")
        raise unauthorized_exc

    key = None
    is_asymmetric_key = False

    # 1. JWKS URL check if configured
    if settings.SCALOZ_SSO_JWKS_URL:
        jwks = fetch_jwks(settings.SCALOZ_SSO_JWKS_URL)
        kid = token_header.get("kid")
        if jwks and "keys" in jwks:
            for k in jwks["keys"]:
                if k.get("kid") == kid:
                    key = k
                    is_asymmetric_key = True
                    break

    # 2. Public Key check if configured
    if not key and settings.SCALOZ_SSO_PUBLIC_KEY:
        key = settings.SCALOZ_SSO_PUBLIC_KEY
        is_asymmetric_key = True

    # 3. Shared Workspace HMAC Secret (strictly independent of ITSM SECRET_KEY)
    if not key:
        raw_sso_secret = getattr(settings, "SCALOZ_SSO_SECRET", None)
        key = str(raw_sso_secret).strip() if raw_sso_secret and str(raw_sso_secret).strip() else None

    if not key:
        logger.error("Workspace SSO verification rejected: no JWKS key, public key, or SCALOZ_SSO_SECRET is configured.")
        raise unauthorized_exc

    if is_asymmetric_key:
        candidate_algs = sorted(allowed_algs & _ASYMMETRIC_ALGORITHMS)
        if header_alg not in candidate_algs:
            logger.warning(f"Rejected asymmetric SSO token with non-asymmetric algorithm: '{header_alg}'")
            raise unauthorized_exc
        verify_algorithms = [header_alg]
    else:
        candidate_algs = sorted(allowed_algs & _SYMMETRIC_ALGORITHMS)
        if header_alg not in candidate_algs:
            logger.warning(f"Rejected HMAC SSO token with non-HMAC algorithm: '{header_alg}'")
            raise unauthorized_exc
        verify_algorithms = [header_alg]

    options = {
        "verify_signature": True,
        "verify_aud": bool(settings.SCALOZ_SSO_AUDIENCE),
        "verify_iss": bool(settings.SCALOZ_SSO_ISSUER),
        "verify_exp": True,
        "verify_nbf": True,
        "verify_iat": True,
    }

    try:
        payload = jwt.decode(
            token,
            key,
            algorithms=verify_algorithms,
            audience=settings.SCALOZ_SSO_AUDIENCE,
            issuer=settings.SCALOZ_SSO_ISSUER,
            options=options,
        )
    except JWTError as e:
        logger.warning(f"Workspace SSO token verification failed: {e}")
        raise unauthorized_exc

    if not payload:
        raise unauthorized_exc

    # Claim extraction
    workspace_user_id = payload.get("workspace_user_id") or payload.get("sub") or payload.get("user_id") or payload.get("id")
    workspace_org_id = payload.get("workspace_organization_id") or payload.get("organization_id") or payload.get("tenant_id")
    raw_email = payload.get("email") or payload.get("username") or (payload.get("sub") if "@" in str(payload.get("sub", "")) else None)
    
    # Normalize email: strip synthetic workspace suffixes (e.g., a@a.in@workspace.scaloz.com -> a@a.in)
    email = str(raw_email).strip() if raw_email else None
    if email and "@workspace.scaloz.com" in email.lower():
        prefix = email.lower().split("@workspace.scaloz.com")[0]
        if "@" in prefix:
            email = prefix

    full_name = payload.get("name") or payload.get("full_name") or payload.get("preferred_username") or email

    if not workspace_user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing workspace_user_id claim",
        )

    # Strict ITSM product entitlement enforcement
    products_list = _extract_product_codes(payload)

    allowed_itsm_codes = {
        "itsm",
        "opsiq",
        "ops-001",
        "ops001",
        "cps-001",
        "cps001",
        "service_desk",
        "servicedesk",
        "helpdesk",
    }
    for cfg_code in (getattr(settings, "SCALOZ_PRODUCT_ID", None), getattr(settings, "WORKSPACE_PRODUCT_CODE", None)):
        if cfg_code:
            norm_cfg = str(cfg_code).strip().lower()
            if norm_cfg and norm_cfg not in ("*", "all"):
                allowed_itsm_codes.add(norm_cfg)

    has_itsm_entitlement = bool(products_list) and any(p in allowed_itsm_codes for p in products_list)
    if not has_itsm_entitlement:
        logger.warning(
            "Rejected SSO token without ITSM product entitlement (extracted products=%s, allowed=%s).",
            products_list,
            sorted(allowed_itsm_codes),
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "NO_ITSM_ACCESS",
                "message": "Your user account does not have access to ITSM for this organization. Please contact your administrator to assign the ITSM product.",
            },
        )

    return {
        "workspace_user_id": str(workspace_user_id),
        "workspace_organization_id": str(workspace_org_id) if workspace_org_id else None,
        "email": email,
        "raw_email": raw_email,
        "full_name": full_name,
        "payload": payload,
    }
