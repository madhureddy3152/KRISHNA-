from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import app.db.base  # Ensures all models (Site, Asset, User, Ticket) are registered with SQLAlchemy first
from app.core.config import settings
from app.modules.auth.api import router as auth_router
from app.modules.organization.api import router as organization_router
from app.modules.user_management.api import router as user_mgmt_router
from app.modules.assignment_group.api import router as assignment_group_router
from app.modules.queue.api import router as queue_router
from app.modules.incident.api import router as incident_router
from app.modules.audit_log.api import router as audit_log_router
from app.modules.knowledge_base.api import router as knowledge_base_router
from app.modules.sla.api import router as sla_router
from app.modules.reports.api import router as reports_router
from app.modules.system_settings.api import router as settings_router
from app.modules.user_management.managers_api import router as managers_router
from app.modules.notification.api import router as notification_router
from app.modules.category.api import router as category_router
from app.modules.admin_config.api import router as admin_config_router
from app.modules.escalation_rules.api import router as escalation_rules_router
from app.modules.routing_engine.api import router as routing_engine_router
from app.modules.incident_form_config.api import router as incident_form_config_router
from app.modules.support_level.api import router as support_level_router
from app.modules.closed_incidents.api import router as closed_incidents_router
from app.modules.customer.api import router as customer_router
from app.modules.platform.api import router as platform_router
from app.modules.contract.api import router as contract_router
from app.modules.problem.api import router as problem_router
from app.modules.problem_sla.api import router as problem_sla_router
from app.modules.integration.api import router as integration_router
import asyncio
from contextlib import asynccontextmanager
import hashlib
import logging
from uuid import uuid4
from sqlalchemy import inspect, text
from app.db.session import SessionLocal, engine
from app.services.escalation_engine import evaluate_escalation_rules, evaluate_sla_warnings_and_breaches
 
logger = logging.getLogger("escalation_scheduler")
 
def _run_escalation_worker(run_warnings: bool = True):
    db = SessionLocal()
    try:
        evaluate_escalation_rules(db)
        try:
            from app.modules.integration.outbound_dispatcher import outbound_dispatcher
            outbound_dispatcher.process_pending_retries(db)
        except Exception as wh_retry_err:
            logger.warning(f"Webhook retry worker error: {wh_retry_err}")
        if run_warnings:
            evaluate_sla_warnings_and_breaches(db)
            try:
                from app.services.notification_engine import notification_engine
                notification_engine.recover_pending_outbox(db)
            except Exception as outbox_err:
                logger.warning(f"Outbox recovery error: {outbox_err}")
    finally:
        db.close()

_escalation_lock = asyncio.Lock()
_background_tasks: set[asyncio.Task] = set()
_ESCALATION_SCHEDULER_LOCK_ID = int.from_bytes(
    hashlib.blake2b(b"itsm:escalation_scheduler_leader", digest_size=8).digest(),
    byteorder="big",
    signed=True,
)


def _run_escalation_worker_locked(run_warnings: bool = True, lock_engine=None) -> bool:
    """
    Run one scheduler tick only when this worker acquires the cross-worker
    PostgreSQL advisory lock, preventing duplicate execution across web/worker processes.
    """
    target_engine = lock_engine or engine
    pg_conn = None
    pg_locked = False
    try:
        if target_engine is not None and getattr(target_engine.dialect, "name", "") == "postgresql":
            pg_conn = target_engine.connect().execution_options(isolation_level="AUTOCOMMIT")
            acquired = bool(
                pg_conn.execute(
                    text("SELECT pg_try_advisory_lock(:lock_id)"),
                    {"lock_id": _ESCALATION_SCHEDULER_LOCK_ID},
                ).scalar()
            )
            if not acquired:
                logger.debug("Skipping escalation scheduler tick; advisory lock held by another worker.")
                return False
            pg_locked = True
        _run_escalation_worker(run_warnings)
        return True
    finally:
        if pg_conn is not None and pg_locked:
            try:
                pg_conn.execute(
                    text("SELECT pg_advisory_unlock(:lock_id)"),
                    {"lock_id": _ESCALATION_SCHEDULER_LOCK_ID},
                )
            except Exception as unlock_err:
                logger.warning("Failed to release scheduler advisory lock: %s", unlock_err)
        if pg_conn is not None:
            try:
                pg_conn.close()
            except Exception as close_err:
                logger.warning("Failed to close scheduler advisory lock connection: %s", close_err)


