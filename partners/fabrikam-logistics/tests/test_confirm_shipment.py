"""Shipment contract tests (testing-standards.md#required-tests)."""

import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest

from app.bc_client import BusinessCentralNotFound, BusinessCentralUncertain
from app.erp.confirm_shipment import ShipmentLine, Tracking, confirm_shipment
from app.errors import ProblemError
from app.routes import confirm_shipment as shipment_route
from app.routes.confirm_shipment import get_shipment_services
from app.settings import API_KEY_HEADER, BASE_PATH, IDEMPOTENCY_HEADER


ORDER = 'S-ORD101013'


class TestServices:
    __test__ = False

    def __init__(self):
        self.jobs = {}
        self.tracking = {}

    def shipment_key(self, order_number, shipment_id):
        return shipment_id  # Test namespace only; not a production policy decision.

    def normalize(self, lines):
        by_sequence = {line.sequence: line for line in lines}
        if len(by_sequence) != len(lines):
            raise ProblemError(422, 'A line must not be repeated.')
        return by_sequence

    def stageable(self, line_type):
        return line_type != 'Comment'

    async def lookup(self, key):
        return self.jobs.get(key)

    async def pending(self, order_number):
        return next((job for job in self.jobs.values()
                     if job.order_number == order_number and job.phase != 'complete'), None)

    async def reserve(self, job):
        if job.key in self.jobs or await self.pending(job.order_number):
            return False
        self.jobs[job.key] = job
        return True

    async def save(self, job):
        self.jobs[job.key] = job

    async def record_tracking(self, bc, document_id, tracking):
        self.tracking[document_id] = tracking


@pytest.fixture(autouse=True)
def shipment_services(client):
    services = TestServices()
    client.app.dependency_overrides[get_shipment_services] = lambda: services
    yield services
    client.app.dependency_overrides.pop(get_shipment_services, None)


def _body(quantity=1, shipment=1, *, sku='1896-S'):
    return {
        'fabrikamShipmentId': f'FSH-2026-{shipment:06d}', 'shippedAt': '2026-12-15T21:30:00Z',
        'carrier': {'code': 'UPS', 'service': None},
        'packages': [{'trackingNumber': 'TEST-1', 'weightLb': 12.5}, {'trackingNumber': 'TEST-2'}],
        'lines': [{'lineNumber': 10000, 'sku': sku, 'quantityShipped': quantity}],
    }


def _post(client, auth_headers, body, order=ORDER, *, key=None):
    return client.post(f'{BASE_PATH}/orders/{order}/shipments', json=body,
                       headers={**auth_headers, IDEMPOTENCY_HEADER: key or str(uuid4())})


def _problem(response, status):
    assert response.status_code == status
    assert response.headers['content-type'].startswith('application/problem+json')
    assert response.json()['status'] == status


def _actions(bc):
    return [call for call in bc.writes() if call.method == 'action']


def test_confirm_shipment_cert_05(client, fake_bc, auth_headers, shipment_services):
    first = _post(client, auth_headers, _body(1.25))
    second = _post(client, auth_headers, _body(1.75, 2))
    assert first.status_code == second.status_code == 201
    assert first.json() == {'orderNumber': ORDER, 'shipmentNumber': 'S-SHP102001', 'fullyShipped': False}
    assert second.json() == {'orderNumber': ORDER, 'shipmentNumber': 'S-SHP102002', 'fullyShipped': True}
    assert [call.method for call in fake_bc.writes()] == ['patch', 'action', 'patch', 'action']
    assert len(shipment_services.tracking) == 2
    assert all(t == Tracking('UPS', None, ('TEST-1', 'TEST-2')) for t in shipment_services.tracking.values())
    assert all(set(c.args['changes']) == {'shipQuantity'} for c in fake_bc.writes() if c.method == 'patch')


