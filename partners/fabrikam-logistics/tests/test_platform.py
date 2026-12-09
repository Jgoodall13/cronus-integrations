"""Tests for the CRONUS adapter template: auth, problem details, idempotency, the Business
Central client's retries and the fake's rules. Operation tests live in test_<operation>.py."""

import asyncio
import uuid

import httpx
import pytest
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.bc_client import (
    BusinessCentralError,
    BusinessCentralPreconditionFailed,
    BusinessCentralUncertain,
    BusinessCentralUnavailable,
    HttpBusinessCentral,
    get_bc,
    odata_filter,
)
from app.bc_fake import FakeBusinessCentral
from app.errors import ProblemError
from app.idempotency import InMemoryIdempotencyStore, get_idempotency_store, run_idempotent
from app.settings import API_KEY_HEADER, BASE_PATH, IDEMPOTENCY_HEADER, Settings

# ---------------------------------------------------------------- a throwaway operation to exercise the platform


class EchoIn(BaseModel):
    value: int


def _platform_app(fake_bc: FakeBusinessCentral, store: InMemoryIdempotencyStore):
    from app.main import create_app

    app = create_app(bc=fake_bc, idempotency=store)
    router = APIRouter()
    calls: list[int] = []

    @router.post("/__echo", status_code=201)
    async def echo(request: Request, body: EchoIn, store=Depends(get_idempotency_store)):
        async def run():
            calls.append(body.value)
            if body.value == 409:
                raise ProblemError(409, "Conflict on purpose.")
            if body.value == 503:
                return JSONResponse({"oops": True}, status_code=503)
            return JSONResponse({"value": body.value, "call": len(calls)}, status_code=201)

        return await run_idempotent(request, store, "echo", run)

    app.include_router(router, prefix=BASE_PATH)
    app.dependency_overrides[get_bc] = lambda: fake_bc
    return app, calls


@pytest.fixture
def platform(fake_bc, idempotency_store):
    app, calls = _platform_app(fake_bc, idempotency_store)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, calls


def _headers(auth_headers, key=None):
    return {**auth_headers, IDEMPOTENCY_HEADER: key or str(uuid.uuid4())}


# ---------------------------------------------------------------- authentication and problem details


def test_auth_missing_key_is_401_problem(platform):
    client, calls = platform
    response = client.post(f"{BASE_PATH}/__echo", json={"value": 1})
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["status"] == 401
    assert "detail" not in response.json()
    assert calls == []


def test_auth_runs_before_validation(platform):
    client, _ = platform
    response = client.post(f"{BASE_PATH}/__echo", content=b"not json", headers={API_KEY_HEADER: "wrong"})
    assert response.status_code == 401


def test_auth_accepts_either_active_key(platform, auth_headers):
    client, _ = platform
    for key in ("test-key-not-secret", "second-test-key-not-secret"):
        headers = {API_KEY_HEADER: key, IDEMPOTENCY_HEADER: str(uuid.uuid4())}
        assert client.post(f"{BASE_PATH}/__echo", json={"value": 1}, headers=headers).status_code == 201


def test_invalid_body_is_422_and_malformed_json_is_400(platform, auth_headers):
    client, calls = platform
    assert client.post(f"{BASE_PATH}/__echo", json={"value": "x"}, headers=_headers(auth_headers)).status_code == 422
    malformed = client.post(f"{BASE_PATH}/__echo", content=b"{", headers={**_headers(auth_headers), "content-type": "application/json"})
    assert malformed.status_code == 400
    assert calls == []


def test_unknown_route_is_404_problem(platform, auth_headers):
    client, _ = platform
    response = client.get(f"{BASE_PATH}/__nowhere", headers=auth_headers)
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/problem+json")


def test_oversized_body_is_413(platform, auth_headers, monkeypatch):
    client, _ = platform
    response = client.post(f"{BASE_PATH}/__echo", content=b"x" * (256 * 1024 + 1), headers=_headers(auth_headers))
    assert response.status_code == 413


