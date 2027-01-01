"""Internship Signal API.

Run from the repository root with `PYTHONPATH=.:backend`:
uvicorn app.main:app --reload --port 8000
"""

import json
import logging
import os
from contextlib import asynccontextmanager
from json import JSONDecodeError
from urllib.parse import unquote

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import SQLAlchemyError

from . import config, store
from .ask import ask
from .hosted.analytics.admin import router as admin_router
from .hosted.analytics.housekeeping import Housekeeper
from .hosted.analytics.ingest import router as activity_router
from .hosted.router import router as hosted_router
from .hosted.services import HostedServices
from .hosted.settings import running_on_railway, validate_web_settings
from .ingest import process_csv
from .profile import load_profile

logger = logging.getLogger(__name__)


def legacy_api_enabled() -> bool:
    """Whether to serve the legacy local CSV-analysis API.

    Off unless ``LEGACY_API_ENABLED`` is explicitly true: those routes are
    unauthenticated and keep every dataset in process memory, so a hosted
    deployment that never sets the variable never exposes them. An
    unrecognized value stops startup instead of guessing.
    """

    raw = os.getenv("LEGACY_API_ENABLED")
    if raw is None or not raw.strip():
        return False
    normalized = raw.strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError("LEGACY_API_ENABLED must be true or false")


# Uvicorn's access log records the request target: path and query string. A
# hosted authentication URL (or DELETE /api/me) could carry a token or an
# email address in either part, including in extra path segments of a
# malformed or rejected request. For those targets the whole request target is
# replaced by a fixed, server-owned route label before any handler formats the
# record; nothing the client sent is echoed. Method, status and the rest of the
# record are untouched, and the request itself is never modified.
ACCESS_LOGGER_NAME = "uvicorn.access"
REDACTED_AUTH_PATH_PREFIX = "/api/auth"
REDACTED_ACCOUNT_PATH = "/api/me"
UNMATCHED_AUTH_LABEL = "/api/auth/:unmatched"
UNMATCHED_ACCOUNT_LABEL = "/api/me/:unmatched"
AUTH_ROUTE_LABELS = {
    f"{REDACTED_AUTH_PATH_PREFIX}/{name}": f"{REDACTED_AUTH_PATH_PREFIX}/{name}"
    for name in (
        "signup",
        "login",
        "logout",
        "forgot-password",
        "reset-password",
        "resend-verification",
        "verify-email",
    )
}


AUTH_SEGMENTS = ("api", "auth")
ACCOUNT_SEGMENTS = ("api", "me")


def _decoded_path(path: str) -> str:
    """Decoded, case-folded path *before* any dot-segment collapse."""

    decoded = path
    for _ in range(3):  # bounded: nested percent-encoding still classifies
        decoded = unquote(decoded)
    return decoded.replace("\\", "/").casefold()


def _collapse(decoded: str) -> tuple[str, bool, bool]:
    """Collapse repeated slashes and dot segments of a decoded path.

    Returns the normalized path and whether the segment stack ever entered
    ``/api/auth`` or ``/api/me`` on the way (a target can pass through a
    protected prefix and leave it with ``..``). Used only to classify, never
    logged.
    """

    segments: list[str] = []
    entered_auth = entered_account = False
    for segment in decoded.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if segments:
                segments.pop()
            continue
        segments.append(segment)
        head = tuple(segments[:2])
        entered_auth = entered_auth or head == AUTH_SEGMENTS
        entered_account = entered_account or head == ACCOUNT_SEGMENTS
    normalized = "/" + "/".join(segments)
    if decoded.endswith("/") and segments:
        normalized += "/"
    return normalized, entered_auth, entered_account


def _normalized_path(path: str) -> str:
    """Decoded, case-folded path with repeated slashes and dot segments
    collapsed; used only to classify, never logged."""

    return _collapse(_decoded_path(path))[0]


def _classify(method: object, path: str) -> str | None:
    """Label for one already-decoded path under the hosted-auth and
    ``DELETE /api/me`` rules, or ``None`` when neither applies."""

    trailing = "/" if path.endswith("/") and path != "/" else ""
    bare = path[:-1] if trailing else path
    if bare.startswith(REDACTED_AUTH_PATH_PREFIX):
        label = AUTH_ROUTE_LABELS.get(bare)
        return UNMATCHED_AUTH_LABEL if label is None else label + trailing
    if str(method).upper() == "DELETE":
        if bare == REDACTED_ACCOUNT_PATH:
            return REDACTED_ACCOUNT_PATH + trailing
        if bare.startswith(REDACTED_ACCOUNT_PATH + "/"):
            return UNMATCHED_ACCOUNT_LABEL
    return None