def test_confirm_shipment_final_posting_removes_order(client, fake_bc, auth_headers, shipment_services, monkeypatch):
    original_action, original_list = fake_bc.action, fake_bc.list
    removed = False

    class RemovedOrder(BusinessCentralNotFound):
        def __init__(self):
            Exception.__init__(self, 'test order no longer exists')

    async def action(*args):
        nonlocal removed
        await original_action(*args)
        removed = True

    async def list_rows(entity, **kwargs):
        if removed and entity == 'salesOrders':
            return []
        if removed and entity == 'salesOrderLines':
            raise RemovedOrder()
        return await original_list(entity, **kwargs)

    monkeypatch.setattr(fake_bc, 'action', action)
    monkeypatch.setattr(fake_bc, 'list', list_rows)
    response = _post(client, auth_headers, _body(3))
    assert removed
    assert response.status_code == 201
    assert response.json() == {'orderNumber': ORDER, 'shipmentNumber': 'S-SHP102001', 'fullyShipped': True}
    assert list(shipment_services.tracking.values()) == [Tracking('UPS', None, ('TEST-1', 'TEST-2'))]
    calls = list(fake_bc.calls)
    assert _post(client, auth_headers, _body(3)).content == response.content
    assert fake_bc.calls == calls


@pytest.mark.parametrize('headers', [{}, {API_KEY_HEADER: 'wrong-test-key'}])
def test_confirm_shipment_cert_06(client, fake_bc, headers):
    _problem(_post(client, headers, {}), 401)
    assert not fake_bc.calls


@pytest.mark.parametrize('change', [
    {'fabrikamShipmentId': 'bad'}, {'shippedAt': '2026-12-15T21:30:00-05:00'},
    {'carrier': {'code': 'INVALID'}}, {'carrier': {'code': 'UPS', 'service': 3}},
    {'packages': []}, {'packages': [{'trackingNumber': 'x' * 51}]},
    {'packages': [{'trackingNumber': 'TEST-1', 'weightLb': 0}]}, {'lines': []},
    {'lines': [{'lineNumber': 10000, 'sku': '1896-S', 'quantityShipped': '1'}]},
    {'lines': [{'lineNumber': 10000, 'sku': '1896-S', 'quantityShipped': 0}]},
])
def test_confirm_shipment_invalid_body(client, fake_bc, auth_headers, change):
    _problem(_post(client, auth_headers, {**_body(), **change}), 422)
    assert not fake_bc.calls


@pytest.mark.parametrize('order,key', [('bad-order', None), (ORDER, 'bad-key'), (ORDER, uuid4().hex)])
def test_confirm_shipment_invalid_path_or_key(client, fake_bc, auth_headers, order, key):
    _problem(_post(client, auth_headers, _body(), order, key=key), 400)
    assert not fake_bc.calls


def test_confirm_shipment_missing_key(client, fake_bc, auth_headers):
    response = client.post(f'{BASE_PATH}/orders/{ORDER}/shipments', json=_body(), headers=auth_headers)
    _problem(response, 400)
    assert not fake_bc.calls


@pytest.mark.parametrize('order,status', [('S-ORD999999', 404), ('S-ORD101005', 409), ('S-ORD101001', 409)])
def test_confirm_shipment_missing_or_unacknowledged(client, fake_bc, auth_headers, order, status):
    _problem(_post(client, auth_headers, _body(), order), status)
    assert not fake_bc.writes()


@pytest.mark.parametrize('quantity,sku', [(4, '1896-S'), (1, 'wrong')])
def test_confirm_shipment_invalid_order_quantity_or_sku(client, fake_bc, auth_headers, quantity, sku):
    _problem(_post(client, auth_headers, _body(quantity, sku=sku)), 409)
    assert not fake_bc.writes()