async def _bg_escalation_scheduler():
    """Background async loop running auto-transfer escalations every 10s and SLA warning checks every 30s."""
    cycle = 0
    while True:
        try:
            await asyncio.sleep(10)
            cycle += 1
            run_warnings = (cycle % 3 == 0)
            if not _escalation_lock.locked():
                async with _escalation_lock:
                    await asyncio.to_thread(_run_escalation_worker_locked, run_warnings)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error in background scheduler: {e}")
 
import time
from starlette.requests import Request
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
 
def check_database_connectivity() -> None:
    """
    Read-only startup database connectivity and schema-version readiness check.
    Schema creation and migrations are owned exclusively by Alembic (`alembic upgrade head`).
    Never executes DDL, migrations, seeding, or data modifications.
    """
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
        if inspect(conn).has_table("alembic_version"):
            rev = conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).scalar()
            logger.info(f"Database connectivity verified (alembic_version={rev}).")
        else:
            logger.warning(
                "Database connected, but 'alembic_version' is absent. "
                "Run Alembic migrations externally before serving production traffic."
            )


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    settings.validate_required_secrets()
    if settings.is_test_runtime:
        logger.info("Test runtime active: skipping startup database connectivity check and background scheduler.")
        yield
        return

    check_database_connectivity()
    if settings.ENABLE_EMBEDDED_SCHEDULER:
        task = asyncio.create_task(_bg_escalation_scheduler())
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    try:
        yield
    finally:
        for bg_task in list(_background_tasks):
            bg_task.cancel()
        if _background_tasks:
            await asyncio.gather(*_background_tasks, return_exceptions=True)
        _background_tasks.clear()


app = FastAPI(
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    lifespan=lifespan,
)
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=settings.trusted_proxy_hosts_list)
 
api_logger = logging.getLogger("api_monitor")
 
@app.middleware("http")
async def add_process_time_and_slow_query_logging(request: Request, call_next):
    start_time = time.perf_counter()
    from app.services.url_service import UrlService
    detected_origin = UrlService.extract_portal_base_url_from_request(request)
    origin_token = UrlService.set_request_portal_base_url(detected_origin)
    try:
        response = await call_next(request)
    finally:
        UrlService.reset_request_portal_base_url(origin_token)
    process_time = time.perf_counter() - start_time
    response.headers["X-Process-Time"] = f"{process_time:.4f}s"
    if process_time > 0.5:
        api_logger.warning(f"[SLOW REQUEST] {request.method} {request.url.path} completed in {process_time:.3f}s (status={response.status_code})")
    return response
 
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

def _build_cors_headers(request: Request) -> dict[str, str]:
    origin = request.headers.get("origin")
    if origin and settings.is_cors_origin_allowed(origin):
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Vary": "Origin",
        }
    return {}


