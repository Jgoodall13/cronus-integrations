"""Acknowledgement certification and regressions (testing-standards.md#required-tests)."""

import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

import app.routes.acknowledge_order as route_module
from app.settings import API_KEY_HEADER, BASE_PATH, IDEMPOTENCY_HEADER

ORDER = "S-ORD101001"
REFERENCE = "FAB-2026-004211"
OTHER_REFERENCE = "FAB-2026-004212"
BODY = {"fabrikamOrderId": REFERENCE, "warehouseCode": "ATL1", "receivedAt": "2026-12-14T15:04:05Z"}
RESULT = {"orderNumber": ORDER, "fabrikamOrderId": REFERENCE, "status": "acknowledged"}


def _url(order=ORDER):
    return f"{BASE_PATH}/orders/{order}/acknowledgement"


def _headers(auth_headers):
    return {**auth_headers, IDEMPOTENCY_HEADER: str(uuid.uuid4())}


def _assert_problem(response, status):
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    problem = response.json()
    assert problem["status"] == status
    assert problem["type"]
    assert problem["title"]


def _assert_replay(first, second):
    assert second.status_code == first.status_code
    assert second.headers["content-type"] == first.headers["content-type"]
    assert second.content == first.content


def test_acknowledge_order_cert_02_success_excludes_order_from_ready(client, fake_bc, auth_headers):
    before = client.get(f"{BASE_PATH}/orders?status=ready", headers=auth_headers)
    assert before.status_code == 200
    assert ORDER in {order["orderNumber"] for order in before.json()["orders"]}
    record = fake_bc.order(ORDER)
    order_id, etag = record["id"], record["@odata.etag"]
    response = client.post(
        _url(), json={**BODY, "futureOptionalField": True}, headers=_headers(auth_headers)
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == RESULT
    assert fake_bc.order(ORDER)["externalDocumentNumber"] == REFERENCE
    (write,) = fake_bc.writes()
    assert write.method == "patch"
    assert write.entity == "salesOrders"
    assert write.id == order_id
    assert write.args["changes"] == {"externalDocumentNumber": REFERENCE}
    assert fake_bc.order(ORDER)["@odata.etag"] != etag
    assert any(call.method == "list" and call.entity == "salesOrders"
               and call.args.get("where") == {"number": ORDER} for call in fake_bc.calls)
    after = client.get(f"{BASE_PATH}/orders?status=ready", headers=auth_headers)
    assert after.status_code == 200
    assert {order["orderNumber"] for order in after.json()["orders"]} == {"S-ORD101010"}


def test_acknowledge_order_cert_03_replay(client, fake_bc, auth_headers):
    headers = _headers(auth_headers)
    first = client.post(_url(), json=BODY, headers=headers)
    assert first.status_code == 200
    calls = list(fake_bc.calls)
    _assert_replay(first, client.post(_url(), json=BODY, headers=headers))
    assert fake_bc.calls == calls
    assert len(fake_bc.writes()) == 1


def test_acknowledge_order_fresh_key_same_reference(client, fake_bc, auth_headers):
    first = client.post(_url(), json=BODY, headers=_headers(auth_headers))
    assert first.status_code == 200
    body = {"fabrikamOrderId": REFERENCE, "receivedAt": "2026-12-14T15:04:06+00:00"}
    second = client.post(_url(), json=body, headers=_headers(auth_headers))
    assert second.status_code == 200
    assert second.json() == RESULT
    assert len(fake_bc.writes()) == 1


@pytest.mark.parametrize(
    ("order", "stored"), [("S-ORD101005", "Y-3"), ("S-ORD101013", "FAB-2026-000001")]
)
def test_acknowledge_order_cert_04_conflict(client, fake_bc, auth_headers, order, stored):
    headers = _headers(auth_headers)
    first = client.post(_url(order), json=BODY, headers=headers)
    _assert_problem(first, 409)
    calls = list(fake_bc.calls)
    _assert_replay(first, client.post(_url(order), json=BODY, headers=headers))
    assert fake_bc.calls == calls
    assert fake_bc.order(order)["externalDocumentNumber"] == stored
    assert fake_bc.writes() == []


@pytest.mark.parametrize("credentials", [{}, {API_KEY_HEADER: "wrong-test-key"}])
def test_acknowledge_order_cert_06_authentication_first(client, fake_bc, credentials):
    response = client.post(_url("invalid"), content="{", headers=credentials)
    _assert_problem(response, 401)
    assert fake_bc.calls == []


def test_acknowledge_order_same_key_changed_body(client, fake_bc, auth_headers):
    headers = _headers(auth_headers)
    assert client.post(_url(), json=BODY, headers=headers).status_code == 200
    calls = list(fake_bc.calls)
    response = client.post(_url(), json={**BODY, "fabrikamOrderId": OTHER_REFERENCE}, headers=headers)
    _assert_problem(response, 422)
    assert fake_bc.calls == calls
    assert len(fake_bc.writes()) == 1
    assert fake_bc.order(ORDER)["externalDocumentNumber"] == REFERENCE


def test_acknowledge_order_concurrent_replay(client, fake_bc, auth_headers, monkeypatch):
    entered = Event()
    release = Event()
    patch = fake_bc.patch
    headers = _headers(auth_headers)

    async def paused_patch(*args, **kwargs):
        entered.set()
        assert await asyncio.to_thread(release.wait, 10)
        return await patch(*args, **kwargs)

    def post():
        return client.post(_url(), json=BODY, headers=headers)

    monkeypatch.setattr(fake_bc, "patch", paused_patch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(post)
        try:
            assert entered.wait(5)
            calls = list(fake_bc.calls)
            _assert_problem(pool.submit(post).result(timeout=5), 409)
            assert fake_bc.calls == calls
            assert fake_bc.writes() == []
        finally:
            release.set()
        first = pending.result(timeout=5)
    assert first.status_code == 200
    calls = list(fake_bc.calls)
    _assert_replay(first, post())
    assert fake_bc.calls == calls
    assert len(fake_bc.writes()) == 1


@pytest.mark.parametrize("concurrent_reference", ["", REFERENCE, "Y-3"])
def test_acknowledge_order_stale_etag(client, fake_bc, auth_headers, monkeypatch, concurrent_reference):
    patch = fake_bc.patch
    attempted_etags = []
    successful_ack_writes = []

    async def racing_patch(entity, record_id, changes, *, etag):
        attempted_etags.append(etag)
        if len(attempted_etags) == 1:
            await patch(entity, record_id, {
                "requestedDeliveryDate": "2026-12-16",
                "externalDocumentNumber": concurrent_reference,
            }, etag=etag)
        result = await patch(entity, record_id, changes, etag=etag)
        successful_ack_writes.append(changes)
        return result

    monkeypatch.setattr(fake_bc, "patch", racing_patch)
    response = client.post(_url(), json=BODY, headers=_headers(auth_headers))
    assert sum(call.method == "get" and call.entity == "salesOrders"
               and call.id == fake_bc.order(ORDER)["id"] for call in fake_bc.calls) == 1
    if concurrent_reference == "Y-3":
        _assert_problem(response, 409)
    else:
        assert response.status_code == 200
        assert response.json() == RESULT
    assert fake_bc.order(ORDER)["externalDocumentNumber"] == (concurrent_reference or REFERENCE)
    if concurrent_reference == "":
        assert len(attempted_etags) == 2 and attempted_etags[0] != attempted_etags[1]
        assert successful_ack_writes == [{"externalDocumentNumber": REFERENCE}]
    else:
        assert len(attempted_etags) == 1
        assert successful_ack_writes == []


def test_acknowledge_order_unknown_order(client, fake_bc, auth_headers):
    response = client.post(_url("S-ORD199999"), json=BODY, headers=_headers(auth_headers))
    _assert_problem(response, 404)
    assert fake_bc.writes() == []


@pytest.mark.parametrize("body", [
    {}, {**BODY, "fabrikamOrderId": "NOT-A-FAB-ID"}, {**BODY, "warehouseCode": None},
    {**BODY, "warehouseCode": "A" * 11}, {**BODY, "warehouseCode": 123},
    {**BODY, "receivedAt": "2026-12-14T15:04:05-05:00"},
    {**BODY, "receivedAt": "2026-02-30T15:04:05Z"}, {**BODY, "receivedAt": 1797260645},
    {**BODY, "receivedAt": "2026-12-14"}, [],
    {"fabrikam_order_id": REFERENCE, "receivedAt": BODY["receivedAt"]},
    {"fabrikamOrderId": REFERENCE, "received_at": BODY["receivedAt"]},
])
def test_acknowledge_order_invalid_body(client, fake_bc, auth_headers, body):
    _assert_problem(client.post(_url(), json=body, headers=_headers(auth_headers)), 422)
    assert fake_bc.calls == []


def test_acknowledge_order_malformed_requests(client, fake_bc, auth_headers):
    _assert_problem(client.post(_url(), json=BODY, headers=auth_headers), 400)
    _assert_problem(client.post(_url(), json=BODY, headers={
        **auth_headers, IDEMPOTENCY_HEADER: "not-a-uuid",
    }), 400)
    _assert_problem(client.post(_url("not-an-order"), json=BODY, headers=_headers(auth_headers)), 400)
    _assert_problem(client.post(_url(), content="{}", headers={
        **_headers(auth_headers), "Content-Type": "text/plain",
    }), 400)
    _assert_problem(client.post(_url(), content="{", headers={
        **_headers(auth_headers), "Content-Type": "application/json; charset=utf-8",
    }), 400)
    assert fake_bc.calls == []


def test_acknowledge_order_body_cap(client, fake_bc, auth_headers):
    response = client.post(_url(), json={**BODY, "unknown": "x" * (256 * 1024)},
                           headers=_headers(auth_headers))
    _assert_problem(response, 413)
    assert fake_bc.calls == []


def test_acknowledge_order_bc_unavailable(client, fake_bc, auth_headers):
    fake_bc.fail_with(503)
    _assert_problem(client.post(_url(), json=BODY, headers=_headers(auth_headers)), 503)
    assert fake_bc.attempts == 4
    assert fake_bc.writes() == []


def test_acknowledge_order_deadline(client, fake_bc, auth_headers, monkeypatch):
    async def slow_list(*args, **kwargs):
        await asyncio.sleep(2)

    monkeypatch.setattr(fake_bc, "list", slow_list)
    monkeypatch.setattr(route_module, "_WORK_BUDGET_SECONDS", 0.05)
    _assert_problem(client.post(_url(), json=BODY, headers=_headers(auth_headers)), 503)
    assert fake_bc.writes() == []