def _redacted_label(method: object, target: str) -> str | None:
    """Server-owned label replacing ``target``, or ``None`` to keep it.

    Both the decoded path before dot-segment collapse and its normalized form
    are classified. A normalized protected route keeps its fixed label; a
    target that is protected only before collapse (or that passes through a
    protected prefix while collapsing) is malformed and gets the fixed
    unmatched label, so nothing the client sent is echoed.
    """

    decoded = _decoded_path(target.partition("?")[0])
    normalized, entered_auth, entered_account = _collapse(decoded)
    label = _classify(method, normalized)
    if label is not None:
        return label
    before = _classify(method, decoded)
    if before is not None or entered_auth:
        if before == UNMATCHED_ACCOUNT_LABEL or (
            before is not None and before.startswith(REDACTED_ACCOUNT_PATH)
        ):
            return UNMATCHED_ACCOUNT_LABEL
        return UNMATCHED_AUTH_LABEL
    if entered_account and str(method).upper() == "DELETE":
        return UNMATCHED_ACCOUNT_LABEL
    return None


class HostedAuthAccessLogFilter(logging.Filter):
    """Replace hosted authentication access-log targets with route labels.

    Uvicorn emits ``(client_addr, method, full_path, http_version, status)``
    as the record's arguments; only ``full_path`` is rewritten, and only for
    targets under ``/api/auth`` and ``DELETE /api/me`` (case, encoding,
    repeated-slash, dot-segment and trailing-slash variants included).
    Recognized endpoints map to their fixed label (keeping a trailing slash
    as a fixed suffix); anything else under the prefix becomes one fixed
    unmatched label. Never drops a record.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            label = _redacted_label(args[1], args[2])
            if label is not None:
                record.args = (args[0], args[1], label, args[3], args[4])
        return True


def install_access_log_redaction() -> HostedAuthAccessLogFilter:
    """Attach the filter to Uvicorn's access logger once (idempotent)."""

    access_logger = logging.getLogger(ACCESS_LOGGER_NAME)
    for existing in access_logger.filters:
        if isinstance(existing, HostedAuthAccessLogFilter):
            return existing
    installed = HostedAuthAccessLogFilter()
    access_logger.addFilter(installed)
    return installed


# With log level "trace", Uvicorn wraps the application in its message-logger
# middleware, which logs every ASGI scope (raw path and query string included)
# and message on the dedicated ``uvicorn.asgi`` logger at its TRACE level (5)
# before any application middleware runs. A hosted authentication target could
# carry a token or an email address there, so those built-in TRACE records are
# dropped. The filter is limited to that logger and that exact level; other
# records on it, and every other logger, are untouched.
ASGI_TRACE_LOGGER_NAME = "uvicorn.asgi"
ASGI_TRACE_LEVEL = 5  # uvicorn.logging.TRACE_LOG_LEVEL


class AsgiTraceSuppressionFilter(logging.Filter):
    """Drop Uvicorn's built-in ASGI TRACE records (they embed the scope)."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno != ASGI_TRACE_LEVEL


def install_asgi_trace_suppression() -> AsgiTraceSuppressionFilter:
    """Attach the filter to Uvicorn's ASGI trace logger once (idempotent)."""

    asgi_logger = logging.getLogger(ASGI_TRACE_LOGGER_NAME)
    for existing in asgi_logger.filters:
        if isinstance(existing, AsgiTraceSuppressionFilter):
            return existing
    installed = AsgiTraceSuppressionFilter()
    asgi_logger.addFilter(installed)
    return installed


