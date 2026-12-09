"""Shipment contract and posting recovery (testing-standards.md#required-tests)."""

import asyncio
from uuid import uuid4

import pytest

import app.routes.confirm_shipment as route_module
from app.bc_client import (
    BusinessCentralError,
    BusinessCentralPreconditionFailed,
    BusinessCentralUnavailable,
    BusinessCentralUncertain,
)
from app.settings import API_KEY_HEADER, BASE_PATH, IDEMPOTENCY_HEADER

ACKNOWLEDGED = "S-ORD101013"
MULTI_LINE = "S-ORD101001"


def _body(*, shipment_id="FSH-2026-118204", lines=None):
    return {
        "fabrikamShipmentId": shipment_id,
        "shippedAt": "2026-12-15T21:30:00Z",
        "carrier": {"code": "UPS", "service": "Ground", "futureField": True},
        "packages": [{"trackingNumber": "1ZFAB0000000000001", "weightLb": 12.5, "futureField": True}],
        "lines": lines if lines is not None else [_line()],
        "futureField": True,
    }


def _line(quantity=1, *, number=10000, sku="1896-S"):
    return {"lineNumber": number, "sku": sku, "quantityShipped": quantity, "futureField": True}


def _post(client, auth_headers, body=None, *, order=ACKNOWLEDGED, key=None):
    return client.post(f"{BASE_PATH}/orders/{order}/shipments", json=_body() if body is None else body,
                       headers={**auth_headers, IDEMPOTENCY_HEADER: str(uuid4()) if key is None else key})


def _problem(response, status):
    assert response.status_code == status, response.text
    assert response.headers["content-type"].split(";")[0] == "application/problem+json"
    assert response.json()["status"] == status


def _ack(fake_bc, number):
    fake_bc.order(number)["externalDocumentNumber"] = "FAB-2026-004211"


def _actions(fake_bc):
    return [call for call in fake_bc.writes() if call.method == "action"]


def test_confirm_shipment_cert_05_partial_then_remaining_same_day(client, auth_headers, fake_bc):
    first = _post(client, auth_headers, _body(lines=[_line(0.5)]))
    assert first.status_code == 201, first.text
    assert first.json() == {"orderNumber": ACKNOWLEDGED, "shipmentNumber": "S-SHP102001", "fullyShipped": False}
    second = _post(client, auth_headers, _body(shipment_id="FSH-2026-118205", lines=[_line(2.5)]))
    assert second.status_code == 201, second.text
    assert second.json() == {"orderNumber": ACKNOWLEDGED, "shipmentNumber": "S-SHP102002", "fullyShipped": True}
    assert len(_actions(fake_bc)) == 2
    patches = [c.args["changes"] for c in fake_bc.writes() if c.method == "patch"]
    assert patches == [{"shipQuantity": 0.5}, {"shipQuantity": 2.5}]


@pytest.mark.parametrize("headers", [{}, {API_KEY_HEADER: "wrong-test-key"}])
def test_confirm_shipment_cert_06_authentication_first(client, fake_bc, headers):
    _problem(_post(client, headers, {}, order="invalid", key="not-a-uuid"), 401)
    assert not fake_bc.calls


@pytest.mark.parametrize("changes", [
    {"fabrikamShipmentId": "not-a-shipment"}, {"shippedAt": "2026-12-15T21:30:00+01:00"},
    {"shippedAt": "2026-02-30T21:30:00Z"}, {"carrier": {"code": "OTHER"}},
    {"carrier": {"code": "UPS", "service": False}}, {"packages": []},
    {"packages": [{"trackingNumber": "x" * 51}]}, {"packages": [{"weightLb": 1}]},
    {"packages": [{"trackingNumber": "1Z", "weightLb": 0}]},
    {"packages": [{"trackingNumber": "1Z", "weightLb": "1"}]},
    {"lines": []}, {"lines": [_line(0)]}, {"lines": [_line(True)]}, {"lines": [_line("1")]},
    {"lines": [_line(number="10000")]}, {"lines": [_line(), _line()]},
])
def test_confirm_shipment_invalid_body(client, auth_headers, fake_bc, changes):
    _problem(_post(client, auth_headers, {**_body(), **changes}), 422)
    assert not fake_bc.calls


