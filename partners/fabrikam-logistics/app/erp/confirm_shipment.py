"""Stage and post one shipment (bc-api-playbook.md#shipping-an-order)."""

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal, Protocol

from app.bc_client import (
    BusinessCentral, BusinessCentralNotFound, BusinessCentralPreconditionFailed,
    BusinessCentralUncertain, BusinessCentralUnavailable,
)
from app.errors import ProblemError
from app.locks import order_lock


@dataclass(frozen=True)
class ShipmentLine:
    sequence: int
    sku: str
    quantity: Decimal


@dataclass(frozen=True)
class Tracking:
    carrier: str
    service: str | None
    packages: tuple[str, ...]


@dataclass(frozen=True)
class Result:
    order_number: str
    shipment_number: str
    fully_shipped: bool


@dataclass(frozen=True)
class Balance:
    id: str
    sequence: int
    kind: str
    sku: str
    unit: str
    ordered: Decimal
    shipped: Decimal

    @property
    def remaining(self) -> Decimal:
        return self.ordered - self.shipped


@dataclass(frozen=True)
class Job:
    key: str
    shipment_id: str
    order_number: str
    order_id: str
    acknowledgement: str
    partial: bool
    previous_number: str | None
    before: tuple[Balance, ...]
    intent: tuple[tuple[str, Decimal], ...]
    tracking: Tracking
    phase: Literal[
        'staging', 'staging_write', 'posting', 'post_confirmed', 'tracking_write', 'complete'
    ] = 'staging'
    document_id: str | None = None
    result: Result | None = None


class ShipmentServices(Protocol):
    """Ports supplied by Engineering; no process-local production fallback."""

    def shipment_key(self, order_number: str, shipment_id: str) -> str:
        """Return the business index key in the approved namespace."""

    def normalize(self, lines: tuple[ShipmentLine, ...]) -> dict[int, ShipmentLine]:
        """Apply the approved repeated-line policy, or raise a partner problem."""

    def stageable(self, line_type: str) -> bool:
        """Apply the approved rule for which non-Item types can be zeroed."""

    async def lookup(self, key: str) -> Job | None:
        """Read the durable business index, including completed results."""

    async def pending(self, order_number: str) -> Job | None:
        """Read the order's durable unfinished job, if any."""

    async def reserve(self, job: Job) -> bool:
        """Atomically insert an unused key and its pending order entry before writes."""

    async def save(self, job: Job) -> None:
        """Durably advance the phase; on completion atomically release the order entry."""

    async def record_tracking(self, bc: BusinessCentral, document_id: str, tracking: Tracking) -> None:
        """Via the approved AL API and shared client, idempotently persist all metadata by document ID."""


_UNCONFIRMED = 'Shipment processing is not yet confirmed; retry with the same key.'
_REVIEW_REQUIRED = 'Shipment processing could not be confirmed and requires operator review.'


def _amount(row: dict, field: str) -> Decimal:
    return Decimal(str(row[field]))


def _balance(row: dict) -> Balance:
    return Balance(row['id'], row['sequence'], row['lineType'], row['lineObjectNumber'],
                   row['unitOfMeasureCode'], _amount(row, 'quantity'), _amount(row, 'shippedQuantity'))


def _snapshot(rows: list[dict], services: ShipmentServices) -> tuple[Balance, ...]:
    relevant = (_balance(row) for row in rows
                if row['lineType'] == 'Item' or services.stageable(row['lineType']))
    return tuple(sorted(relevant, key=lambda line: line.id))


def _wire_quantity(value: Decimal) -> int | float:
    # The template accepts JSON-native numbers, not Decimal strings.
    if value == value.to_integral_value():
        return int(value)
    number = float(value)
    if Decimal(str(number)) != value:
        raise ProblemError(422, 'Quantity exceeds the supported numeric precision.')
    return number


def _plan(before: tuple[Balance, ...], requested: dict[int, ShipmentLine],
          partial: bool) -> tuple[tuple[str, Decimal], ...]:
    items = {line.sequence: line for line in before if line.kind == 'Item'}
    for sequence, submitted in requested.items():
        line = items.get(sequence)
        if line is None or line.sku != submitted.sku:
            raise ProblemError(409, 'A submitted line does not match an order item.')
        if submitted.quantity > line.remaining:
            raise ProblemError(409, 'A submitted quantity exceeds the outstanding quantity.')
        _wire_quantity(submitted.quantity)
    if not partial and any(
        line.remaining > 0 and (sequence not in requested or requested[sequence].quantity != line.remaining)
        for sequence, line in items.items()
    ):
        raise ProblemError(409, 'This order does not allow partial shipments.')
    return tuple((line.id, requested[line.sequence].quantity
                  if line.kind == 'Item' and line.sequence in requested else Decimal(0))
                 for line in before)


async def _latest(bc: BusinessCentral, order_number: str) -> dict | None:
    documents = await bc.list('salesShipments', where={'orderNumber': order_number},
                              orderby='number desc', top=1)
    return documents[0] if documents else None


