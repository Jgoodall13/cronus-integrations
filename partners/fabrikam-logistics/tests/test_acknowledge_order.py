"""Certification and write assertions (testing-standards.md#required-tests)."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest

from app.bc_client import BusinessCentralUncertain, BusinessCentralUnavailable
from app.erp.acknowledge_order import has_confirmed_acknowledgement
from app.routes import acknowledge_order as acknowledgement_route
from app.settings import API_KEY_HEADER, BASE_PATH, IDEMPOTENCY_HEADER

ORDER = "S-ORD101001"
REF = "FAB-2026-004211"
BODY = {"fabrikamOrderId": REF, "warehouseCode": "ATL1", "receivedAt": "2026-12-14T15:04:05Z"}


@pytest.fixture(autouse=True)
def isolate_acknowledgement_evidence(monkeypatch):
    from app.erp import acknowledge_order as erp
    monkeypatch.setattr(erp, "_evidence", {})


def _url(order=ORDER):
    return f"{BASE_PATH}/orders/{order}/acknowledgement"


def _headers(auth_headers):
    return {**auth_headers, IDEMPOTENCY_HEADER: str(uuid4())}


def _problem(response, status):
    assert response.status_code == status
    assert response.headers["content-type"].split(";")[0] == "application/problem+json"
    assert response.json()["status"] == status


class LostPatchResponse(BusinessCentralUncertain):
    def __init__(self):
        Exception.__init__(self, "Simulated loss of PATCH response")


def test_acknowledge_order_cert_02(client, fake_bc, auth_headers):
    ready_url = f"{BASE_PATH}/orders?status=ready"
    assert ORDER in {row["orderNumber"] for row in client.get(ready_url, headers=auth_headers).json()["orders"]}
    response = client.post(_url(), headers=_headers(auth_headers), json={**BODY, "futureField": {"ignored": True}})
    assert response.status_code == 200
    assert response.json() == {"orderNumber": ORDER, "fabrikamOrderId": REF, "status": "acknowledged"}
    write, = fake_bc.writes()
    assert write.method == "patch"
    assert write.id == fake_bc.order(ORDER)["id"]
    assert write.args["changes"] == {"externalDocumentNumber": REF}
    ready = client.get(ready_url, headers=auth_headers)
    assert ready.status_code == 200
    assert ORDER not in {row["orderNumber"] for row in ready.json()["orders"]}


def test_acknowledge_order_cert_03_replay(client, fake_bc, auth_headers):
    headers = _headers(auth_headers)
    first = client.post(_url(), headers=headers, json=BODY)
    count = len(fake_bc.calls)
    replay = client.post(_url(), headers=headers, json=BODY)
    assert first.status_code == replay.status_code == 200
    assert replay.headers["content-type"] == first.headers["content-type"]
    assert replay.content == first.content
    assert len(fake_bc.calls) == count
    assert len(fake_bc.writes()) == 1


def test_acknowledge_order_concurrent_duplicate(client, fake_bc, auth_headers, monkeypatch):
    entered, release = Event(), Event()
    patch = fake_bc.patch

    async def paused_patch(*args, **kwargs):
        entered.set()
        assert await asyncio.to_thread(release.wait, 5)
        return await patch(*args, **kwargs)

    monkeypatch.setattr(fake_bc, "patch", paused_patch)
    headers = _headers(auth_headers)
    with client, ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(client.post, _url(), headers=headers, json=BODY)
        try:
            assert entered.wait(5)
            _problem(client.post(_url(), headers=headers, json=BODY), 409)
            assert not fake_bc.writes()
        finally:
            release.set()
        original = first.result(timeout=5)
        replay = client.post(_url(), headers=headers, json=BODY)
    assert original.status_code == replay.status_code == 200
    assert original.content == replay.content
    assert len(fake_bc.writes()) == 1


def test_acknowledge_order_cert_04_conflict(client, fake_bc, auth_headers):
    for order, original in [("S-ORD101013", "FAB-2026-000001"), ("S-ORD101005", "Y-3")]:
        _problem(client.post(_url(order), headers=_headers(auth_headers), json=BODY), 409)
        assert fake_bc.order(order)["externalDocumentNumber"] == original
    assert not fake_bc.writes()


def test_acknowledge_order_same_reference_confirms_provenance(client, fake_bc, auth_headers):
    order, reference = "S-ORD101013", "FAB-2026-000001"
    order_id = fake_bc.order(order)["id"]
    for _ in range(2):
        response = client.post(_url(order), headers=_headers(auth_headers), json={**BODY, "fabrikamOrderId": reference})
        assert response.status_code == 200
        assert response.json()["status"] == "acknowledged"
    assert has_confirmed_acknowledgement(order, order_id, reference)
    assert not has_confirmed_acknowledgement(order, order_id, REF)
    assert not fake_bc.writes()


@pytest.mark.parametrize("headers", [{}, {API_KEY_HEADER: "wrong-test-key"}])
def test_acknowledge_order_cert_06_auth_first(client, fake_bc, headers):
    _problem(client.post(_url("bad!"), headers=headers, content=b"not JSON"), 401)
    assert not fake_bc.calls


@pytest.mark.parametrize("change", [
    {"fabrikamOrderId": "bad"}, {"warehouseCode": "X" * 11}, {"warehouseCode": None},
    {"receivedAt": "2026-12-14T15:04:05+01:00"}, {"receivedAt": "2026-02-30T15:04:05Z"},
])
def test_acknowledge_order_invalid_body(client, fake_bc, auth_headers, change):
    _problem(client.post(_url(), headers=_headers(auth_headers), json={**BODY, **change}), 422)
    assert not fake_bc.calls


def test_acknowledge_order_malformed_request(client, fake_bc, auth_headers):
    headers = _headers(auth_headers)
    _problem(client.post(_url(), headers=auth_headers, json=BODY), 400)
    _problem(client.post(_url(), headers={**headers, IDEMPOTENCY_HEADER: "bad"}, json=BODY), 400)
    _problem(client.post(_url("bad!"), headers=headers, json=BODY), 400)
    _problem(client.post(_url(), headers=headers, content=b"{}"), 400)
    _problem(client.post(_url(), headers={**headers, "Content-Type": "application/json"}, content=b"{"), 400)
    assert not fake_bc.calls


def test_acknowledge_order_body_limit(client, fake_bc, auth_headers):
    response = client.post(_url(), headers=_headers(auth_headers), json={**BODY, "ignored": "x" * (256 * 1024)})
    _problem(response, 413)
    assert not fake_bc.calls


def test_acknowledge_order_unknown_order_replays_problem(client, fake_bc, auth_headers):
    headers = _headers(auth_headers)
    first = client.post(_url("S-ORD999999"), headers=headers, json=BODY)
    _problem(first, 404)
    count = len(fake_bc.calls)
    replay = client.post(_url("S-ORD999999"), headers=headers, json=BODY)
    _problem(replay, 404)
    assert replay.content == first.content
    assert len(fake_bc.calls) == count
    assert not fake_bc.writes()


def test_acknowledge_order_same_key_different_body(client, fake_bc, auth_headers):
    headers = _headers(auth_headers)
    assert client.post(_url(), headers=headers, json=BODY).status_code == 200
    count = len(fake_bc.calls)
    _problem(client.post(_url(), headers=headers, json={**BODY, "warehouseCode": "ATL2"}), 422)
    assert len(fake_bc.calls) == count
    assert len(fake_bc.writes()) == 1


@pytest.mark.parametrize("replacement", ["", REF, "Y-3"])
def test_acknowledge_order_stale_etag(client, fake_bc, auth_headers, monkeypatch, replacement):
    patch = fake_bc.patch
    attempts = 0

    async def stale_first(entity, order_id, changes, *, etag):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            fake_bc.order(ORDER)["externalDocumentNumber"] = replacement
            etag = "stale-test-etag"
        return await patch(entity, order_id, changes, etag=etag)

    monkeypatch.setattr(fake_bc, "patch", stale_first)
    response = client.post(_url(), headers=_headers(auth_headers), json=BODY)
    assert any(call.method == "get" for call in fake_bc.calls)
    assert attempts == (2 if replacement == "" else 1)
    if replacement == "Y-3":
        _problem(response, 409)
    else:
        assert response.status_code == 200
    assert fake_bc.order(ORDER)["externalDocumentNumber"] == (replacement or REF)


@pytest.mark.parametrize("commits", [True, False])
def test_acknowledge_order_uncertain_patch(client, fake_bc, auth_headers, monkeypatch, commits):
    patch = fake_bc.patch
    attempts = 0

    async def lose_response(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if commits:
            await patch(*args, **kwargs)
        raise LostPatchResponse()

    monkeypatch.setattr(fake_bc, "patch", lose_response)
    response = client.post(_url(), headers=_headers(auth_headers), json=BODY)
    assert [call.method for call in fake_bc.calls].count("get") == 1
    assert attempts == 1
    assert len(fake_bc.writes()) == int(commits)
    if commits:
        assert response.status_code == 200
        assert fake_bc.order(ORDER)["externalDocumentNumber"] == REF
    else:
        _problem(response, 503)
        assert fake_bc.order(ORDER)["externalDocumentNumber"] == ""
        _problem(client.post(_url(), headers=_headers(auth_headers), json=BODY), 503)
        _problem(client.post(_url(), headers=_headers(auth_headers), json={**BODY, "fabrikamOrderId": "FAB-2026-004212"}), 503)
        assert attempts == 1
        fake_bc.order(ORDER)["externalDocumentNumber"] = REF  # Simulate delayed visibility.
        assert client.post(_url(), headers=_headers(auth_headers), json=BODY).status_code == 200
        assert attempts == 1


def test_acknowledge_order_deadline_interrupted_patch(client, fake_bc, auth_headers, monkeypatch):
    monkeypatch.setattr(acknowledgement_route, "_ACK_TIMEOUT_SECONDS", 0.05)
    attempts = 0

    async def slow_patch(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(5)

    monkeypatch.setattr(fake_bc, "patch", slow_patch)
    headers = _headers(auth_headers)
    _problem(client.post(_url(), headers=headers, json=BODY), 503)
    monkeypatch.setattr(acknowledgement_route, "_ACK_TIMEOUT_SECONDS", 5)
    _problem(client.post(_url(), headers=headers, json=BODY), 503)
    assert attempts == 1
    fake_bc.order(ORDER)["externalDocumentNumber"] = REF
    assert client.post(_url(), headers=headers, json=BODY).status_code == 200
    assert attempts == 1


def test_acknowledge_order_committed_before_reconciliation_failure(client, fake_bc, auth_headers, monkeypatch):
    patch = fake_bc.patch

    async def lose_response(*args, **kwargs):
        await patch(*args, **kwargs)
        raise LostPatchResponse()

    async def fail_get(*args, **kwargs):
        raise BusinessCentralUnavailable(attempts=4)

    headers = _headers(auth_headers)
    with monkeypatch.context() as faults:
        faults.setattr(fake_bc, "patch", lose_response)
        faults.setattr(fake_bc, "get", fail_get)
        _problem(client.post(_url(), headers=headers, json=BODY), 503)
    assert client.post(_url(), headers=headers, json=BODY).status_code == 200
    assert len(fake_bc.writes()) == 1


def test_acknowledge_order_bc_unavailable(client, fake_bc, auth_headers):
    fake_bc.fail_with(503)
    _problem(client.post(_url(), headers=_headers(auth_headers), json=BODY), 503)
    assert fake_bc.attempts == 4
    assert not fake_bc.writes()
