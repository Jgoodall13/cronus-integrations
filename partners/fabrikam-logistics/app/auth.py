"""Partner authentication, request size limit and request logging, as middleware.

Middleware runs before FastAPI parses or validates anything, so an unauthenticated
caller always gets 401 and learns nothing about the API (security-checklist.md#partner-authentication).
"""

import contextvars
import hmac
import json
import logging
import re
import time
import uuid

from fastapi import FastAPI, Request
from starlette.responses import Response

from .errors import problem_response
from .settings import API_KEY_HEADER, BASE_PATH, PARTNER, get_settings

logger = logging.getLogger("adapter.requests")

correlation_id: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="")
_CORRELATION_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def key_is_valid(presented: str | None, active_keys: tuple[str, ...]) -> bool:
    """Constant-time comparison against every active key (two during a rotation)."""
    if not presented or not active_keys:
        return False
    matched = False
    for key in active_keys:
        matched |= hmac.compare_digest(presented.encode(), key.encode())
    return matched


def install_middleware(app: FastAPI) -> None:
    @app.middleware("http")
    async def authenticate(request: Request, call_next) -> Response:  # noqa: ANN001
        if not request.url.path.startswith(BASE_PATH):
            return await call_next(request)
        settings = get_settings()
        if not key_is_valid(request.headers.get(API_KEY_HEADER), settings.partner_api_keys):
            return problem_response(401, None, instance=request.url.path)
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > settings.max_body_bytes:
            return problem_response(413, "The request body is too large.", instance=request.url.path)
        return await call_next(request)

    # Added last, so it runs first: every response is logged, including 401s.
    @app.middleware("http")
    async def log_request(request: Request, call_next) -> Response:  # noqa: ANN001
        presented = request.headers.get("x-correlation-id", "")
        cid = presented if _CORRELATION_ID.match(presented) else str(uuid.uuid4())
        token = correlation_id.set(cid)
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Correlation-Id"] = cid
            return response
        finally:
            route = request.scope.get("route")
            logger.info(
                json.dumps(
                    {
                        "method": request.method,
                        "route": getattr(route, "path", request.url.path),
                        "status": status,
                        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                        "partner": PARTNER,
                        "correlation_id": cid,
                    }
                )
            )
            correlation_id.reset(token)