def test_confirm_shipment_nonpartial_requires_all_outstanding_items(client, fake_bc, auth_headers):
    order = 'S-ORD101010'
    fake_bc.order(order)['externalDocumentNumber'] = 'FAB-2026-000010'
    _problem(_post(client, auth_headers, _body(sku='1906-S'), order), 409)
    assert not fake_bc.writes()
    assert _post(client, auth_headers, _body(2, 2, sku='1906-S'), order).json()['fullyShipped'] is True
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_both_replay_layers(client, fake_bc, auth_headers):
    key = str(uuid4())
    first = _post(client, auth_headers, _body(), key=key)
    assert first.status_code == 201
    calls = list(fake_bc.calls)
    for replay_key in (key, str(uuid4())):
        replay = _post(client, auth_headers, _body(), key=replay_key)
        assert (replay.status_code, replay.content) == (201, first.content)
    _problem(_post(client, auth_headers, _body(2), key=key), 422)
    assert fake_bc.calls == calls
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_informational_fields_set_before_replay(client, fake_bc, auth_headers, monkeypatch):
    observed = []
    original = shipment_route.run_idempotent

    async def capture(request, store, operation_id, run):
        observed.append(request.state.informational)
        return await original(request, store, operation_id, run)

    monkeypatch.setattr(shipment_route, 'run_idempotent', capture)
    key = str(uuid4())
    first = _post(client, auth_headers, _body(), key=key)
    replay = _post(client, auth_headers, _body(), key=key)
    assert first.status_code == replay.status_code == 201
    assert observed == [{
        'fabrikamShipmentId': 'FSH-2026-000001', 'shippedAt': '2026-12-15T21:30:00Z',
        'packages': [{'weightLb': '12.5'}, {}],
    }] * 2
    assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_unavailable(client, fake_bc, auth_headers):
    fake_bc.fail_with(503)
    _problem(_post(client, auth_headers, _body()), 503)
    assert fake_bc.attempts == 4
    assert not fake_bc.writes()


def test_confirm_shipment_without_engineering_services(client, fake_bc, auth_headers):
    client.app.dependency_overrides.pop(get_shipment_services)
    _problem(_post(client, auth_headers, _body()), 503)
    assert not fake_bc.calls


@pytest.mark.parametrize('always_stale', [False, True])
def test_confirm_shipment_stale_etag(client, fake_bc, auth_headers, monkeypatch, always_stale):
    original = fake_bc.patch
    attempts = []

    async def patch(entity, id, changes, *, etag, parent=None):
        attempts.append(etag)
        return await original(entity, id, changes, etag='"stale"' if always_stale or len(attempts) == 1 else etag,
                              parent=parent)

    monkeypatch.setattr(fake_bc, 'patch', patch)
    response = _post(client, auth_headers, _body())
    assert len(attempts) == 2
    assert any(call.method == 'get' and call.entity == 'salesOrderLines' for call in fake_bc.calls)
    if always_stale:
        _problem(response, 503)
        assert not _actions(fake_bc)
    else:
        assert response.status_code == 201
        assert len(_actions(fake_bc)) == 1


def test_confirm_shipment_partial_staging_blocks_posting(client, fake_bc, auth_headers, monkeypatch):
    order = 'S-ORD101001'
    fake_bc.order(order)['externalDocumentNumber'] = 'FAB-2026-000001'
    items = sorted((row for row in fake_bc.lines(order) if row['lineType'] == 'Item'),
                   key=lambda row: row['id'])
    first, stale = items
    first['shipQuantity'] = 0
    body = _body()
    body['lines'] = [{'lineNumber': row['sequence'], 'sku': row['lineObjectNumber'], 'quantityShipped': 1}
                     for row in items]
    original = fake_bc.patch
    attempts = []

    async def patch(entity, id, changes, *, etag, parent=None):
        attempts.append(id)
        return await original(entity, id, changes, etag='"stale"' if id == stale['id'] else etag,
                              parent=parent)

    monkeypatch.setattr(fake_bc, 'patch', patch)
    key = str(uuid4())
    _problem(_post(client, auth_headers, body, order, key=key), 503)
    assert attempts == [first['id'], stale['id'], stale['id']]
    assert next(row for row in fake_bc.lines(order) if row['id'] == first['id'])['shipQuantity'] == 1
    _problem(_post(client, auth_headers, body, order, key=key), 503)
    _problem(_post(client, auth_headers, {**body, 'fabrikamShipmentId': 'FSH-2026-000002'}, order), 503)
    assert attempts == [first['id'], stale['id'], stale['id']]
    assert not _actions(fake_bc)