@pytest.mark.parametrize(("container", "alias", "python_name"), [
    (None, "fabrikamShipmentId", "fabrikam_shipment_id"),
    (None, "shippedAt", "shipped_at"),
    ("packages", "trackingNumber", "tracking_number"),
    ("lines", "lineNumber", "line_number"),
    ("lines", "quantityShipped", "quantity_shipped"),
])
def test_confirm_shipment_requires_wire_aliases(client, auth_headers, fake_bc, container, alias, python_name):
    body = _body()
    target = body if container is None else body[container][0]
    target[python_name] = target.pop(alias)
    _problem(_post(client, auth_headers, body), 422)
    assert not fake_bc.calls


def test_confirm_shipment_invalid_body_participates_in_replay(client, auth_headers, fake_bc):
    key = str(uuid4())
    invalid = _body(lines=[])
    first = _post(client, auth_headers, invalid, key=key)
    _problem(first, 422)
    replay = _post(client, auth_headers, invalid, key=key)
    assert (replay.status_code, replay.content) == (422, first.content)
    _problem(_post(client, auth_headers, key=key), 422)
    assert not fake_bc.calls


def test_confirm_shipment_json_and_uuid_required(client, auth_headers, fake_bc):
    url = f"{BASE_PATH}/orders/{ACKNOWLEDGED}/shipments"
    _problem(client.post(url, json=_body(), headers=auth_headers), 400)
    _problem(_post(client, auth_headers, key="invalid"), 400)
    _problem(_post(client, auth_headers, order="invalid"), 400)
    headers = {**auth_headers, IDEMPOTENCY_HEADER: str(uuid4()), "Content-Type": "application/json"}
    _problem(client.post(url, headers=headers, content="{"), 400)
    _problem(client.post(url, headers={**headers, IDEMPOTENCY_HEADER: str(uuid4()),
                                     "Content-Type": "text/plain"}, content="{}"), 422)
    assert not fake_bc.calls


@pytest.mark.parametrize(("number", "status"), [("S-ORD109999", 404), (MULTI_LINE, 409), ("S-ORD101005", 409)])
def test_confirm_shipment_missing_or_unacknowledged(client, auth_headers, fake_bc, number, status):
    _problem(_post(client, auth_headers, order=number), status)
    assert not fake_bc.writes()


@pytest.mark.parametrize("line", [_line(number=20000), _line(sku="wrong-sku"), _line(number=99999)])
def test_confirm_shipment_invalid_order_line(client, auth_headers, fake_bc, line):
    _ack(fake_bc, MULTI_LINE)
    _problem(_post(client, auth_headers, _body(lines=[line]), order=MULTI_LINE), 422)
    assert not fake_bc.writes()


def test_confirm_shipment_overshipment(client, auth_headers, fake_bc):
    _ack(fake_bc, MULTI_LINE)
    _problem(_post(client, auth_headers, _body(lines=[_line(3)]), order=MULTI_LINE), 409)
    assert not fake_bc.writes()


def test_confirm_shipment_disallowed_partial(client, auth_headers, fake_bc):
    _ack(fake_bc, MULTI_LINE)
    fake_bc.order(MULTI_LINE)["partialShipping"] = False
    _problem(_post(client, auth_headers, _body(lines=[_line(2)]), order=MULTI_LINE), 409)
    assert not fake_bc.writes()


def test_confirm_shipment_zeroes_omitted_staged_line(client, auth_headers, fake_bc):
    _ack(fake_bc, MULTI_LINE)
    omitted = next(line for line in fake_bc.lines(MULTI_LINE) if line["sequence"] == 30000)
    omitted["shipQuantity"] = 5
    response = _post(client, auth_headers, order=MULTI_LINE)
    assert response.status_code == 201, response.text
    assert response.json()["fullyShipped"] is False
    assert any(call.method == "patch" and call.id == omitted["id"] and call.args["changes"] == {"shipQuantity": 0}
               for call in fake_bc.writes())
    assert omitted["shippedQuantity"] == 0