def test_correlation_id_is_echoed(platform, auth_headers):
    client, _ = platform
    response = client.post(f"{BASE_PATH}/__echo", json={"value": 1}, headers={**_headers(auth_headers), "X-Correlation-Id": "abc-123"})
    assert response.headers["X-Correlation-Id"] == "abc-123"


def test_healthz_needs_no_key(platform):
    client, _ = platform
    assert client.get("/healthz").json() == {"status": "ok"}


# ---------------------------------------------------------------- idempotency


def test_idempotency_missing_key_is_400(platform, auth_headers):
    client, calls = platform
    response = client.post(f"{BASE_PATH}/__echo", json={"value": 1}, headers=auth_headers)
    assert response.status_code == 400
    assert calls == []


def test_idempotency_replays_identical_response(platform, auth_headers):
    client, calls = platform
    headers = _headers(auth_headers)
    first = client.post(f"{BASE_PATH}/__echo", json={"value": 7}, headers=headers)
    second = client.post(f"{BASE_PATH}/__echo", json={"value": 7}, headers=headers)
    assert first.status_code == second.status_code == 201
    assert first.content == second.content
    assert calls == [7]


def test_idempotency_same_key_different_body_is_422(platform, auth_headers):
    client, calls = platform
    headers = _headers(auth_headers)
    client.post(f"{BASE_PATH}/__echo", json={"value": 7}, headers=headers)
    assert client.post(f"{BASE_PATH}/__echo", json={"value": 8}, headers=headers).status_code == 422
    assert calls == [7]


def test_idempotency_stores_problems_but_not_5xx(platform, auth_headers):
    client, calls = platform
    conflict = _headers(auth_headers)
    assert client.post(f"{BASE_PATH}/__echo", json={"value": 409}, headers=conflict).status_code == 409
    assert client.post(f"{BASE_PATH}/__echo", json={"value": 409}, headers=conflict).status_code == 409
    unavailable = _headers(auth_headers)
    assert client.post(f"{BASE_PATH}/__echo", json={"value": 503}, headers=unavailable).status_code == 503
    assert client.post(f"{BASE_PATH}/__echo", json={"value": 503}, headers=unavailable).status_code == 503
    assert calls == [409, 503, 503]


def test_idempotency_in_progress_is_409(idempotency_store):
    async def scenario():
        assert await idempotency_store.claim("k", "fp") is None
        existing = await idempotency_store.claim("k", "fp")
        assert existing is not None and existing.state == "in_progress"

    asyncio.run(scenario())


# ---------------------------------------------------------------- Business Central client


def _settings(**overrides):
    values = dict(bc_tenant_id="tenant", bc_company_id="company", bc_backoff_base_s=0.001, bc_budget_s=5)
    values.update(overrides)
    return Settings(**values)


async def _token():
    return "test-token-not-secret"


def test_odata_filter_escapes_quotes():
    assert odata_filter({"number": "S-ORD'1", "partialShipping": True}) == "number eq 'S-ORD''1' and partialShipping eq true"


def test_bc_client_retries_then_succeeds():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) < 3:
            return httpx.Response(503 if len(seen) == 1 else 429, headers={"retry-after": "0"})
        return httpx.Response(200, json={"value": [{"number": "S-ORD101001"}]})

    bc = HttpBusinessCentral(_settings(), transport=httpx.MockTransport(handler), token_provider=_token)
    rows = asyncio.run(bc.list("salesOrders", where={"status": "Open"}, orderby="orderDate asc", top=5))
    assert rows == [{"number": "S-ORD101001"}]
    assert len(seen) == 3
    assert "status eq 'Open'" in seen[0].url.params["$filter"]
    assert seen[0].headers["Authorization"] == "Bearer test-token-not-secret"


