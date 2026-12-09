"""Shipment endpoint tests (testing-standards.md#required-tests)."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest

from app.bc_client import BusinessCentralUnavailable
from app.erp import acknowledge_order as acknowledgement_erp
from app.settings import API_KEY_HEADER, BASE_PATH, IDEMPOTENCY_HEADER

_ACKED = "S-ORD101013"


@pytest.fixture(autouse=True)
def isolate_shipment_acknowledgement_evidence(monkeypatch):
    monkeypatch.setattr(acknowledgement_erp, "_evidence", {})


@pytest.fixture
def acknowledge(client, fake_bc, auth_headers):
    def confirm(order=_ACKED, reference="FAB-2026-000001"):
        response = client.post(
            f"{BASE_PATH}/orders/{order}/acknowledgement",
            json={"fabrikamOrderId": reference, "receivedAt": "2026-12-14T15:04:05Z"},
            headers={**auth_headers, IDEMPOTENCY_HEADER: str(uuid4())},
        )
        assert response.status_code == 200, response.text
        fake_bc.calls.clear()
    return confirm


@pytest.fixture
def acknowledged_order(acknowledge):
    acknowledge()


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


@pytest.mark.usefixtures("acknowledged_order")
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


@pytest.mark.parametrize("container, wire, python_name", [
    (None, "fabrikamShipmentId", "fabrikam_shipment_id"),
    ("lines", "quantityShipped", "quantity_shipped"),
    ("packages", "trackingNumber", "tracking_number"),
])
def test_confirm_shipment_rejects_python_names_for_required_fields(client, fake_bc, auth_headers, container, wire, python_name):
    body = _body()
    fields = body if container is None else body[container][0]
    fields[python_name] = fields.pop(wire)
    _problem(_post(client, auth_headers, body), 422)
    assert not fake_bc.calls


def test_confirm_shipment_invalid_idempotency_key(client, fake_bc, auth_headers):
    _problem(_post(client, auth_headers, key="bad-uuid"), 400)
    assert not fake_bc.calls


def test_confirm_shipment_unknown_order(client, fake_bc, auth_headers):
    _problem(_post(client, auth_headers, order="S-ORD999999"), 404)
    assert not fake_bc.writes()


@pytest.mark.parametrize("order", ["S-ORD101001", "S-ORD101005", _ACKED])
def test_confirm_shipment_unacknowledged_order(client, fake_bc, auth_headers, order):
    _problem(_post(client, auth_headers, order=order), 409)
    assert not fake_bc.writes()


@pytest.mark.usefixtures("acknowledged_order")
def test_confirm_shipment_changed_reference_invalidates_provenance(client, fake_bc, auth_headers):
    fake_bc.order(_ACKED)["externalDocumentNumber"] = "FAB-2026-000002"
    _problem(_post(client, auth_headers), 409)
    assert not fake_bc.writes()


@pytest.mark.usefixtures("acknowledged_order")
def test_confirm_shipment_overshipment(client, fake_bc, auth_headers):
    _problem(_post(client, auth_headers, _body(3.01)), 409)
    assert not fake_bc.writes()


def test_confirm_shipment_partial_prohibited(client, fake_bc, auth_headers, acknowledge):
    number = "S-ORD101010"
    acknowledge(number, "FAB-2026-000010")
    _problem(_post(client, auth_headers, _body(sku="1906-S"), order=number), 409)
    assert not fake_bc.writes()


@pytest.mark.usefixtures("acknowledged_order")
@pytest.mark.parametrize("sequence,sku", [(99999, "1896-S"), (10000, "1896-s"), (10000, "1896-S")])
def test_confirm_shipment_invalid_or_duplicate_line(client, fake_bc, auth_headers, sequence, sku):
    body = _body()
    body["lines"].append({"lineNumber": sequence, "sku": sku, "quantityShipped": 1})
    _problem(_post(client, auth_headers, body), 422)
    assert not fake_bc.writes()


def test_confirm_shipment_zeroes_omitted_line(client, fake_bc, auth_headers, acknowledge):
    number = "S-ORD101001"
    acknowledge(number)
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


@pytest.mark.usefixtures("acknowledged_order")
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


@pytest.mark.usefixtures("acknowledged_order")
def test_confirm_shipment_id_replay_with_new_key(client, fake_bc, auth_headers, monkeypatch):
    first = _post(client, auth_headers, _body(3))
    assert first.status_code == 201
    calls = list(fake_bc.calls)

    async def source_gone(*args, **kwargs):
        pytest.fail("A completed business replay must not look up the source order")

    monkeypatch.setattr(fake_bc, "list", source_gone)
    equivalent = dict(reversed(list(_body(3.0).items())))
    equivalent["shippedAt"] = "2026-12-15t21:30:00.000+00:00"
    equivalent["futureField"] = {"ignored": True}
    equivalent["lines"][0]["quantity_shipped"] = 99
    equivalent["packages"][1]["weight_lb"] = "ignored"
    replay = _post(client, auth_headers, equivalent)
    assert replay.status_code == 201 and replay.content == first.content
    _problem(_post(client, auth_headers, _body(2)), 409)
    assert fake_bc.calls == calls


@pytest.mark.usefixtures("acknowledged_order")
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


@pytest.mark.usefixtures("acknowledged_order")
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


@pytest.mark.usefixtures("acknowledged_order")
@pytest.mark.parametrize("commits", [True, False])
def test_confirm_shipment_reconciles_uncertain_staging_without_repatch(client, fake_bc, auth_headers, monkeypatch, commits):
    original = fake_bc.patch
    attempts = 0

    async def lose_patch_response(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if commits:
            await original(*args, **kwargs)
        raise TimeoutError

    monkeypatch.setattr(fake_bc, "patch", lose_patch_response)
    key = str(uuid4())
    _problem(_post(client, auth_headers, key=key), 503)
    assert not _actions(fake_bc)
    before = len(fake_bc.calls)
    retry = _post(client, auth_headers, key=key)
    assert any(call.entity == "salesOrderLines" and call.method == "list" for call in fake_bc.calls[before:])
    assert attempts == 1
    if commits:
        assert retry.status_code == 201
        assert len(_actions(fake_bc)) == 1
    else:
        _problem(retry, 503)
        _problem(_post(client, auth_headers, _body(shipment=2)), 503)
        assert not _actions(fake_bc)
        assert attempts == 1


@pytest.mark.usefixtures("acknowledged_order")
def test_confirm_shipment_stale_line_revalidates_before_retry(client, fake_bc, auth_headers, monkeypatch):
    original = fake_bc.patch

    async def conflict(entity, line_id, changes, *, etag, parent):
        fake_bc.lines(_ACKED)[0]["shippedQuantity"] = 3
        return await original(entity, line_id, changes, etag="stale", parent=parent)

    monkeypatch.setattr(fake_bc, "patch", conflict)
    _problem(_post(client, auth_headers), 409)
    assert not _actions(fake_bc)
    assert sum(call.method == "list" and call.entity == "salesOrderLines" for call in fake_bc.calls) == 2


@pytest.mark.parametrize("restorable", [True, False])
def test_confirm_shipment_later_412_restores_or_blocks(client, fake_bc, auth_headers, acknowledge, monkeypatch, restorable):
    number = "S-ORD101001"
    acknowledge(number)
    first, second = [row for row in fake_bc.lines(number) if row["lineType"] == "Item"]
    first["shipQuantity"] = 2
    original = fake_bc.patch
    conflicts = 0

    async def conflict(entity, line_id, changes, *, etag, parent):
        nonlocal conflicts
        if line_id == second["id"]:
            assert first["shipQuantity"] == 1
            conflicts += 1
            if not restorable:
                second["shippedQuantity"] = 1
            etag = "stale"
        return await original(entity, line_id, changes, etag=etag, parent=parent)

    monkeypatch.setattr(fake_bc, "patch", conflict)
    body = _body()
    body["lines"].append({"lineNumber": 30000, "sku": "1900-S", "quantityShipped": 1})
    _problem(_post(client, auth_headers, body, order=number), 409 if restorable else 503)
    assert not _actions(fake_bc)
    if restorable:
        assert conflicts == 2 and first["shipQuantity"] == 2
    else:
        assert conflicts == 1 and first["shipQuantity"] == 1
        _problem(_post(client, auth_headers, _body(shipment=2), order=number), 503)
        assert not _actions(fake_bc)


def _two_line_shipment(fake_bc, acknowledge):
    number = "S-ORD101001"
    acknowledge(number)
    first, second = [row for row in fake_bc.lines(number) if row["lineType"] == "Item"]
    first["shipQuantity"] = 2
    second["shipQuantity"] = 0
    body = _body()
    body["lines"].append({"lineNumber": 30000, "sku": "1900-S", "quantityShipped": 1})
    return number, first, second, body


@pytest.mark.parametrize("fail_second", [False, True])
def test_confirm_shipment_definitive_patch_failure_allows_retry(client, fake_bc, auth_headers, acknowledge, monkeypatch, fail_second):
    number, first, second, body = _two_line_shipment(fake_bc, acknowledge)
    original = fake_bc.patch
    rejected = False
    rejected_line = second if fail_second else first

    async def reject_once(entity, line_id, changes, *, etag, parent):
        nonlocal rejected
        if not rejected and line_id == rejected_line["id"]:
            rejected = True
            assert first["shipQuantity"] == (1 if fail_second else 2)
            raise BusinessCentralUnavailable(attempts=4)
        return await original(entity, line_id, changes, etag=etag, parent=parent)

    monkeypatch.setattr(fake_bc, "patch", reject_once)
    key = str(uuid4())
    _problem(_post(client, auth_headers, body, order=number, key=key), 503)
    assert rejected and not _actions(fake_bc)
    assert (first["shipQuantity"], second["shipQuantity"]) == (2, 0)
    assert _post(client, auth_headers, body, order=number, key=key).status_code == 201
    assert len(_actions(fake_bc)) == 1


@pytest.mark.parametrize("safe", [True, False])
def test_confirm_shipment_rollback_412_revalidates_before_retry(client, fake_bc, auth_headers, acknowledge, monkeypatch, safe):
    number, first, second, body = _two_line_shipment(fake_bc, acknowledge)
    original = fake_bc.patch
    rollback_etags = []
    rejected_staging = False

    async def conflict(entity, line_id, changes, *, etag, parent):
        nonlocal rejected_staging
        if line_id == second["id"] and not rejected_staging:
            rejected_staging = True
            etag = "stale"
        elif line_id == first["id"] and changes == {"shipQuantity": 2}:
            rollback_etags.append(etag)
            if len(rollback_etags) == 1:
                first["@odata.etag"] = "W/\"changed-before-rollback\""
                if not safe:
                    first["shippedQuantity"] += 1
        return await original(entity, line_id, changes, etag=etag, parent=parent)

    monkeypatch.setattr(fake_bc, "patch", conflict)
    response = _post(client, auth_headers, body, order=number)
    if safe:
        assert response.status_code == 201
        assert len(rollback_etags) == 2 and rollback_etags[0] != rollback_etags[1]
        assert len(_actions(fake_bc)) == 1
    else:
        _problem(response, 503)
        _problem(_post(client, auth_headers, body, order=number), 503)
        assert len(rollback_etags) == 1 and not _actions(fake_bc)


@pytest.mark.parametrize("baseline_unchanged", [True, False])
def test_confirm_shipment_lost_final_rollback_response(client, fake_bc, auth_headers, acknowledge, monkeypatch, baseline_unchanged):
    number, first, second, body = _two_line_shipment(fake_bc, acknowledge)
    original = fake_bc.patch
    rejected_staging = False
    rollback_attempts = 0

    async def lose_rollback_response(entity, line_id, changes, *, etag, parent):
        nonlocal rejected_staging, rollback_attempts
        if line_id == second["id"] and not rejected_staging:
            rejected_staging = True
            etag = "stale"
        result = await original(entity, line_id, changes, etag=etag, parent=parent)
        if line_id == first["id"] and changes == {"shipQuantity": 2}:
            rollback_attempts += 1
            raise TimeoutError
        return result

    monkeypatch.setattr(fake_bc, "patch", lose_rollback_response)
    key = str(uuid4())
    _problem(_post(client, auth_headers, body, order=number, key=key), 503)
    assert (first["shipQuantity"], second["shipQuantity"]) == (2, 0)
    assert rollback_attempts == 1 and not _actions(fake_bc)
    if not baseline_unchanged:
        second["shippedQuantity"] += 1
    retry = _post(client, auth_headers, body, order=number, key=key)
    if baseline_unchanged:
        assert retry.status_code == 201
        assert len(_actions(fake_bc)) == 1
    else:
        _problem(retry, 503)
        assert not _actions(fake_bc)
    assert rollback_attempts == 1


def test_confirm_shipment_business_central_unavailable(client, fake_bc, auth_headers):
    fake_bc.fail_with(503)
    _problem(_post(client, auth_headers), 503)
    assert fake_bc.attempts == 4
    assert not fake_bc.writes()
