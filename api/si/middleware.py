"""Pure ASGI middleware: request IDs, security headers, error envelopes and body limits.

Pure ASGI (unlike ``BaseHTTPMiddleware``) keeps streaming responses unbuffered and lets
request bookkeeping run after the response has been sent.
"""

import json
import logging
import re
import time
import uuid
from collections.abc import Callable

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from si.tracing import record_request

logger = logging.getLogger("si")
REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
# Swagger UI and ReDoc load their own scripts and styles.
DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")
SECURITY_HEADERS = (
    ("x-content-type-options", "nosniff"),
    ("x-frame-options", "DENY"),
    ("referrer-policy", "no-referrer"),
    ("cache-control", "no-store"),
)
API_CSP = ("content-security-policy", "default-src 'none'; frame-ancestors 'none'")
HSTS = ("strict-transport-security", "max-age=31536000")


class RequestContextMiddleware:
    """Assign request IDs, add security headers, then log and trace finished requests."""

    def __init__(self, app: ASGIApp, *, hsts: bool = False) -> None:
        self.app = app
        self.hsts = hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        inbound = Headers(scope=scope).get("x-request-id", "")
        request_id = inbound if REQUEST_ID.fullmatch(inbound) else uuid.uuid4().hex
        # Starlette backs request.state with this dict, so endpoints can read and add to it.
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        headers = list(SECURITY_HEADERS)
        if not scope["path"].startswith(DOCS_PATHS):
            headers.append(API_CSP)
        if self.hsts:
            headers.append(HSTS)
        status = 500

        async def send_with_context(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message.setdefault("headers", [])
                response_headers = MutableHeaders(scope=message)
                response_headers["x-request-id"] = request_id
                for name, value in headers:
                    response_headers.setdefault(name, value)
            await send(message)

        try:
            await self.app(scope, receive, send_with_context)
        finally:
            latency_ms = (time.perf_counter() - started) * 1000
            trace = state.get("si_trace")
            logger.info(json.dumps({
                "method": scope["method"], "path": scope["path"], "status": status,
                "latency_ms": round(latency_ms, 2), "request_id": request_id,
                "key_id": getattr(trace, "key_id", None)}))
            if trace is not None:
                try:
                    await run_in_threadpool(
                        record_request, trace.bind, trace.project_id, scope["method"],
                        scope["path"], request_id, status, latency_ms)
                except Exception:  # noqa: BLE001 - tracing must never fail a served request
                    logger.warning(json.dumps({"event": "request_trace_failed",
                                               "request_id": request_id}))


class ErrorEnvelopeMiddleware:
    """Answer unhandled errors with JSON that carries the request ID.

    Sits inside CORS so browsers can read the error; the exception is re-raised so the
    server still logs the traceback.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def track(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, track)
        except Exception:
            if not started:
                request_id = scope.get("state", {}).get("request_id")
                response = JSONResponse({"detail": "Internal server error",
                                         "request_id": request_id}, status_code=500)
                await response(scope, receive, send)
            raise


class BodyLimitMiddleware:
    """Reject request bodies over a per-request limit, whether declared or streamed."""

    def __init__(self, app: ASGIApp, *, limit: Callable[[Scope], int]) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = self.limit(scope) if scope["type"] == "http" else 0
        if limit <= 0:
            await self.app(scope, receive, send)
            return
        detail = f"Request body exceeds {limit} bytes"
        declared = Headers(scope=scope).get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            await JSONResponse({"detail": detail}, status_code=413)(scope, receive, send)
            return
        received = 0

        async def limited() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # FastAPI re-raises HTTPException from body parsing as this response.
                    raise HTTPException(413, detail)
            return message

        await self.app(scope, limited, send)