# WebSocket handshakes. Uvicorn's ``websockets`` implementations (``ws=auto``
# and ``ws=websockets``) log on ``uvicorn.error`` before the application
# rejects the upgrade (the API has no WebSocket routes): at INFO the handshake
# outcome with the full request target and query, and at DEBUG the request
# line and every request and response header, including ``Cookie`` and
# ``Authorization``. A filter on that logger matches only those pinned record
# formats: every handshake and request-line target, whatever its URL form or
# route, becomes one fixed placeholder (no classification or URL parsing);
# header records keep the header name and get a fixed placeholder value on
# every path. Records are never dropped; every other record is unchanged.
UVICORN_ERROR_LOGGER_NAME = "uvicorn.error"
REDACTED_HEADER_VALUE = "[redacted]"
REDACTED_WEBSOCKET_TARGET = "[redacted-websocket-target]"
_WEBSOCKET_TARGET_TEMPLATES = frozenset(
    {
        '%s - "WebSocket %s" 403',
        '%s - "WebSocket %s" [accepted]',
        '%s - "WebSocket %s" %d',
    }
)
_LEGACY_REQUEST_LINE_TEMPLATE = "< GET %s HTTP/1.1"  # ws=websockets
_SANSIO_REQUEST_LINE_TEMPLATE = "< %s %s %s"  # ws=auto (websockets-sansio)
_HEADER_TEMPLATES = frozenset({"< %s: %s", "> %s: %s"})


class WebSocketHandshakeLogFilter(logging.Filter):
    """Redact the pinned WebSocket handshake records on ``uvicorn.error``."""

    def filter(self, record: logging.LogRecord) -> bool:
        message, args = record.msg, record.args
        if not isinstance(message, str) or not isinstance(args, tuple):
            return True
        if (
            message in _WEBSOCKET_TARGET_TEMPLATES
            and len(args) in (2, 3)
            and isinstance(args[1], str)
        ):
            record.args = (args[0], REDACTED_WEBSOCKET_TARGET, *args[2:])
        elif (
            message == _LEGACY_REQUEST_LINE_TEMPLATE
            and len(args) == 1
            and isinstance(args[0], str)
        ):
            record.args = (REDACTED_WEBSOCKET_TARGET,)
        elif (
            message == _SANSIO_REQUEST_LINE_TEMPLATE
            and len(args) == 3
            and isinstance(args[1], str)
        ):
            record.args = (args[0], REDACTED_WEBSOCKET_TARGET, args[2])
        elif message in _HEADER_TEMPLATES and len(args) == 2:
            record.args = (args[0], REDACTED_HEADER_VALUE)
        else:
            return True
        record.__dict__.pop("message", None)
        return True