def _internal_server_error_response(error_ref: str, headers: dict[str, str]) -> JSONResponse:
    safe_detail = f"An unexpected error occurred. Reference ID: {error_ref}"
    return JSONResponse(
        status_code=500,
        content={
            "success": False,
            "status": 500,
            "message": "Internal server error",
            "reference_id": error_ref,
            "error": {
                "code": "INTERNAL_ERROR",
                "details": safe_detail,
                "reference_id": error_ref,
            },
            "detail": safe_detail,
            "details": safe_detail,
            "code": "INTERNAL_ERROR",
        },
        headers=headers,
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    headers = _build_cors_headers(request)

    path = request.url.path
    if isinstance(exc.detail, dict):
        if "message" in exc.detail:
            msg = exc.detail["message"]
        elif "detail" in exc.detail:
            msg = exc.detail["detail"]
        elif "details" in exc.detail:
            msg = exc.detail["details"]
        else:
            msg = str(exc.detail)
    elif isinstance(exc.detail, str):
        msg = exc.detail
    else:
        msg = str(exc.detail) if exc.detail else "Bad Request"

    # Specific category endpoint format requested for automated QA tests
    if exc.status_code == 400 and ("/categories" in path or "/category" in path):
        content = {
            "status": 400,
            "error": "Bad Request",
            "message": msg,
            "success": False,
            "detail": msg,
            "details": msg,
            "code": "INVALID_REQUEST",
            "error_details": {
                "code": "INVALID_REQUEST",
                "details": msg
            }
        }
        return JSONResponse(status_code=400, content=content, headers=headers)

    # Standardized 400 Bad Request Response across all endpoints
    if exc.status_code == 400:
        content = {
            "success": False,
            "status": 400,
            "message": "Bad request",
            "error": {
                "code": "INVALID_REQUEST",
                "details": msg
            },
            "detail": msg,
            "details": msg,
            "code": "INVALID_REQUEST"
        }
        return JSONResponse(status_code=400, content=content, headers=headers)

    # Standardized 401 Unauthorized Response
    if exc.status_code == 401:
        details_msg = msg if msg != "Bad Request" else "Authentication token is missing or invalid"
        content = {
            "success": False,
            "status": 401,
            "message": "Unauthorized access",
            "error": {
                "code": "INVALID_TOKEN",
                "details": details_msg
            },
            "detail": details_msg,
            "details": details_msg,
            "code": "INVALID_TOKEN"
        }
        return JSONResponse(status_code=401, content=content, headers=headers)

    # Standardized 404 Not Found Response
    if exc.status_code == 404:
        details_msg = msg if msg != "Bad Request" else "The requested resource was not found"
        content = {
            "success": False,
            "status": 404,
            "message": "Resource not found",
            "error": {
                "code": "NOT_FOUND",
                "details": details_msg
            },
            "detail": details_msg,
            "details": details_msg,
            "code": "NOT_FOUND"
        }
        return JSONResponse(status_code=404, content=content, headers=headers)

    # Standardized 500 Internal Server Error Response (never return raw exception text to clients)
    if exc.status_code == 500:
        error_ref = f"ERR-{uuid4().hex[:12].upper()}"
        logger.error("[%s] HTTP 500 error on %s %s: %s", error_ref, request.method, request.url.path, msg)
        return _internal_server_error_response(error_ref, headers)

    # Standardized 503 Service Unavailable Response
    if exc.status_code == 503:
        details_msg = msg if msg != "Bad Request" else "The service is temporarily down. Please try again later."
        content = {
            "success": False,
            "status": 503,
            "message": "Service temporarily unavailable",
            "error": {
                "code": "SERVICE_UNAVAILABLE",
                "details": details_msg
            },
            "detail": details_msg,
            "details": details_msg,
            "code": "SERVICE_UNAVAILABLE"
        }
        headers["Retry-After"] = "60"
        return JSONResponse(status_code=503, content=content, headers=headers)

    return JSONResponse(
        status_code=exc.status_code,
        content={"success": False, "status": exc.status_code, "error": msg, "message": msg, "detail": msg, "details": msg},
        headers=headers
    )

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    headers = _build_cors_headers(request)

    path = request.url.path
    errors = exc.errors()
    message = "The request contains invalid data or missing required fields."

    if errors:
        err = errors[0]
        loc = err.get("loc", [])
        raw_msg = str(err.get("msg", "")).strip()
        msg = raw_msg.lower()
        err_type = str(err.get("type", "")).lower()
        field_name = str(loc[-1]) if loc else "field"

        clean_raw_msg = raw_msg
        if clean_raw_msg.lower().startswith("value error, "):
            clean_raw_msg = clean_raw_msg[13:].strip()

        if field_name == "resolution_summary":
            message = "Resolution Summary is required."
        elif field_name == "reason" and ("escalat" in path.lower() or "reason" in msg):
            message = "Reason is required."
        elif "/categories" in path or "/category" in path:
            is_sub = any("sub" in str(x).lower() for x in loc) or ("sub" in path.lower())
            entity = "subcategory" if is_sub else "category"
            if "100" in msg or "max_length" in err_type or "too_long" in err_type:
                message = f"{entity} length should be only 100 charectors"
            elif "2" in msg or "min_length" in err_type or "too_short" in err_type:
                message = f"{entity} length should be minimum 2 charectors"
            elif "empty" in msg or "missing" in err_type or "required" in msg:
                message = f"{entity} should cannot be empty"
            else:
                message = raw_msg if raw_msg else f"{entity} is invalid"

            return JSONResponse(
                status_code=400,
                content={
                    "status": 400,
                    "error": "Bad Request",
                    "message": message,
                    "success": False,
                    "detail": message,
                    "details": message,
                    "code": "INVALID_REQUEST",
                    "error_details": {
                        "code": "INVALID_REQUEST",
                        "details": message
                    }
                },
                headers=headers
            )
        else:
            field_display = field_name.replace("_", " ")
            if "empty" in msg or "missing" in err_type or "required" in msg:
                message = f"The {field_display} field is required"
            elif "100" in msg or "max_length" in err_type or "too_long" in err_type:
                message = f"{field_display} length should be only 100 charectors"
            elif "2" in msg or "min_length" in err_type or "too_short" in err_type:
                message = f"{field_display} length should be minimum 2 charectors"
            else:
                message = raw_msg if raw_msg else f"The {field_display} is invalid"

    return JSONResponse(
        status_code=400,
        content={
            "success": False,
            "status": 400,
            "message": "Bad request",
            "error": {
                "code": "INVALID_REQUEST",
                "details": message
            },
            "detail": message,
            "details": message,
            "code": "INVALID_REQUEST"
        },
        headers=headers
    )

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    error_ref = f"ERR-{uuid4().hex[:12].upper()}"
    logger.exception("[%s] Unhandled server error on %s %s: %s", error_ref, request.method, request.url.path, exc)
    headers = _build_cors_headers(request)
    return _internal_server_error_response(error_ref, headers)
 
# Startup and shutdown are managed by the `lifespan` handler above (no schema DDL on worker boot).
 
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.approved_cors_origins,
    allow_origin_regex=settings.approved_cors_origin_regex,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)
 
