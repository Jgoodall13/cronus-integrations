"""RFC 9457 problem details for every error (integration-standards.md#error-contract).

Raise ProblemError from routes and erp modules. Business Central exceptions map to 503
(unavailable after retries) or 502 (anything unexpected); their messages are logged, never
sent to the partner.
"""

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .bc_client import BusinessCentralError, BusinessCentralUnavailable

logger = logging.getLogger("adapter.errors")

PROBLEM_JSON = "application/problem+json"
TITLES = {
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    413: "Content Too Large",
    415: "Unsupported Media Type",
    422: "Unprocessable Content",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
}


class ProblemError(Exception):
    """An error the partner sees as application/problem+json."""

    def __init__(self, status: int, detail: str | None = None, *, title: str | None = None) -> None:
        super().__init__(detail or title or TITLES.get(status, "Error"))
        self.status = status
        self.title = title or TITLES.get(status, "Error")
        self.detail = detail


def problem_response(status: int, detail: str | None = None, *, title: str | None = None, instance: str | None = None) -> JSONResponse:
    body: dict[str, object] = {"type": "about:blank", "title": title or TITLES.get(status, "Error"), "status": status}
    if detail:
        body["detail"] = detail
    if instance:
        body["instance"] = instance
    return JSONResponse(body, status_code=status, media_type=PROBLEM_JSON)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ProblemError)
    async def _problem(request: Request, error: ProblemError) -> JSONResponse:
        return problem_response(error.status, error.detail, title=error.title, instance=request.url.path)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, error: RequestValidationError) -> JSONResponse:
        # Body problems are 422; malformed path, query or header input is 400.
        in_body = any(e.get("loc", ("",))[0] == "body" for e in error.errors())
        json_invalid = any(e.get("type") == "json_invalid" for e in error.errors())
        status = 400 if json_invalid or not in_body else 422
        fields = sorted({".".join(str(p) for p in e.get("loc", ())[1:]) for e in error.errors()} - {""})
        detail = "The request is malformed." if status == 400 else "The request body failed validation."
        if fields:
            detail += f" Check: {', '.join(fields)[:300]}."
        return problem_response(status, detail, instance=request.url.path)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, error: StarletteHTTPException) -> JSONResponse:
        return problem_response(error.status_code, None, instance=request.url.path)

    @app.exception_handler(BusinessCentralUnavailable)
    async def _bc_unavailable(request: Request, error: BusinessCentralUnavailable) -> JSONResponse:
        logger.warning("Business Central unavailable after %d attempt(s): %s", error.attempts, error)
        return problem_response(503, "The ERP is temporarily unavailable. Retry later.", instance=request.url.path)

    @app.exception_handler(BusinessCentralError)
    async def _bc_error(request: Request, error: BusinessCentralError) -> JSONResponse:
        logger.error("Unexpected Business Central error (status %s, request-id %s): %s", error.status, error.request_id, error)
        return problem_response(502, "The ERP returned an unexpected error.", instance=request.url.path)

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, error: Exception) -> JSONResponse:
        logger.exception("Unhandled error")
        return problem_response(500, None, instance=request.url.path)
