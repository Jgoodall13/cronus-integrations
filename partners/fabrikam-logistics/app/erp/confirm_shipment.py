"""Serialize shipment posting and reconcile it before replying (bc-api-playbook.md#shipping-an-order)."""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from uuid import uuid4

from app.bc_client import (
    BusinessCentral,
    BusinessCentralError,
    BusinessCentralNotFound,
    BusinessCentralPreconditionFailed,
    BusinessCentralUnavailable,
    BusinessCentralUncertain,
)
from app.errors import ProblemError
from app.locks import order_lock


@dataclass(frozen=True)
class ShipmentLine:
    number: int
    sku: str
    quantity: Decimal


@dataclass(frozen=True)
class Tracking:
    carrier: str
    service: str | None
    packages: tuple[str, ...]


@dataclass(frozen=True)
class ShipmentResult:
    order_number: str
    shipment_number: str
    fully_shipped: bool


@dataclass(frozen=True)
class Balance:
    line_id: str
    ordered: Decimal
    shipped: Decimal
    posting: Decimal
    sku: str
    unit: str

    @property
    def expected(self) -> Decimal:
        return self.shipped + self.posting


@dataclass(frozen=True)
class Attempt:
    token: str
    shipment_id: str
    order_number: str
    order_id: str
    baseline: str | None
    balances: tuple[Balance, ...]


@dataclass(frozen=True)
class ShipmentServices:
    """Bindings supplied by the runtime, scoped to one partner and BC company.

    Reserve durably claims both shipment ID and order, returning False on a
    collision. Finish atomically replaces the pending claim with the original
    201 result. Release clears only the matching claim when no posting or
    unresolved staging write can still commit. An unresolved claim requires
    operator intervention.
    The AL bindings prepare all tracking under the opaque token and attach it
    to the verified posted shipment. Attach must be idempotent for that token
    and document, including after a lost reply. Bindings use the shared BC
    client for ERP access and surface outages as retryable 5xx errors.
    """

    result_for: Callable[[str], Awaitable[ShipmentResult | None]]
    pending_for: Callable[[str], Awaitable[Attempt | None]]
    reserve: Callable[[Attempt], Awaitable[bool]]
    release: Callable[[Attempt], Awaitable[None]]
    finish: Callable[[Attempt, ShipmentResult], Awaitable[None]]
    prepare_tracking: Callable[[BusinessCentral, Attempt, Tracking], Awaitable[None]]
    attach_tracking: Callable[[BusinessCentral, Attempt, str], Awaitable[None]]


_ZERO = Decimal(0)
# Explicit ERP rejections, not timeout, throttling, or server-error responses.
_POSTING_REJECTIONS = frozenset({400, 401, 403, 404, 405, 409, 412, 422})


def _quantity(row: dict, field: str) -> Decimal:
    return Decimal(str(row[field]))


def _staged(row: dict) -> Decimal:
    return Decimal(str(row.get('shipQuantity', 0)))


def _balance(row: dict, posting: Decimal = _ZERO) -> Balance:
    return Balance(row['id'], _quantity(row, 'quantity'), _quantity(row, 'shippedQuantity'),
                   posting, row['lineObjectNumber'], row['unitOfMeasureCode'])


def _wire_quantity(value: Decimal) -> int | float:
    # The client sends a JSON number; don't silently round a requested amount.
    if value == value.to_integral_value():
        return int(value)
    number = float(value)
    if Decimal(str(number)) != value:
        raise ProblemError(422, detail='A shipment quantity exceeds supported precision.')
    return number


def _staging_plan(order: dict, rows: list[dict], lines: tuple[ShipmentLine, ...]):
    items = {row['sequence']: row for row in rows if row['lineType'] == 'Item'}
    requested: dict[str, Decimal] = {}
    for line in lines:
        row = items.get(line.number)
        if row is None or row['lineObjectNumber'] != line.sku or row['id'] in requested:
            raise ProblemError(422, detail='Each shipment line must identify a distinct order item by line number and SKU.')
        requested[row['id']] = line.quantity
    balances = tuple(_balance(row, requested.get(row['id'], _ZERO)) for row in items.values())
    for balance in balances:
        if balance.expected > balance.ordered:
            raise ProblemError(409, detail='A shipment quantity exceeds the outstanding quantity.')
        if not order['partialShipping'] and balance.expected != balance.ordered:
            raise ProblemError(409, detail='This order requires shipment of all outstanding items.')
    updates = []
    for row in rows:
        target = requested.get(row['id'], _ZERO)
        if _staged(row) != target:
            updates.append((row, target, _wire_quantity(target)))
    return balances, updates