def test_confirm_shipment_uuid_replay_and_changed_body(client, auth_headers, fake_bc):
    key = str(uuid4())
    first = _post(client, auth_headers, key=key)
    assert first.status_code == 201, first.text
    calls = list(fake_bc.calls)
    repeated = _post(client, auth_headers, key=key)
    assert (repeated.status_code, repeated.content) == (201, first.content)
    _problem(_post(client, auth_headers, _body(lines=[_line(2)]), key=key), 422)
    assert fake_bc.calls == calls
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_business_id_cannot_cross_orders(client, auth_headers, fake_bc):
    _ack(fake_bc, MULTI_LINE)
    first = _post(client, auth_headers)
    assert first.status_code == 201, first.text
    calls = list(fake_bc.calls)
    conflict = _post(client, auth_headers, order=MULTI_LINE)
    _problem(conflict, 409)
    assert ACKNOWLEDGED not in conflict.text
    assert first.json()["shipmentNumber"] not in conflict.text
    assert "fullyShipped" not in conflict.text
    assert fake_bc.calls == calls
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_new_uuid_duplicate_after_order_closes(client, auth_headers, fake_bc, monkeypatch):
    original_list = fake_bc.list
    posted = False
    original_action = fake_bc.action

    async def action(*args, **kwargs):
        nonlocal posted
        await original_action(*args, **kwargs)
        posted = True

    async def list_orders(entity, *args, **kwargs):
        if posted and entity == "salesOrders":
            return []
        return await original_list(entity, *args, **kwargs)

    monkeypatch.setattr(fake_bc, "action", action)
    monkeypatch.setattr(fake_bc, "list", list_orders)
    first = _post(client, auth_headers, _body(lines=[_line(3)]))
    assert first.status_code == 201, first.text
    assert first.json()["fullyShipped"] is True
    calls = list(fake_bc.calls)
    duplicate = _post(client, auth_headers)
    assert (duplicate.status_code, duplicate.content) == (201, first.content)
    assert fake_bc.calls == calls
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_bc_unavailable(client, auth_headers, fake_bc):
    fake_bc.fail_with(503)
    _problem(_post(client, auth_headers), 503)
    assert fake_bc.attempts == 4
    assert not fake_bc.writes()


def test_confirm_shipment_verification_read_outage_is_retryable(client, auth_headers, fake_bc, monkeypatch):
    original_list = fake_bc.list
    outage = True
    verification_failures = 0

    async def list_rows(entity, **kwargs):
        nonlocal verification_failures
        if outage and entity == "salesOrderLines" and fake_bc.writes():
            verification_failures += 1
            raise BusinessCentralUnavailable(attempts=4)
        return await original_list(entity, **kwargs)

    monkeypatch.setattr(fake_bc, "list", list_rows)
    key = str(uuid4())
    _problem(_post(client, auth_headers, key=key), 503)
    assert verification_failures == 1
    assert [call.method for call in fake_bc.writes()] == ["patch"]
    outage = False
    retry = _post(client, auth_headers, key=key)
    assert retry.status_code == 201, retry.text
    assert retry.json()["shipmentNumber"] == "S-SHP102001"
    assert len(_actions(fake_bc)) == 1


@pytest.mark.parametrize("conflict", ["once", "twice", "balance_changed"])
def test_confirm_shipment_etag_conflict(client, auth_headers, fake_bc, monkeypatch, conflict):
    original_patch = fake_bc.patch
    tries = 0

    async def patch(*args, **kwargs):
        nonlocal tries
        tries += 1
        if tries == 1 and conflict == "balance_changed":
            fake_bc.lines(ACKNOWLEDGED)[0]["shippedQuantity"] = 3
        if tries == 1 or conflict == "twice":
            raise BusinessCentralPreconditionFailed.__new__(BusinessCentralPreconditionFailed)
        return await original_patch(*args, **kwargs)

    monkeypatch.setattr(fake_bc, "patch", patch)
    response = _post(client, auth_headers)
    assert tries == (1 if conflict == "balance_changed" else 2)
    assert sum(c.method == "list" and c.entity == "salesOrderLines" for c in fake_bc.calls) >= 2
    if conflict == "once":
        assert response.status_code == 201, response.text
        assert len(_actions(fake_bc)) == 1
    else:
        _problem(response, 409)
        assert not fake_bc.writes()