def test_confirm_shipment_zeros_omitted_item_and_skips_comment(client, fake_bc, auth_headers):
    order = 'S-ORD101001'
    fake_bc.order(order)['externalDocumentNumber'] = 'FAB-2026-000001'
    rows = {row['sequence']: row for row in fake_bc.lines(order)}
    rows[30000]['shipQuantity'] = 6
    response = _post(client, auth_headers, _body(2), order)
    assert response.status_code == 201
    assert response.json()['fullyShipped'] is False
    assert {c.id: c.args['changes'] for c in fake_bc.writes() if c.method == 'patch'} == {
        rows[10000]['id']: {'shipQuantity': 2}, rows[30000]['id']: {'shipQuantity': 0},
    }
    assert rows[30000]['shippedQuantity'] == 0


class LostWriteResponse(BusinessCentralUncertain):
    def __init__(self):
        Exception.__init__(self, 'test write response lost')


@pytest.mark.parametrize('commit', [True, False])
def test_confirm_shipment_uncertain_staging_patch_is_not_repeated(client, fake_bc, auth_headers, monkeypatch, commit):
    original = fake_bc.patch
    attempts = []

    async def patch(*args, **kwargs):
        attempts.append(args)
        if commit:
            await original(*args, **kwargs)
        raise LostWriteResponse()

    monkeypatch.setattr(fake_bc, 'patch', patch)
    key = str(uuid4())
    _problem(_post(client, auth_headers, _body(), key=key), 503)
    _problem(_post(client, auth_headers, _body(), key=key), 503)
    _problem(_post(client, auth_headers, _body(shipment=2)), 503)
    assert len(attempts) == 1
    assert not _actions(fake_bc)


@pytest.mark.parametrize('commit', [True, False])
def test_confirm_shipment_posting_timeout(client, fake_bc, auth_headers, shipment_services, monkeypatch, commit):
    original = fake_bc.action
    invocations = []

    async def action(*args):
        invocations.append(args)
        if commit:
            await original(*args)
        raise LostWriteResponse()

    monkeypatch.setattr(fake_bc, 'action', action)
    key = str(uuid4())
    _problem(_post(client, auth_headers, _body(), key=key), 503)
    writes = list(fake_bc.writes())
    _problem(_post(client, auth_headers, _body(), key=key), 503)
    _problem(_post(client, auth_headers, _body(shipment=2)), 503)
    assert fake_bc.writes() == writes
    assert len(invocations) == 1
    assert len(_actions(fake_bc)) == int(commit)
    assert not shipment_services.tracking


def test_confirm_shipment_uncertain_tracking_write_is_not_repeated(
    client, fake_bc, auth_headers, shipment_services, monkeypatch
):
    original = shipment_services.record_tracking
    attempts = []

    async def record_tracking(*args):
        attempts.append(args)
        await original(*args)
        raise LostWriteResponse()

    monkeypatch.setattr(shipment_services, 'record_tracking', record_tracking)
    key = str(uuid4())
    _problem(_post(client, auth_headers, _body(), key=key), 503)
    _problem(_post(client, auth_headers, _body(), key=key), 503)
    _problem(_post(client, auth_headers, _body(shipment=2)), 503)
    assert len(attempts) == len(_actions(fake_bc)) == 1


def test_confirm_shipment_concurrent_submissions(fake_bc, shipment_services, monkeypatch):
    original = fake_bc.action

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def action(*args):
            entered.set()
            await release.wait()
            await original(*args)

        async def submit(shipment):
            return await confirm_shipment(fake_bc, shipment_services, ORDER, shipment,
                                          (ShipmentLine(10000, '1896-S', Decimal(2)),),
                                          Tracking('UPS', None, ('TEST-1',)))

        monkeypatch.setattr(fake_bc, 'action', action)
        first = asyncio.create_task(submit('FSH-2026-000001'))
        await entered.wait()
        second = asyncio.create_task(submit('FSH-2026-000002'))
        await asyncio.sleep(0)
        assert not second.done()
        assert [call.method for call in fake_bc.writes()] == ['patch']
        release.set()
        assert (await first).shipment_number == 'S-SHP102001'
        with pytest.raises(ProblemError):
            await second
        assert len(_actions(fake_bc)) == 1
        assert [call.method for call in fake_bc.writes()] == ['patch', 'action']

    asyncio.run(scenario())
