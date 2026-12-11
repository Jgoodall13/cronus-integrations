"""Shipment certification and recovery tests (testing-standards.md#required-tests)."""

import asyncio
import json
from decimal import Decimal
from uuid import uuid4

import pytest

from app.bc_client import BusinessCentralError, BusinessCentralUncertain
from app.erp.confirm_shipment import ShipmentLine, ShipmentServices, ShipmentResult, Tracking, confirm_shipment
from app.routes import confirm_shipment as shipment_route
from app.routes.confirm_shipment import get_shipment_services
from app.settings import API_KEY_HEADER, BASE_PATH, IDEMPOTENCY_HEADER

ORDER = 'S-ORD101013'
SHIPMENT = 'FSH-2026-000001'


@pytest.fixture(autouse=True)
def shipment_services(client, monkeypatch):
    """Test doubles for the deployment's state and approved custom AL bindings."""
    results, pending, prepared, attached = {}, {}, {}, {}

    async def result_for(shipment_id):
        return results.get(shipment_id)

    async def pending_for(order_number):
        return pending.get(order_number)

    async def reserve(attempt):
        if (attempt.shipment_id in results or attempt.order_number in pending
                or any(row.shipment_id == attempt.shipment_id for row in pending.values())):
            return False
        pending[attempt.order_number] = attempt
        return True

    async def release(attempt):
        assert pending.pop(attempt.order_number) == attempt

    async def finish(attempt, result):
        assert pending.pop(attempt.order_number) == attempt
        results[attempt.shipment_id] = result

    async def prepare_tracking(bc, attempt, tracking):
        prepared[attempt.token] = tracking

    async def attach_tracking(bc, attempt, number):
        attached[number] = prepared[attempt.token]

    services = ShipmentServices(result_for, pending_for, reserve, release, finish,
                                prepare_tracking, attach_tracking)
    monkeypatch.setitem(client.app.dependency_overrides, get_shipment_services, lambda: services)
    return services, attached


def _body(quantity=3, shipment_id=SHIPMENT):
    return {
        'fabrikamShipmentId': shipment_id, 'shippedAt': '2026-12-15T21:30:00Z',
        'carrier': {'code': 'UPS', 'service': 'Ground'},
        'packages': [{'trackingNumber': 'TEST-001', 'weightLb': 12.5}, {'trackingNumber': 'TEST-002'}],
        'lines': [{'lineNumber': 10000, 'sku': '1896-S', 'quantityShipped': quantity}],
    }


def _post(client, headers, body, order=ORDER, key=None):
    return client.post(f'{BASE_PATH}/orders/{order}/shipments', json=body,
                       headers={**headers, IDEMPOTENCY_HEADER: key or str(uuid4())})


def _problem(response, status):
    assert response.status_code == status, response.text
    assert response.headers['content-type'].startswith('application/problem+json')
    assert response.json()['status'] == status


def _actions(fake_bc):
    return [call for call in fake_bc.writes() if call.method == 'action']


def test_confirm_shipment_cert_05_partial_then_rest(client, fake_bc, auth_headers, shipment_services):
    first = _post(client, auth_headers, _body(1.25))
    second = _post(client, auth_headers, _body(1.75, 'FSH-2026-000002'))
    assert first.status_code == second.status_code == 201
    assert first.json() == {'orderNumber': ORDER, 'shipmentNumber': 'S-SHP102001', 'fullyShipped': False}
    assert second.json() == {'orderNumber': ORDER, 'shipmentNumber': 'S-SHP102002', 'fullyShipped': True}
    assert len(_actions(fake_bc)) == 2
    _, attached = shipment_services
    assert list(attached.values()) == [Tracking('UPS', 'Ground', ('TEST-001', 'TEST-002'))] * 2
    lookups = [call for call in fake_bc.calls if call.method == 'list' and call.entity == 'salesShipments']
    assert len(lookups) == 4
    assert all(call.args['where'] == {'orderNumber': ORDER} for call in lookups)


@pytest.mark.parametrize('headers', [{}, {API_KEY_HEADER: 'wrong-test-key'}])
def test_confirm_shipment_cert_06_auth_first(client, fake_bc, headers):
    _problem(_post(client, headers, {}, order='lowercase', key='not-a-uuid'), 401)
    assert not fake_bc.calls