async def _stage(bc: BusinessCentral, parent: tuple[str, str], row: dict,
                 target: Decimal, wire: int | float) -> None:
    """Conditional PATCH with one fresh retry (integration-standards.md#concurrency)."""
    entity = 'salesOrderLines'
    line_id = row['id']
    stable = ('sequence', 'lineType', 'lineObjectNumber', 'unitOfMeasureCode',
              'quantity', 'shippedQuantity')

    async def reread() -> dict:
        fresh = await bc.get(entity, line_id, parent=parent)
        if any(fresh.get(key) != row.get(key) for key in stable):
            raise ProblemError(409, detail='An order line changed while staging the shipment.')
        return fresh

    async def patch(current: dict) -> None:
        await bc.patch(entity, line_id, {'shipQuantity': wire},
                       etag=current['@odata.etag'], parent=parent)

    try:
        try:
            await patch(row)
        except BusinessCentralPreconditionFailed:
            fresh = await reread()
            if _staged(fresh) != target:
                await patch(fresh)
    except BusinessCentralUncertain as uncertain:
        try:
            confirmed = _staged(await reread()) == target
        except Exception:
            # A failed read-back cannot establish that the PATCH did not commit.
            raise uncertain from None
        if not confirmed:
            raise
    except BusinessCentralPreconditionFailed:
        raise ProblemError(409, detail='An order line changed while staging the shipment.') from None


async def _latest(bc: BusinessCentral, order_number: str) -> dict | None:
    rows = await bc.list('salesShipments', where={'orderNumber': order_number},
                         orderby='number desc', top=1)
    return rows[0] if rows else None


def _unresolved() -> ProblemError:
    return ProblemError(503, detail='The previous shipment attempt has not been verified.')


async def _stored_result(services: ShipmentServices, shipment_id: str,
                         order_number: str) -> ShipmentResult | None:
    result = await services.result_for(shipment_id)
    if result is not None and result.order_number != order_number:
        raise ProblemError(409, detail='The shipment ID conflicts with this request.')
    return result


async def _reconcile(bc: BusinessCentral, services: ShipmentServices, attempt: Attempt) -> ShipmentResult:
    posted = await _latest(bc, attempt.order_number)
    if not posted or posted['orderNumber'] != attempt.order_number:
        raise _unresolved()
    number = posted['number']
    if not number or (attempt.baseline is not None and number <= attempt.baseline):
        raise _unresolved()

    try:
        rows = await bc.list('salesOrderLines', parent=('salesOrders', attempt.order_id))
    except BusinessCentralNotFound:
        rows = []
    live = {row['id']: _balance(row) for row in rows if row['lineType'] == 'Item'}
    if live.keys() - {balance.line_id for balance in attempt.balances}:
        raise _unresolved()
    for before in attempt.balances:
        after = live.get(before.line_id)
        if after is None:
            # A new document under serialization is evidence for a consumed
            # line only if the recorded posting would leave no balance.
            if before.expected != before.ordered:
                raise _unresolved()
        elif (after.ordered, after.shipped, after.sku, after.unit) != (
            before.ordered, before.expected, before.sku, before.unit
        ):
            raise _unresolved()

    fully_shipped = all(balance.ordered == balance.shipped for balance in live.values())
    result = ShipmentResult(posted['orderNumber'], number, fully_shipped)
    await services.attach_tracking(bc, attempt, number)
    await services.finish(attempt, result)
    return result


async def confirm_shipment(bc: BusinessCentral, services: ShipmentServices, order_number: str,
                           shipment_id: str, lines: tuple[ShipmentLine, ...],
                           tracking: Tracking) -> ShipmentResult:
    """Replays and pending attempts precede reads of the open order."""
    async with order_lock(order_number):
        existing = await _stored_result(services, shipment_id, order_number)
        if existing is not None:
            return existing
        if await services.pending_for(order_number) is not None:
            raise _unresolved()

        orders = await bc.list('salesOrders', where={'number': order_number}, top=1)
        if not orders:
            raise ProblemError(404, detail='Order not found.')
        order = orders[0]
        if not re.fullmatch(r'FAB-[0-9]{4}-[0-9]{6}', order['externalDocumentNumber'] or ''):
            raise ProblemError(409, detail='The order has not been acknowledged by Fabrikam.')
        parent = ('salesOrders', order['id'])
        rows = await bc.list('salesOrderLines', parent=parent)
        balances, updates = _staging_plan(order, rows, lines)
        baseline = await _latest(bc, order_number)
        attempt = Attempt(uuid4().hex, shipment_id, order_number, order['id'],
                          baseline['number'] if baseline else None, balances)
        if not await services.reserve(attempt):
            existing = await _stored_result(services, shipment_id, order_number)
            if existing is not None:
                return existing
            raise _unresolved()
        try:
            await services.prepare_tracking(bc, attempt, tracking)
            for row, target, wire in updates:
                await _stage(bc, parent, row, target, wire)
        except BusinessCentralUncertain:
            raise _unresolved() from None
        except Exception:
            # This invocation hasn't called the posting action. Cancellation or
            # a crash leaves the durable claim in place instead of assuming that.
            await services.release(attempt)
            raise

        try:
            await bc.action('salesOrders', order['id'], 'shipAndInvoice')
        except (BusinessCentralUncertain, BusinessCentralUnavailable):
            # Verify by reading in this attempt; never repeat the posting action.
            pass
        except BusinessCentralError as exc:
            if exc.status in _POSTING_REJECTIONS:
                await services.release(attempt)
                raise
            raise _unresolved() from None
        return await _reconcile(bc, services, attempt)