# Mount all API routers under both /api/v1 (standard) and /api (fallback/legacy) to eliminate 404s
API_PREFIXES = [settings.API_V1_STR, "/api"]
 
for pfx in API_PREFIXES:
    app.include_router(auth_router, prefix=f"{pfx}/auth", tags=["Authentication"])
    app.include_router(organization_router, prefix=f"{pfx}/organizations", tags=["Organizations"])
    app.include_router(customer_router, prefix=f"{pfx}/customers", tags=["Customer Management"])
    app.include_router(platform_router, prefix=f"{pfx}/platform", tags=["Platform Governance"])
    app.include_router(contract_router, prefix=f"{pfx}/contracts", tags=["Contracts & SLA Contracts"])
    app.include_router(user_mgmt_router, prefix=f"{pfx}/users", tags=["Users"])
    app.include_router(managers_router, prefix=f"{pfx}/managers", tags=["Managers & Team Hierarchy"])
    app.include_router(assignment_group_router, prefix=f"{pfx}/assignment-groups", tags=["Assignment Groups"])
    app.include_router(queue_router, prefix=f"{pfx}/queues", tags=["Queue Management"])
    app.include_router(incident_router, prefix=f"{pfx}/incidents", tags=["Incidents"])
    app.include_router(incident_router, prefix=f"{pfx}/tickets", tags=["Tickets"])
    app.include_router(integration_router, prefix=f"{pfx}/integrations", tags=["Integration Platform"])
    app.include_router(problem_router, prefix=f"{pfx}/problems", tags=["Problem Management"])
    app.include_router(problem_sla_router, prefix=f"{pfx}/problem-sla", tags=["Problem SLA Management"])
    app.include_router(audit_log_router, prefix=f"{pfx}/audit-logs", tags=["Audit Logs"])
    app.include_router(knowledge_base_router, prefix=f"{pfx}/knowledge", tags=["Knowledge Base"])
    app.include_router(sla_router, prefix=f"{pfx}/sla", tags=["SLA Management"])
    app.include_router(reports_router, prefix=f"{pfx}/reports", tags=["Reports & Analytics"])
    app.include_router(settings_router, prefix=f"{pfx}/settings", tags=["System Settings"])
    app.include_router(notification_router, prefix=f"{pfx}/notifications", tags=["Notifications"])
    app.include_router(category_router, prefix=f"{pfx}", tags=["Categories & Subcategories"])
    app.include_router(admin_config_router, prefix=f"{pfx}", tags=["Admin System Config"])
    app.include_router(escalation_rules_router, prefix=f"{pfx}", tags=["Escalation Rules"])
    app.include_router(routing_engine_router, prefix=f"{pfx}/routing-rules", tags=["Assignment Routing Rules"])
    app.include_router(incident_form_config_router, prefix=f"{pfx}/incident-form-config", tags=["Incident Form Configuration"])
    app.include_router(support_level_router, prefix=f"{pfx}/support-levels", tags=["Support Level Configuration"])
    app.include_router(closed_incidents_router, prefix=f"{pfx}/closed-incidents", tags=["Closed Incidents"])
 
app.include_router(integration_router, prefix="/integrations", tags=["Integration Platform"])
app.include_router(problem_sla_router, prefix="/problem-sla", tags=["Problem SLA Management"])
 
@app.get("/")
def root():
    return {"message": "Welcome to Enterprise ITSM Platform API"}
 
 