@pytest.mark.parametrize('field,value', [
    ('carrier', {'code': 'OTHER'}), ('packages', []),
    ('packages', [{'trackingNumber': 'TEST-001'}, {'trackingNumber': 'X' * 51}]),
    ('packages', [{'trackingNumber': 'TEST-001', 'weightLb': 0}]),
    ('packages', [{'trackingNumber': 'TEST-001', 'weightLb': True}]),
    ('shippedAt', '2026-12-15T21:30:00+01:00'), ('fabrikamShipmentId', 'bad'),
    ('lines', [{'lineNumber': 10000, 'sku': '1896-S', 'quantityShipped': '1'}]),
    ('lines', [{'lineNumber': 10000, 'sku': '1896-S', 'quantityShipped': True}]),
    ('lines', [{'lineNumber': 10000, 'sku': '1896-S', 'quantityShipped': 0}]),
])
def test_confirm_shipment_invalid_body(client, fake_bc, auth_headers, field, value):
    _problem(_post(client, auth_headers, {**_body(), field: value}), 422)
    assert not fake_bc.calls


def test_confirm_shipment_invalid_body_reserves_key(client, fake_bc, auth_headers):
    key = str(uuid4())
    invalid = {**_body(), 'packages': []}
    original = _post(client, auth_headers, invalid, key=key)
    _problem(original, 422)
    replay = _post(client, auth_headers, invalid, key=key)
    assert (replay.status_code, replay.content) == (422, original.content)
    _problem(_post(client, auth_headers, _body(), key=key), 422)
    assert not fake_bc.calls


def test_confirm_shipment_decimal_is_not_rounded_before_balance_check(client, fake_bc, auth_headers):
    body = json.dumps(_body()).replace('"quantityShipped": 3', '"quantityShipped": 3.000000000000000001')
    response = client.post(
        f'{BASE_PATH}/orders/{ORDER}/shipments', content=body,
        headers={**auth_headers, IDEMPOTENCY_HEADER: str(uuid4()), 'Content-Type': 'application/json'},
    )
    _problem(response, 409)
    assert not fake_bc.writes()


def test_confirm_shipment_malformed_transport(client, fake_bc, auth_headers):
    url = f'{BASE_PATH}/orders/{ORDER}/shipments'
    _problem(client.post(url, headers=auth_headers, json=_body()), 400)
    _problem(_post(client, auth_headers, _body(), key='bad'), 400)
    _problem(_post(client, auth_headers, _body(), order='lowercase'), 400)
    headers = {**auth_headers, IDEMPOTENCY_HEADER: str(uuid4())}
    _problem(client.post(url, headers={**headers, 'Content-Type': 'application/json'}, content='{'), 400)
    _problem(client.post(url, headers={**headers, 'Content-Type': 'text/plain'}, content='{}'), 400)
    assert not fake_bc.calls


def test_confirm_shipment_unknown_order(client, fake_bc, auth_headers):
    _problem(_post(client, auth_headers, _body(), order='S-ORD999999'), 404)
    assert not fake_bc.writes()


@pytest.mark.parametrize('order', ['S-ORD101001', 'S-ORD101005'])
def test_confirm_shipment_unacknowledged(client, fake_bc, auth_headers, order):
    _problem(_post(client, auth_headers, _body(1), order=order), 409)
    assert not fake_bc.writes()


def test_confirm_shipment_overshipment(client, fake_bc, auth_headers):
    _problem(_post(client, auth_headers, _body(3.01)), 409)
    assert not fake_bc.writes()


def test_confirm_shipment_nonpartial_checks_omitted_items(client, fake_bc, auth_headers):
    order = 'S-ORD101001'
    fake_bc.order(order).update(externalDocumentNumber='FAB-2026-000001', partialShipping=False)
    _problem(_post(client, auth_headers, _body(2), order=order), 409)
    assert not fake_bc.writes()


