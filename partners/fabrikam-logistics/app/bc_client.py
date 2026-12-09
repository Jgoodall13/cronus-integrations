"""The only module that sends HTTP to Business Central (API v2.0).

Routes and erp modules depend on the BusinessCentral interface, never on HTTP. Tests and
local runs inject FakeBusinessCentral (app/bc_fake.py) through FastAPI's dependency_overrides.

Retries (integration-standards.md#retries): 429, 502, 503, 504 and connection errors, with
exponential backoff and full jitter from 0.5 s, at most 4 attempts, honouring Retry-After,
inside a 10 s budget. Reads and conditional PATCHes (If-Match) are safe to retry. A bound
action that may have reached Business Central (a timeout after sending) is never retried:
the caller must reconcile instead (bc-api-playbook.md#shipping-an-order).
"""

from __future__ import annotations

import asyncio
import random
import time
from datetime import date
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from fastapi import Request

from .settings import Settings, get_settings

BC_SCOPE = "https://api.businesscentral.dynamics.com/.default"
RETRY_STATUSES = {429, 502, 503, 504}

Parent = tuple[str, str]  # (entity set, id), e.g. ("salesOrders", order_id) for nested salesOrderLines
Scalar = str | int | float | bool | date | None


class BusinessCentralError(Exception):
    """Business Central answered with an error the adapter didn't expect."""

    def __init__(self, message: str = "Business Central returned an error.", *, status: int | None = None,
                 request_id: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.request_id = request_id


class BusinessCentralUnavailable(BusinessCentralError):
    """Business Central stayed unavailable through every retry. The partner gets 503."""

    def __init__(self, message: str = "Business Central is unavailable.", *, attempts: int = 0, status: int | None = None,
                 request_id: str | None = None) -> None:
        super().__init__(message, status=status, request_id=request_id)
        self.attempts = attempts


class BusinessCentralNotFound(BusinessCentralError):
    """404 for an id the adapter asked for."""


class BusinessCentralPreconditionFailed(BusinessCentralError):
    """412: the If-Match etag is stale. Re-read, re-check, and retry at most once."""


class BusinessCentralUncertain(BusinessCentralError):
    """A write may or may not have committed (e.g. a timeout after sending). Reconcile; don't repeat it."""


class BusinessCentral(Protocol):
    """What the adapter needs from Business Central. Field names are API v2.0 names."""

    async def list(
        self,
        entity: str,
        *,
        where: dict[str, Scalar] | None = None,
        orderby: str | None = None,
        top: int | None = None,
        parent: Parent | None = None,
    ) -> list[dict[str, Any]]:
        """Records matching every `where` equality (AND), ordered by `orderby` ('field asc, other desc').
        Each record includes "id" and "@odata.etag"."""
        ...

    async def get(self, entity: str, id: str, *, parent: Parent | None = None) -> dict[str, Any]:
        """One record, including its '@odata.etag'. Raises BusinessCentralNotFound."""
        ...

    async def patch(
        self, entity: str, id: str, changes: dict[str, Scalar], *, etag: str, parent: Parent | None = None
    ) -> dict[str, Any]:
        """Conditional update (If-Match). Returns the updated record. Raises BusinessCentralPreconditionFailed."""
        ...

    async def action(self, entity: str, id: str, name: str) -> None:
        """A bound action, e.g. action('salesOrders', order_id, 'shipAndInvoice'). Raises BusinessCentralUncertain."""
        ...


def odata_literal(value: Scalar) -> str:
    """An OData literal with quotes escaped, so partner input can't change the filter."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, date):
        return value.isoformat()
    return "'" + str(value).replace("'", "''") + "'"


def odata_filter(where: dict[str, Scalar]) -> str:
    return " and ".join(f"{field} eq {odata_literal(value)}" for field, value in where.items())


class HttpBusinessCentral:
    """BusinessCentral over HTTPS with an Entra client-credentials token."""

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None, token_provider=None) -> None:  # noqa: ANN001
        self.settings = settings
        self._client = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(8.0, connect=3.0))
        self._token_provider = token_provider or _default_token_provider()
        self.base = (
            f"{settings.bc_api_base}/{settings.bc_tenant_id}/{settings.bc_environment}/api/v2.0/"
            f"companies({settings.bc_company_id})"
        )

    def _url(self, entity: str, id: str | None = None, parent: Parent | None = None) -> str:
        prefix = f"{self.base}/{parent[0]}({parent[1]})" if parent else self.base
        return f"{prefix}/{entity}" + (f"({id})" if id else "")

    async def _send(self, method: str, url: str, *, safe_to_retry: bool, **kwargs: Any) -> httpx.Response:
        from .auth import correlation_id  # local import: auth imports settings only, no cycle at load time

        extra_headers = kwargs.pop("headers", {})
        started = time.monotonic()
        attempts = 0
        last_status: int | None = None
        while True:
            attempts += 1
            headers = {
                "Authorization": f"Bearer {await self._token_provider()}",
                "request-id": correlation_id.get() or "",
                **extra_headers,
            }
            try:
                response = await self._client.request(method, url, headers=headers, **kwargs)
            except (httpx.ConnectError, httpx.ConnectTimeout) as error:
                response, retry_after = None, None  # never reached Business Central: safe to retry
                last_error: Exception = error
            except httpx.TransportError as error:
                if not safe_to_retry:
                    raise BusinessCentralUncertain(f"{method} {url.rsplit('/', 1)[-1]} may have committed: {error}") from error
                response, retry_after, last_error = None, None, error
            else:
                if response.status_code not in RETRY_STATUSES:
                    return response
                last_status = response.status_code
                retry_after = _retry_after(response)
                last_error = BusinessCentralError(response.text[:200], status=response.status_code)
                if not safe_to_retry and response.status_code not in (429, 503):
                    raise BusinessCentralUncertain(f"{method} returned {response.status_code}", status=response.status_code)

            elapsed = time.monotonic() - started
            delay = retry_after if retry_after is not None else random.uniform(0, self.settings.bc_backoff_base_s * 2 ** (attempts - 1))
            if attempts >= self.settings.bc_max_attempts or elapsed + delay > self.settings.bc_budget_s:
                raise BusinessCentralUnavailable(str(last_error), attempts=attempts, status=last_status)
            await asyncio.sleep(delay)

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        request_id = response.headers.get("request-id")
        error_type = {404: BusinessCentralNotFound, 412: BusinessCentralPreconditionFailed}.get(response.status_code, BusinessCentralError)
        raise error_type(response.text[:500], status=response.status_code, request_id=request_id)

    async def list(self, entity, *, where=None, orderby=None, top=None, parent=None):  # noqa: ANN001, ANN201
        params: dict[str, str] = {}
        if where:
            params["$filter"] = odata_filter(where)
        if orderby:
            params["$orderby"] = orderby
        if top:
            params["$top"] = str(top)
        url: str | None = self._url(entity, parent=parent)
        records: list[dict[str, Any]] = []
        while url:
            # A next link carries its own query string; passing params (even empty) would replace it.
            response = await self._send("GET", url, safe_to_retry=True, **({"params": params} if params else {}))
            self._raise_for_status(response)
            body = response.json()
            records.extend(body.get("value", []))
            url, params = body.get("@odata.nextLink"), {}
            if top and len(records) >= top:
                return records[:top]
        return records

    async def get(self, entity, id, *, parent=None):  # noqa: ANN001, ANN201
        response = await self._send("GET", self._url(entity, quote(id), parent), safe_to_retry=True)
        self._raise_for_status(response)
        return response.json()

    async def patch(self, entity, id, changes, *, etag, parent=None):  # noqa: ANN001, ANN201
        response = await self._send(
            "PATCH", self._url(entity, quote(id), parent), safe_to_retry=True, json=changes, headers={"If-Match": etag}
        )
        self._raise_for_status(response)
        return response.json()

    async def action(self, entity, id, name):  # noqa: ANN001, ANN201
        bound = name if name.startswith("Microsoft.NAV.") else f"Microsoft.NAV.{name}"
        response = await self._send("POST", f"{self._url(entity, quote(id))}/{bound}", safe_to_retry=False)
        self._raise_for_status(response)


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after", "")
    return float(value) if value.replace(".", "", 1).isdigit() else None


def _default_token_provider():  # noqa: ANN202
    from azure.identity.aio import DefaultAzureCredential

    credential = DefaultAzureCredential()

    async def token() -> str:
        return (await credential.get_token(BC_SCOPE)).token

    return token


def get_bc(request: Request) -> BusinessCentral:
    """FastAPI dependency. Tests replace it through app.dependency_overrides."""
    return request.app.state.bc


def make_business_central(settings: Settings | None = None) -> BusinessCentral:
    settings = settings or get_settings()
    if settings.bc_mode == "fake":
        from .bc_fake import FakeBusinessCentral

        return FakeBusinessCentral.seeded()
    return HttpBusinessCentral(settings)