def install_websocket_log_redaction() -> WebSocketHandshakeLogFilter:
    """Attach the filter to Uvicorn's error logger once (idempotent)."""

    error_logger = logging.getLogger(UVICORN_ERROR_LOGGER_NAME)
    for existing in error_logger.filters:
        if isinstance(existing, WebSocketHandshakeLogFilter):
            return existing
    installed = WebSocketHandshakeLogFilter()
    error_logger.addFilter(installed)
    return installed


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Web-only startup: refuse to serve without a valid throttle key or with
    an implicit cookie-security setting.

    The notification worker, collection and CLIs never import this module's
    app, so they need neither HOSTED_AUTH_THROTTLE_KEY nor
    HOSTED_SECURE_COOKIES. Errors name the variable and never echo a value.
    Startup also installs the access-log query-string redaction, the ASGI
    TRACE suppression and the WebSocket handshake log redaction.
    """

    validate_web_settings(application.state.hosted_services.settings)
    install_access_log_redaction()
    install_asgi_trace_suppression()
    install_websocket_log_redaction()
    services = application.state.hosted_services
    keeper = None if services.database is None else Housekeeper(services)
    if keeper is not None:
        keeper.start()
    try:
        yield
    finally:
        if keeper is not None:
            keeper.stop()


# The interactive API docs are a local development aid; production serves none.
_DOCS = {"docs_url": None, "redoc_url": None, "openapi_url": None} if running_on_railway() else {}
app = FastAPI(title="Internship Signal API", version="1.0.0", lifespan=lifespan, **_DOCS)
install_access_log_redaction()
install_asgi_trace_suppression()
install_websocket_log_redaction()
# Legacy local CSV-analysis routes (upload, sample, datasets, ask, profile).
# Registered on the app only when legacy_api_enabled(); see the end of file.
legacy_router = APIRouter()
MAX_CSV_BYTES = 10 * 1024 * 1024
MAX_HOSTED_JSON_BYTES = 64 * 1024
HOSTED_MUTATION_PREFIXES = (
    "/api/auth/",
    "/api/preferences",
    "/api/watchlist",
    "/api/company-requests",
    "/api/me",
    "/api/activity",
)

app.state.hosted_services = HostedServices.build()

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(app.state.hosted_services.settings.allowed_frontend_origins),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def limit_hosted_request_size(request: Request, call_next):
    if request.method in {
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
    } and request.url.path.startswith(HOSTED_MUTATION_PREFIXES):
        raw_length = request.headers.get("content-length")
        if raw_length:
            try:
                content_length = int(raw_length)
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Content-Length must be an integer."},
                )
            if content_length > MAX_HOSTED_JSON_BYTES:
                return JSONResponse(
                    status_code=413,
                    content={"detail": "Request body is too large."},
                )
        body = await request.body()
        if len(body) > MAX_HOSTED_JSON_BYTES:
            return JSONResponse(
                status_code=413,
                content={"detail": "Request body is too large."},
            )
    return await call_next(request)


# Starlette answers a path that matches a route only after its trailing
# slashes are stripped with a 307 whose Location copies the submitted query
# string. For hosted authentication routes and DELETE /api/me that query can
# carry a token or an email address, so those slash-suffixed targets keep the
# 307 but with a relative Location taken solely from the allowlist entry below
# (the canonical path, never the query or anything else the client sent).
# Clients that follow the redirect reach the canonical handler as before;
# the canonical routes read only the JSON body. The rule is an explicit method-and-path
# allowlist: the five POST authentication routes, logout and verify-email, and
# DELETE /api/me (matched on the exact path after stripping trailing slashes,
# as Starlette does). Each of the seven authentication routes is the only
# route on its path, so Starlette also redirects every other method there on
# a partial (path-only) match; those method variants are listed as
# ANY_METHOD. /api/me carries other routes (GET /api/me), so only DELETE is
# listed there. Non-DELETE /api/me requests, canonical routes and slash
# handling elsewhere are unchanged. Access-log classification
# (AUTH_ROUTE_LABELS above) is deliberately independent of this allowlist.
ANY_METHOD = "*"
SLASH_REJECTED_ROUTES: dict[str, frozenset[str]] = {
    "/api/auth/signup": frozenset({"POST", ANY_METHOD}),
    "/api/auth/login": frozenset({"POST", ANY_METHOD}),
    "/api/auth/forgot-password": frozenset({"POST", ANY_METHOD}),
    "/api/auth/reset-password": frozenset({"POST", ANY_METHOD}),
    "/api/auth/resend-verification": frozenset({"POST", ANY_METHOD}),
    "/api/auth/logout": frozenset({"POST", ANY_METHOD}),
    "/api/auth/verify-email": frozenset({"POST", ANY_METHOD}),
    "/api/me": frozenset({"DELETE"}),
}
def _canonical_slash_target(method: str, path: str) -> str | None:
    """Server-owned canonical path for an allowlisted slash-suffixed target,
    or ``None`` when the request is outside the allowlist."""

    if not path.endswith("/"):
        return None
    stripped = path.rstrip("/")
    for canonical, methods in SLASH_REJECTED_ROUTES.items():
        if canonical == stripped and (
            ANY_METHOD in methods or method.upper() in methods
        ):
            return canonical  # the allowlist's own string, never the client's
    return None


@app.middleware("http")
async def redirect_slash_suffixed_auth_routes(request: Request, call_next):
    canonical = _canonical_slash_target(
        request.method, request.scope.get("path", "")
    )
    if canonical is not None:
        return Response(status_code=307, headers={"location": canonical})
    return await call_next(request)


# Sent on every API response. The API serves JSON to one frontend, so nothing
# may frame it, sniff it, run content from it or keep a copy of it.
API_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}
API_ONLY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; base-uri 'none'; frame-ancestors 'none'",
    "Cache-Control": "no-store",
}
# Only meaningful over HTTPS, which the secure-cookie setting states.
STRICT_TRANSPORT_SECURITY = "max-age=31536000"


# Registered last, so it is outermost and also covers the responses the other
# middleware answer themselves.
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in API_SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if request.url.path.startswith("/api/"):
        for name, value in API_ONLY_HEADERS.items():
            response.headers.setdefault(name, value)
    if request.app.state.hosted_services.settings.secure_cookies:
        response.headers.setdefault("Strict-Transport-Security", STRICT_TRANSPORT_SECURITY)
    return response


# Hosted authentication routes and DELETE /api/me answer validation failures
# only with server-owned text: the field name comes from this per-route
# allowlist, the message and type from fixed tables below. Framework messages,
# submitted values, context and any client-chosen location segment (such as an
# unknown JSON member name) are never serialized.
SANITIZED_VALIDATION_FIELDS: dict[tuple[str, str], tuple[str, ...]] = {
    ("POST", "/api/auth/signup"): ("email", "password"),
    ("POST", "/api/auth/login"): ("email", "password"),
    ("POST", "/api/auth/forgot-password"): ("email",),
    ("POST", "/api/auth/resend-verification"): ("email",),
    ("POST", "/api/auth/reset-password"): ("token", "password"),
    ("DELETE", "/api/me"): ("password",),
}
REQUEST_FIELD = "request"
FIELD_MESSAGES = {
    "email": "Enter a valid email address.",
    "password": "Enter a password of the required length.",
    "token": "This link is invalid or expired.",
}
REQUEST_MESSAGES = {
    "extra_forbidden": "The request contains an unsupported field.",
    "body": "The request body must be a JSON object.",
}
ALLOWED_VALIDATION_TYPES = frozenset(
    {
        "missing",
        "string_type",
        "string_too_short",
        "string_too_long",
        "value_error",
        "extra_forbidden",
        "json_invalid",
        "model_attributes_type",
        "dict_type",
    }
)


def _sanitized_validation_errors(
    fields: tuple[str, ...], raw_errors
) -> list[dict[str, str]]:
    errors: list[dict[str, str]] = []
    for error in raw_errors:
        raw_type = error.get("type")
        error_type = raw_type if raw_type in ALLOWED_VALIDATION_TYPES else "value_error"
        location = tuple(error.get("loc", ()))
        field = REQUEST_FIELD
        if (
            error_type != "extra_forbidden"
            and len(location) == 2
            and location[0] == "body"
            and location[1] in fields
        ):
            field = next(name for name in fields if name == location[1])
        if field != REQUEST_FIELD:
            message = FIELD_MESSAGES[field]
        elif error_type == "extra_forbidden":
            message = REQUEST_MESSAGES["extra_forbidden"]
        else:
            message = REQUEST_MESSAGES["body"]
        entry = {"field": field, "message": message, "type": error_type}
        if entry not in errors:
            errors.append(entry)
    return errors or [
        {
            "field": REQUEST_FIELD,
            "message": REQUEST_MESSAGES["body"],
            "type": "value_error",
        }
    ]


@app.exception_handler(RequestValidationError)
async def safe_validation_error(request: Request, exc: RequestValidationError):
    fields = SANITIZED_VALIDATION_FIELDS.get((request.method, request.url.path))
    if fields is not None:
        return JSONResponse(
            status_code=422,
            content={"detail": _sanitized_validation_errors(fields, exc.errors())},
        )
    errors = []
    for error in exc.errors():
        location = [str(part) for part in error.get("loc", ()) if part != "body"]
        errors.append(
            {
                "field": ".".join(location) or "request",
                "message": error.get("msg", "Invalid value."),
                "type": error.get("type", "value_error"),
            }
        )
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(SQLAlchemyError)
async def safe_database_error(_request: Request, _exc: SQLAlchemyError):
    return JSONResponse(
        status_code=503,
        content={"detail": "Hosted account storage is temporarily unavailable."},
    )


app.include_router(hosted_router)
app.include_router(activity_router)
app.include_router(admin_router)


def _ingest_text(csv_text: str) -> dict:
    try:
        result = process_csv(csv_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    dataset_id = store.save_dataset(result)
    return {
        "dataset_id": dataset_id,
        "cleaning_report": result["cleaning_report"],
        "summary": result["summary"],
        "jobs": result["jobs"],
    }


@legacy_router.post("/api/ingest")
async def ingest(request: Request):
    """Accepts either multipart form-data with a `file` field or a JSON body
    {"csv_text": "..."} so the UI can support upload *and* paste."""
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("multipart/form-data"):
        form = await request.form()
        upload = form.get("file")
        if upload is None:
            raise HTTPException(status_code=400, detail="No file field in the upload.")
        read_upload = getattr(upload, "read", None)
        if not callable(read_upload):
            raise HTTPException(status_code=400, detail="The file field must be a file upload.")
        raw = await read_upload(MAX_CSV_BYTES + 1)
        if len(raw) > MAX_CSV_BYTES:
            raise HTTPException(status_code=413, detail="CSV content exceeds the 10 MiB limit.")
        try:
            csv_text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            csv_text = raw.decode("latin-1")
    else:
        body = await _json_object(request, max_bytes=MAX_CSV_BYTES + 1024)
        csv_text = body.get("csv_text", "")
        if not isinstance(csv_text, str):
            raise HTTPException(status_code=400, detail="csv_text must be a string.")
        if len(csv_text.encode("utf-8")) > MAX_CSV_BYTES:
            raise HTTPException(status_code=413, detail="CSV content exceeds the 10 MiB limit.")
    if not csv_text.strip():
        raise HTTPException(status_code=400, detail="No CSV content provided.")
    return _ingest_text(csv_text)


@legacy_router.get("/api/sample")
def ingest_sample():
    """Loads the bundled demo CSV so the app is useful with zero setup."""
    path = config.SAMPLE_CSV_PATH
    if not path.exists():
        raise HTTPException(status_code=404, detail="Sample CSV not found.")
    return _ingest_text(path.read_text(encoding="utf-8"))


def _dataset_or_404(dataset_id: str) -> dict:
    ds = store.get_dataset(dataset_id)
    if ds is None:
        raise HTTPException(status_code=404, detail="Dataset not found (the store is in-memory; re-ingest after a restart).")
    return ds


@legacy_router.get("/api/datasets/{dataset_id}/jobs")
def list_jobs(
    dataset_id: str,
    bucket: str | None = None,
    role: str | None = None,
    action: str | None = None,
    paid_only: bool = False,
    remote_only: bool = False,
    min_score: int = 0,
    q: str | None = None,
):
    jobs = _dataset_or_404(dataset_id)["jobs"]
    if bucket:
        jobs = [j for j in jobs if j["score"]["bucket"] == bucket]
    if role:
        jobs = [j for j in jobs if j["role_classification"]["role"] == role]
    if action:
        jobs = [j for j in jobs if j["score"]["action"] == action]
    if paid_only:
        jobs = [j for j in jobs if j["compensation"]["kind"] in ("paid", "stipend_unspecified")]
    if remote_only:
        jobs = [j for j in jobs if (j.get("remote_status") or "").lower() == "remote"]
    if min_score:
        jobs = [j for j in jobs if j["score"]["total"] >= min_score]
    if q:
        needle = q.lower()
        jobs = [
            j for j in jobs
            if needle in (j["company"] or "").lower()
            or needle in (j["title"] or "").lower()
            or needle in (j["location"] or "").lower()
        ]
    return {"count": len(jobs), "jobs": jobs}


@legacy_router.get("/api/datasets/{dataset_id}/jobs/{job_id}")
def get_job(dataset_id: str, job_id: str):
    _dataset_or_404(dataset_id)
    job = store.get_job(dataset_id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found in this dataset.")
    return job


@legacy_router.get("/api/datasets/{dataset_id}/summary")
def get_summary(dataset_id: str):
    ds = _dataset_or_404(dataset_id)
    return {"summary": ds["summary"], "cleaning_report": ds["cleaning_report"]}


@legacy_router.post("/api/datasets/{dataset_id}/ask")
async def ask_dataset(dataset_id: str, request: Request):
    ds = _dataset_or_404(dataset_id)
    body = await _json_object(request)
    question = body.get("question", "")
    if not isinstance(question, str):
        raise HTTPException(status_code=400, detail="question must be a string.")
    return ask(question, ds["jobs"])


async def _json_object(request: Request, *, max_bytes: int | None = None) -> dict:
    """Read a JSON request body and turn client-shape errors into HTTP 400s."""

    try:
        if max_bytes is None:
            body = await request.json()
        else:
            raw = bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > max_bytes:
                    raise HTTPException(status_code=413, detail="Request body is too large.")
            body = json.loads(raw.decode("utf-8"))
    except (JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail="Request body must contain valid JSON.") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object.")
    return body


@legacy_router.get("/api/profile")
def get_profile():
    return load_profile()


@app.get("/api/health")
def health():
    return {"status": "ok"}


if legacy_api_enabled():
    logger.warning(
        "LEGACY_API_ENABLED is true: serving the unauthenticated legacy "
        "CSV-analysis API (local development only)"
    )
    app.include_router(legacy_router)