@pytest.mark.parametrize('number,sku', [(10000, 'WRONG'), (99999, '1896-S'), (20000, '1896-S')])
def test_confirm_shipment_line_mismatch(client, fake_bc, auth_headers, number, sku):
    order = 'S-ORD101001'
    fake_bc.order(order)['externalDocumentNumber'] = 'FAB-2026-000001'
    body = _body(1)
    body['lines'].append({'lineNumber': number, 'sku': sku, 'quantityShipped': 1})
    _problem(_post(client, auth_headers, body, order=order), 422)
    assert not fake_bc.writes()


def test_confirm_shipment_zeroes_omitted_lines(client, fake_bc, auth_headers):
    order = 'S-ORD101001'
    fake_bc.order(order)['externalDocumentNumber'] = 'FAB-2026-000001'
    chair = next(line for line in fake_bc.lines(order) if line['sequence'] == 30000)
    chair['shipQuantity'] = 6
    response = _post(client, auth_headers, _body(2), order=order)
    assert response.status_code == 201 and not response.json()['fullyShipped']
    assert any(call.method == 'patch' and call.id == chair['id'] and call.args['changes'] == {'shipQuantity': 0}
               for call in fake_bc.writes())
    assert next(line for line in fake_bc.lines(order) if line['sequence'] == 30000)['shippedQuantity'] == 0


def test_confirm_shipment_replays_same_key_and_same_id(client, fake_bc, auth_headers, monkeypatch):
    key = str(uuid4())
    first = _post(client, auth_headers, _body(), key=key)
    assert first.status_code == 201
    calls = list(fake_bc.calls)

    async def inaccessible(*args, **kwargs):
        pytest.fail('Replay must not query the ERP')

    monkeypatch.setattr(fake_bc, 'list', inaccessible)
    for retry_key in (key, str(uuid4())):
        replay = _post(client, auth_headers, _body(), key=retry_key)
        assert (replay.status_code, replay.content) == (201, first.content)
    _problem(_post(client, auth_headers, _body(1), key=key), 422)
    assert fake_bc.calls == calls
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_rejects_id_from_another_order(client, fake_bc, auth_headers):
    first = _post(client, auth_headers, _body())
    assert first.status_code == 201
    calls = list(fake_bc.calls)
    conflict = _post(client, auth_headers, _body(), order='S-ORD101001')
    _problem(conflict, 409)
    assert first.json()['shipmentNumber'] not in conflict.text
    assert ORDER not in conflict.text
    assert fake_bc.calls == calls


def test_confirm_shipment_checks_order_after_reservation_collision(
    client, fake_bc, auth_headers, shipment_services, monkeypatch,
):
    services, _ = shipment_services
    result = None

    async def result_for(shipment_id):
        assert shipment_id == SHIPMENT
        return result

    async def reserve(attempt):
        nonlocal result
        result = ShipmentResult('S-ORD101001', 'S-SHP102099', True)
        return False

    from dataclasses import replace

    competing = replace(services, result_for=result_for, reserve=reserve)
    monkeypatch.setitem(client.app.dependency_overrides, get_shipment_services, lambda: competing)
    response = _post(client, auth_headers, _body())
    _problem(response, 409)
    assert 'S-SHP102099' not in response.text
    assert not fake_bc.writes()


def test_confirm_shipment_unavailable(client, fake_bc, auth_headers):
    fake_bc.fail_with(503)
    _problem(_post(client, auth_headers, _body()), 503)
    assert fake_bc.attempts == 4
    assert not fake_bc.writes()


class _Timeout(BusinessCentralUncertain):
    def __init__(self):
        Exception.__init__(self, 'simulated lost write reply')


@pytest.mark.parametrize('readback_fails', [False, True])
def test_confirm_shipment_unverified_staging_blocks_retries(
    client, fake_bc, auth_headers, monkeypatch, readback_fails,
):
    attempts = []

    async def uncertain_patch(*args, **kwargs):
        attempts.append(args)
        raise _Timeout()

    async def unavailable_read(*args, **kwargs):
        raise BusinessCentralUnavailable(attempts=4)

    monkeypatch.setattr(fake_bc, 'patch', uncertain_patch)
    if readback_fails:
        monkeypatch.setattr(fake_bc, 'get', unavailable_read)
    key = str(uuid4())
    _problem(_post(client, auth_headers, _body(1.25), key=key), 503)
    calls = list(fake_bc.calls)
    _problem(_post(client, auth_headers, _body(1.25), key=key), 503)
    _problem(_post(client, auth_headers, _body(1, 'FSH-2026-000002')), 503)
    assert len(attempts) == 1
    assert fake_bc.calls == calls
    assert not _actions(fake_bc)


