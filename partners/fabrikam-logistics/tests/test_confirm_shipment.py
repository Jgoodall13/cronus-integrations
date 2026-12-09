"""Shipment endpoint tests (testing-standards.md#required-tests)."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest

from app.settings import API_KEY_HEADER, BASE_PATH, IDEMPOTENCY_HEADER

_ACKED = "S-ORD101013"


def _body(quantity=1, shipment=1, line=10000, sku="1896-S"):
    return {
        "fabrikamShipmentId": f"FSH-2026-{shipment:06d}",
        "shippedAt": "2026-12-15T21:30:00Z",
        "carrier": {"code": "UPS", "service": "Ground"},
        "packages": [{"trackingNumber": "TEST-TRACKING-1", "weightLb": 1.5},
                     {"trackingNumber": "TEST-TRACKING-2"}],
        "lines": [{"lineNumber": line, "sku": sku, "quantityShipped": quantity}],
    }


def _post(client, auth_headers, body=None, *, order=_ACKED, key=None):
    return client.post(f"{BASE_PATH}/orders/{order}/shipments", json=_body() if body is None else body,
                       headers={**auth_headers, IDEMPOTENCY_HEADER: key or str(uuid4())})


def _problem(response, status):
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["status"] == status


def _actions(fake_bc):
    return [call for call in fake_bc.writes() if call.method == "action"]


def test_confirm_shipment_cert_05_partial_then_rest_same_day(client, fake_bc, auth_headers, monkeypatch):
    original_list = fake_bc.list
    lookups = []

    async def observe(entity, *args, **kwargs):
        if entity == "salesShipments":
            lookups.append(kwargs)
        return await original_list(entity, *args, **kwargs)

    monkeypatch.setattr(fake_bc, "list", observe)
    first = _post(client, auth_headers, _body(0.5))
    second = _post(client, auth_headers, _body(2.5, shipment=2))
    assert first.status_code == second.status_code == 201
    assert first.json() == {"orderNumber": _ACKED, "shipmentNumber": "S-SHP102001", "fullyShipped": False}
    assert second.json() == {"orderNumber": _ACKED, "shipmentNumber": "S-SHP102002", "fullyShipped": True}
    assert lookups and all(args["where"] == {"orderNumber": _ACKED}
                           and args["orderby"] == "number desc" and args["top"] == 1 for args in lookups)
    assert len(_actions(fake_bc)) == 2
    assert [call.args["changes"] for call in fake_bc.writes() if call.method == "patch"] == [
        {"shipQuantity": 0.5}, {"shipQuantity": 2.5},
    ]


@pytest.mark.parametrize("headers", [{}, {API_KEY_HEADER: "wrong-test-key-not-secret"}])
def test_confirm_shipment_cert_06_authentication_precedes_validation(client, fake_bc, headers):
    _problem(_post(client, headers, {}, key="bad-uuid"), 401)
    assert not fake_bc.calls


@pytest.mark.parametrize("change", [
    {"fabrikamShipmentId": "bad-id"}, {"shippedAt": "2026-12-15T21:30:00+01:00"},
    {"shippedAt": "2026-02-30T21:30:00Z"}, {"carrier": {"code": "OTHER"}},
    {"carrier": {"code": "UPS", "service": 4}}, {"packages": []}, {"lines": []},
    {"packages": [{"trackingNumber": "X" * 51}]},
    {"packages": [{"trackingNumber": "TEST-TRACKING", "weightLb": 0}]},
    {"lines": [{"lineNumber": 10000, "sku": "1896-S", "quantityShipped": 0}]},
    {"lines": [{"lineNumber": 10000, "sku": "1896-S", "quantityShipped": "1"}]},
])
def test_confirm_shipment_invalid_body(client, fake_bc, auth_headers, change):
    _problem(_post(client, auth_headers, {**_body(), **change}), 422)
    assert not fake_bc.calls


def test_confirm_shipment_invalid_idempotency_key(client, fake_bc, auth_headers):
    _problem(_post(client, auth_headers, key="bad-uuid"), 400)
    assert not fake_bc.calls


def test_confirm_shipment_unknown_order(client, fake_bc, auth_headers):
    _problem(_post(client, auth_headers, order="S-ORD999999"), 404)
    assert not fake_bc.writes()


@pytest.mark.parametrize("order", ["S-ORD101001", "S-ORD101005"])
def test_confirm_shipment_unacknowledged_order(client, fake_bc, auth_headers, order):
    _problem(_post(client, auth_headers, order=order), 409)
    assert not fake_bc.writes()


def test_confirm_shipment_overshipment(client, fake_bc, auth_headers):
    _problem(_post(client, auth_headers, _body(3.01)), 409)
    assert not fake_bc.writes()


def test_confirm_shipment_partial_prohibited(client, fake_bc, auth_headers):
    number = "S-ORD101010"
    fake_bc.order(number)["externalDocumentNumber"] = "FAB-2026-000010"
    _problem(_post(client, auth_headers, _body(sku="1906-S"), order=number), 409)
    assert not fake_bc.writes()


@pytest.mark.parametrize("sequence,sku", [(99999, "1896-S"), (10000, "1896-s"), (10000, "1896-S")])
def test_confirm_shipment_invalid_or_duplicate_line(client, fake_bc, auth_headers, sequence, sku):
    body = _body()
    body["lines"].append({"lineNumber": sequence, "sku": sku, "quantityShipped": 1})
    _problem(_post(client, auth_headers, body), 422)
    assert not fake_bc.writes()


def test_confirm_shipment_zeroes_omitted_line(client, fake_bc, auth_headers):
    number = "S-ORD101001"
    fake_bc.order(number)["externalDocumentNumber"] = "FAB-2026-000001"
    omitted = next(line for line in fake_bc.lines(number) if line["sequence"] == 30000)
    omitted["shipQuantity"] = 6
    response = _post(client, auth_headers, order=number)
    assert response.status_code == 201
    assert response.json()["fullyShipped"] is False
    writes = fake_bc.writes()
    assert any(call.id == omitted["id"] and call.args["changes"] == {"shipQuantity": 0}
               for call in writes[:-1] if call.method == "patch")
    assert writes[-1].method == "action"
    assert omitted["shippedQuantity"] == 0


def test_confirm_shipment_same_key_replay_and_mismatch(client, fake_bc, auth_headers):
    key = str(uuid4())
    first = _post(client, auth_headers, key=key)
    assert first.status_code == 201
    calls = list(fake_bc.calls)
    replay = _post(client, auth_headers, key=key)
    assert replay.status_code == 201 and replay.content == first.content
    _problem(_post(client, auth_headers, _body(2), key=key), 422)
    assert fake_bc.calls == calls
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_id_replay_with_new_key(client, fake_bc, auth_headers, monkeypatch):
    first = _post(client, auth_headers, _body(3))
    assert first.status_code == 201
    calls = list(fake_bc.calls)

    async def source_gone(*args, **kwargs):
        pytest.fail("A completed business replay must not look up the source order")

    monkeypatch.setattr(fake_bc, "list", source_gone)
    replay = _post(client, auth_headers, _body(3))
    assert replay.status_code == 201 and replay.content == first.content
    _problem(_post(client, auth_headers, _body(2)), 409)
    assert fake_bc.calls == calls


def test_confirm_shipment_concurrent_same_key(client, fake_bc, auth_headers, monkeypatch):
    started, release = Event(), Event()
    original = fake_bc.action

    async def pause(*args, **kwargs):
        started.set()
        assert await asyncio.to_thread(release.wait, 5)
        return await original(*args, **kwargs)

    monkeypatch.setattr(fake_bc, "action", pause)
    key = str(uuid4())
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_post, client, auth_headers, key=key)
        try:
            assert started.wait(5)
            _problem(_post(client, auth_headers, key=key), 409)
        finally:
            release.set()
        first = future.result(timeout=5)
    assert first.status_code == 201
    replay = _post(client, auth_headers, key=key)
    assert replay.status_code == 201 and replay.content == first.content
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_timeout_after_commit(client, fake_bc, auth_headers, monkeypatch):
    original_action = fake_bc.action
    original_list = fake_bc.list
    hide_next_document_read = False

    async def commit_then_timeout(*args, **kwargs):
        nonlocal hide_next_document_read
        await original_action(*args, **kwargs)
        hide_next_document_read = True
        raise TimeoutError

    async def delayed_visibility(entity, *args, **kwargs):
        nonlocal hide_next_document_read
        if entity == "salesShipments" and hide_next_document_read:
            hide_next_document_read = False
            return []
        return await original_list(entity, *args, **kwargs)

    monkeypatch.setattr(fake_bc, "action", commit_then_timeout)
    monkeypatch.setattr(fake_bc, "list", delayed_visibility)
    key = str(uuid4())
    _problem(_post(client, auth_headers, key=key), 503)
    writes = list(fake_bc.writes())
    _problem(_post(client, auth_headers, _body(shipment=2)), 503)
    recovered = _post(client, auth_headers, key=key)
    assert recovered.status_code == 201
    assert recovered.json() == {"orderNumber": _ACKED, "shipmentNumber": "S-SHP102001", "fullyShipped": False}
    assert fake_bc.writes() == writes and len(_actions(fake_bc)) == 1


def test_confirm_shipment_stale_line_revalidates_before_retry(client, fake_bc, auth_headers, monkeypatch):
    original = fake_bc.patch

    async def conflict(entity, line_id, changes, *, etag, parent):
        fake_bc.lines(_ACKED)[0]["shippedQuantity"] = 3
        return await original(entity, line_id, changes, etag="stale", parent=parent)

    monkeypatch.setattr(fake_bc, "patch", conflict)
    _problem(_post(client, auth_headers), 409)
    assert not _actions(fake_bc)
    assert sum(call.method == "list" and call.entity == "salesOrderLines" for call in fake_bc.calls) == 2


def test_confirm_shipment_business_central_unavailable(client, fake_bc, auth_headers):
    fake_bc.fail_with(503)
    _problem(_post(client, auth_headers), 503)
    assert fake_bc.attempts == 4
    assert not fake_bc.writes()