def test_confirm_shipment_confirmed_post_lookup_recovery(client, auth_headers, fake_bc, monkeypatch):
    original_action, original_list = fake_bc.action, fake_bc.list
    hide_document = True
    posted = False

    async def action(*args, **kwargs):
        nonlocal posted
        await original_action(*args, **kwargs)
        posted = True

    async def list_rows(entity, *args, **kwargs):
        rows = await original_list(entity, *args, **kwargs)
        if entity == "salesShipments" and posted and hide_document:
            return []
        return rows

    monkeypatch.setattr(fake_bc, "action", action)
    monkeypatch.setattr(fake_bc, "list", list_rows)
    key = str(uuid4())
    _problem(_post(client, auth_headers, key=key), 503)
    writes = list(fake_bc.writes())
    _problem(_post(client, auth_headers, _body(shipment_id="FSH-2026-118205")), 503)
    hide_document = False
    retry = _post(client, auth_headers, key=key)
    assert retry.status_code == 201, retry.text
    assert retry.json()["shipmentNumber"] == "S-SHP102001"
    assert fake_bc.writes() == writes
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_definite_action_rejection_can_retry(client, auth_headers, fake_bc, monkeypatch):
    class RejectedAction(BusinessCentralError):
        status = 400

    original_action = fake_bc.action
    attempts = 0

    async def action(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RejectedAction.__new__(RejectedAction)
        return await original_action(*args, **kwargs)

    monkeypatch.setattr(fake_bc, "action", action)
    key = str(uuid4())
    _problem(_post(client, auth_headers, key=key), 502)
    assert not _actions(fake_bc)
    assert _post(client, auth_headers, key=key).status_code == 201
    assert attempts == 2
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_uncertain_staging_never_writes_again(client, auth_headers, fake_bc, monkeypatch):
    original_patch = fake_bc.patch
    attempts = 0

    async def patch(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        await original_patch(*args, **kwargs)
        raise BusinessCentralUncertain.__new__(BusinessCentralUncertain)

    monkeypatch.setattr(fake_bc, "patch", patch)
    key = str(uuid4())
    _problem(_post(client, auth_headers, key=key), 503)
    calls = list(fake_bc.calls)
    _problem(_post(client, auth_headers, key=key), 503)
    _problem(_post(client, auth_headers, _body(shipment_id="FSH-2026-118205")), 503)
    assert fake_bc.calls == calls
    assert attempts == 1
    assert not _actions(fake_bc)


@pytest.mark.parametrize("deadline", [False, True])
def test_confirm_shipment_ambiguous_action_never_posts_again(client, auth_headers, fake_bc, monkeypatch, deadline):
    original_action = fake_bc.action

    async def action(*args, **kwargs):
        await original_action(*args, **kwargs)
        if deadline:
            await asyncio.sleep(2)
        raise BusinessCentralUncertain.__new__(BusinessCentralUncertain)

    monkeypatch.setattr(fake_bc, "action", action)
    key = str(uuid4())
    with monkeypatch.context() as budget:
        if deadline:
            budget.setattr(route_module, "_WORK_BUDGET_SECONDS", 0.1)
        _problem(_post(client, auth_headers, key=key), 503)
    calls = list(fake_bc.calls)
    _problem(_post(client, auth_headers, key=key), 503)
    _problem(_post(client, auth_headers, _body(shipment_id="FSH-2026-118205")), 503)
    assert fake_bc.calls == calls
    assert len(_actions(fake_bc)) == 1