async def _finish(bc: BusinessCentral, services: ShipmentServices, job: Job) -> Result:
    # Only a successful action response permits this path. A posting with an
    # unknown outcome is left for an operator, not inferred from mutable rows.
    posted = await _latest(bc, job.order_number)
    if (not posted or posted['orderNumber'] != job.order_number or not posted['number']
            or (job.previous_number is not None and posted['number'] <= job.previous_number)):
        raise ProblemError(503, _UNCONFIRMED)
    intended = dict(job.intent)
    result = Result(job.order_number, posted['number'], all(
        line.remaining == intended[line.id] for line in job.before if line.kind == 'Item'
    ))
    job = replace(job, phase='tracking_write', document_id=posted['id'], result=result)
    await services.save(job)
    try:
        await services.record_tracking(bc, posted['id'], job.tracking)
    except (BusinessCentralUncertain, BusinessCentralUnavailable):
        raise ProblemError(503, _REVIEW_REQUIRED) from None
    await services.save(replace(job, phase='complete'))
    return result


async def _stage(bc: BusinessCentral, services: ShipmentServices, job: Job, rows: list[dict]) -> None:
    """Recheck the saved baseline on a stale etag (integration-standards.md#concurrency)."""
    parent = ('salesOrders', job.order_id)
    by_id = {row['id']: row for row in rows}
    before = {line.id: line for line in job.before}
    for line_id, quantity in job.intent:
        changes = {'shipQuantity': _wire_quantity(quantity)}
        try:
            await bc.patch('salesOrderLines', line_id, changes,
                           etag=by_id[line_id]['@odata.etag'], parent=parent)
        except BusinessCentralPreconditionFailed:
            fresh = await bc.get('salesOrderLines', line_id, parent=parent)
            if _balance(fresh) != before[line_id]:
                raise ProblemError(503, _REVIEW_REQUIRED)
            await bc.patch('salesOrderLines', line_id, changes,
                           etag=fresh['@odata.etag'], parent=parent)
    fresh_order = await bc.get('salesOrders', job.order_id)
    fresh_rows = await bc.list('salesOrderLines', parent=parent)
    intended = dict(job.intent)
    if (fresh_order['externalDocumentNumber'] != job.acknowledgement
            or fresh_order['partialShipping'] != job.partial
            or _snapshot(fresh_rows, services) != job.before
            or any(Decimal(str(row.get('shipQuantity', 0))) != intended.get(row['id'], Decimal(0))
                   for row in fresh_rows)):
        raise ProblemError(503, _REVIEW_REQUIRED)


async def confirm_shipment(bc: BusinessCentral, services: ShipmentServices, order_number: str,
                           shipment_id: str, lines: tuple[ShipmentLine, ...], tracking: Tracking) -> Result:
    key = services.shipment_key(order_number, shipment_id)
    async with order_lock(order_number):
        job = await services.lookup(key)
        if job and job.order_number != order_number:
            raise ProblemError(409, 'The shipment ID belongs to a different order.')
        if job and job.phase == 'complete':
            assert job.result is not None
            return job.result
        pending = await services.pending(order_number)
        if pending and pending.phase == 'post_confirmed':
            result = await _finish(bc, services, pending)
            if pending.key == key:
                return result
        elif pending:
            if pending.phase != 'staging':
                raise ProblemError(503, _REVIEW_REQUIRED)
            if pending.key != key:
                raise ProblemError(503, _UNCONFIRMED)

        orders = await bc.list('salesOrders', where={'number': order_number}, top=1)
        if not orders:
            raise ProblemError(404, 'Order not found.')
        order = orders[0]
        reference = order['externalDocumentNumber']
        if not re.fullmatch(r'FAB-[0-9]{4}-[0-9]{6}', reference or ''):
            raise ProblemError(409, 'The order has not been acknowledged by Fabrikam.')
        rows = await bc.list('salesOrderLines', parent=('salesOrders', order['id']))
        before = _snapshot(rows, services)
        intent = _plan(before, services.normalize(lines), order['partialShipping'])
        if any(row['id'] not in dict(intent) and Decimal(str(row.get('shipQuantity', 0))) != 0
               for row in rows):
            raise ProblemError(409, 'An unstaged order line has a quantity pending posting.')
        previous = await _latest(bc, order_number)
        candidate = Job(key, shipment_id, order_number, order['id'], reference, order['partialShipping'],
                        previous['number'] if previous else None, before, intent, tracking)
        if job is None:
            if not await services.reserve(candidate):
                raise ProblemError(503, _UNCONFIRMED)
            job = candidate
        elif job != candidate:
            raise ProblemError(409, 'The pending shipment or order baseline has changed.')

        # Persist before the first PATCH. An interruption anywhere in staging
        # leaves the whole order blocked; retries cannot start staging over.
        job = replace(job, phase='staging_write')
        await services.save(job)
        try:
            await _stage(bc, services, job, rows)
        except (BusinessCentralNotFound, BusinessCentralPreconditionFailed,
                BusinessCentralUncertain, BusinessCentralUnavailable):
            raise ProblemError(503, _REVIEW_REQUIRED) from None
        job = replace(job, phase='posting')
        await services.save(job)
        try:
            await bc.action('salesOrders', job.order_id, 'shipAndInvoice')
        except (BusinessCentralUncertain, BusinessCentralUnavailable):
            raise ProblemError(503, _REVIEW_REQUIRED) from None
        job = replace(job, phase='post_confirmed')
        await services.save(job)
        return await _finish(bc, services, job)