def test_confirm_shipment_definite_posting_rejection_releases_claim(client, fake_bc, auth_headers, monkeypatch):
    class Rejected(BusinessCentralError):
        status = 400

        def __init__(self):
            Exception.__init__(self, 'ERP-only rejection detail')

    async def reject(*args):
        raise Rejected()

    key = str(uuid4())
    with monkeypatch.context() as patch:
        patch.setattr(fake_bc, 'action', reject)
        response = _post(client, auth_headers, _body(), key=key)
    _problem(response, 502)
    assert 'ERP-only rejection detail' not in response.text
    assert not _actions(fake_bc)
    assert _post(client, auth_headers, _body(), key=key).status_code == 201
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_request_deadline_keeps_pending_claim(client, fake_bc, auth_headers, monkeypatch):
    attempts = []

    async def slow_post(*args):
        attempts.append(args)
        await asyncio.sleep(60)

    monkeypatch.setattr(fake_bc, 'action', slow_post)
    key = str(uuid4())
    with monkeypatch.context() as patch:
        patch.setattr(shipment_route, '_WORK_BUDGET_SECONDS', 0.2)
        _problem(_post(client, auth_headers, _body(), key=key), 503)
    assert len(attempts) == 1
    calls = list(fake_bc.calls)
    _problem(_post(client, auth_headers, _body(), key=key), 503)
    _problem(_post(client, auth_headers, _body(1, 'FSH-2026-000002')), 503)
    assert len(attempts) == 1
    assert fake_bc.calls == calls


def test_confirm_shipment_timeout_before_commit_blocks_order(client, fake_bc, auth_headers, monkeypatch):
    attempts = []

    async def timeout(*args):
        attempts.append(args)
        raise _Timeout()

    monkeypatch.setattr(fake_bc, 'action', timeout)
    key = str(uuid4())
    _problem(_post(client, auth_headers, _body(), key=key), 503)
    writes = list(fake_bc.writes())
    _problem(_post(client, auth_headers, _body(), key=key), 503)
    _problem(_post(client, auth_headers, _body(1, 'FSH-2026-000002')), 503)
    assert len(attempts) == 1
    assert fake_bc.writes() == writes


def test_confirm_shipment_timeout_after_commit_reconciles(client, fake_bc, auth_headers, monkeypatch):
    post = fake_bc.action

    async def commit_then_timeout(*args):
        await post(*args)
        raise _Timeout()

    monkeypatch.setattr(fake_bc, 'action', commit_then_timeout)
    first = _post(client, auth_headers, _body())
    assert first.status_code == 201 and first.json()['fullyShipped']
    assert _post(client, auth_headers, _body()).json() == first.json()
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_concurrent_same_id(fake_bc, shipment_services, monkeypatch):
    services, _ = shipment_services
    post = fake_bc.action

    async def scenario():
        entered, resume = asyncio.Event(), asyncio.Event()

        async def gated_post(*args):
            entered.set()
            await resume.wait()
            await post(*args)

        monkeypatch.setattr(fake_bc, 'action', gated_post)
        args = (fake_bc, services, ORDER, SHIPMENT, (ShipmentLine(10000, '1896-S', Decimal(3)),),
                Tracking('UPS', None, ('TEST-001',)))
        first = asyncio.create_task(confirm_shipment(*args))
        await entered.wait()
        calls = list(fake_bc.calls)
        second = asyncio.create_task(confirm_shipment(*args))
        await asyncio.sleep(0)
        assert not second.done() and fake_bc.calls == calls
        resume.set()
        assert await first == await second

    asyncio.run(asyncio.wait_for(scenario(), 2))
    assert len(_actions(fake_bc)) == 1