def test_bc_client_gives_up_after_four_attempts():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(503)

    bc = HttpBusinessCentral(_settings(), transport=httpx.MockTransport(handler), token_provider=_token)
    with pytest.raises(BusinessCentralUnavailable) as error:
        asyncio.run(bc.get("salesOrders", "id-1"))
    assert error.value.attempts == 4
    assert len(seen) == 4


def test_bc_client_patch_sends_if_match_and_maps_412():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(412, text="stale")

    bc = HttpBusinessCentral(_settings(), transport=httpx.MockTransport(handler), token_provider=_token)
    with pytest.raises(BusinessCentralPreconditionFailed):
        asyncio.run(bc.patch("salesOrders", "id-1", {"externalDocumentNumber": "FAB-2026-000001"}, etag='W/"1"'))
    assert seen[0].headers["If-Match"] == 'W/"1"'


def test_bc_client_never_retries_an_uncertain_action():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        raise httpx.ReadTimeout("timed out", request=request)

    bc = HttpBusinessCentral(_settings(), transport=httpx.MockTransport(handler), token_provider=_token)
    with pytest.raises(BusinessCentralUncertain):
        asyncio.run(bc.action("salesOrders", "id-1", "shipAndInvoice"))
    assert len(seen) == 1
    assert seen[0].url.path.endswith("/salesOrders(id-1)/Microsoft.NAV.shipAndInvoice")


def test_bc_client_follows_next_links_for_nested_entities():
    def handler(request: httpx.Request) -> httpx.Response:
        if "skiptoken" in str(request.url):
            return httpx.Response(200, json={"value": [{"sequence": 20000}]})
        return httpx.Response(200, json={"value": [{"sequence": 10000}], "@odata.nextLink": str(request.url) + "?$skiptoken=2"})

    bc = HttpBusinessCentral(_settings(), transport=httpx.MockTransport(handler), token_provider=_token)
    rows = asyncio.run(bc.list("salesOrderLines", parent=("salesOrders", "id-1")))
    assert [r["sequence"] for r in rows] == [10000, 20000]


# ---------------------------------------------------------------- the fake enforces the real API's rules


def test_fake_rejects_unknown_properties(fake_bc):
    with pytest.raises(BusinessCentralError) as error:
        asyncio.run(fake_bc.list("salesOrders", where={"trackingNumber": "1Z999"}))
    assert error.value.status == 400


def test_fake_enforces_etags(fake_bc):
    order = fake_bc.order("S-ORD101001")
    asyncio.run(fake_bc.patch("salesOrders", order["id"], {"externalDocumentNumber": "FAB-2026-000002"}, etag=order["@odata.etag"]))
    with pytest.raises(BusinessCentralPreconditionFailed):
        asyncio.run(fake_bc.patch("salesOrders", order["id"], {"externalDocumentNumber": "X"}, etag='W/"1"'))


def test_fake_ship_and_invoice_posts_ship_quantities(fake_bc):
    order = fake_bc.order("S-ORD101013")
    line = fake_bc.lines("S-ORD101013")[0]
    parent = ("salesOrders", order["id"])
    asyncio.run(fake_bc.patch("salesOrderLines", line["id"], {"shipQuantity": 3}, etag=line["@odata.etag"], parent=parent))
    asyncio.run(fake_bc.action("salesOrders", order["id"], "shipAndInvoice"))
    assert fake_bc.lines("S-ORD101013")[0]["shippedQuantity"] == 3
    shipments = asyncio.run(fake_bc.list("salesShipments", where={"orderNumber": "S-ORD101013"}, orderby="number desc", top=1))
    assert shipments[0]["number"].startswith("S-SHP")


def test_fake_unavailable_reports_attempts(fake_bc):
    fake_bc.fail_with(503)
    with pytest.raises(BusinessCentralUnavailable):
        asyncio.run(fake_bc.list("salesOrders"))
    assert fake_bc.attempts == 4
