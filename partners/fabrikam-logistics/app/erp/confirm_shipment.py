"""Stage, post and reconcile one shipment (bc-api-playbook.md#shipping-an-order)."""

import asyncio
import re
from dataclasses import dataclass, field, replace
from decimal import Decimal

from app.bc_client import (
    BusinessCentral,
    BusinessCentralNotFound,
    BusinessCentralPreconditionFailed,
    BusinessCentralUncertain,
)
from app.errors import ProblemError
from app.locks import order_lock

_ZERO = Decimal(0)
_ACK_REFERENCE = re.compile(r"FAB-[0-9]{4}-[0-9]{6}")


@dataclass(frozen=True)
class RequestedLine:
    sequence: int
    sku: str
    quantity: Decimal


@dataclass(frozen=True)
class ShipmentResult:
    order_number: str
    shipment_number: str
    fully_shipped: bool


@dataclass(frozen=True)
class LineState:
    sequence: int
    kind: str
    sku: str
    ordered: Decimal
    shipped: Decimal

    @property
    def remaining(self) -> Decimal:
        return self.ordered - self.shipped


@dataclass(frozen=True)
class Posting:
    order_id: str
    baseline: dict[str, LineState]
    intended: dict[str, Decimal]
    prior_number: str | None


@dataclass
class Confirmation:
    order_number: str
    fingerprint: str
    posting: Posting | None = None
    action_returned: bool = False
    result: ShipmentResult | None = None


@dataclass
class ShipmentState:
    """Single-replica bookkeeping, scoped to the running app."""

    by_id: dict[str, Confirmation] = field(default_factory=dict)
    blocked_orders: set[str] = field(default_factory=set)


def _decimal(value: object) -> Decimal:
    return Decimal(str(value))


def _snapshot(rows: list[dict]) -> dict[str, LineState]:
    return {
        row["id"]: LineState(
            row["sequence"], row["lineType"], row.get("lineObjectNumber", ""),
            _decimal(row.get("quantity") or 0), _decimal(row.get("shippedQuantity") or 0),
        )
        for row in rows
    }


def _plan(baseline: dict[str, LineState], requested: list[RequestedLine], partial: bool) -> dict[str, Decimal]:
    items = {line.sequence: (key, line) for key, line in baseline.items() if line.kind == "Item"}
    intended = dict.fromkeys(baseline, _ZERO)
    seen = set()
    for entry in requested:
        match = items.get(entry.sequence)
        if match is None or match[1].sku != entry.sku or entry.sequence in seen:
            raise ProblemError(422, "Each shipment line must identify a distinct order Item line with its exact SKU.")
        seen.add(entry.sequence)
        intended[match[0]] = entry.quantity
    for key, line in items.values():
        amount = intended[key]
        if amount > line.remaining:
            raise ProblemError(409, "A shipment quantity exceeds the remaining order quantity.")
        if not partial and amount != line.remaining:
            raise ProblemError(409, "This order must ship all remaining Item quantities together.")
    return intended


def _json_quantity(value: Decimal) -> int | float:
    # The shared client's JSON transport takes numbers, not Decimal instances.
    encoded = int(value) if value == value.to_integral_value() else float(value)
    if _decimal(encoded) != value:
        raise ProblemError(422, "A shipment quantity cannot be sent without losing precision.")
    return encoded


async def _latest_shipment(bc: BusinessCentral, number: str) -> str | None:
    rows = await bc.list("salesShipments", where={"orderNumber": number}, orderby="number desc", top=1)
    return rows[0]["number"] if rows else None


def _unresolved() -> ProblemError:
    return ProblemError(503, "Shipment processing is unresolved. Retry the original confirmation.")


async def _stage(
    bc: BusinessCentral, state: ShipmentState, number: str, requested: list[RequestedLine],
) -> Posting:
    """Re-read the entire fulfillment plan on 412 (integration-standards.md#concurrency)."""
    for retry in (False, True):
        orders = await bc.list("salesOrders", where={"number": number}, top=1)
        if not orders:
            raise ProblemError(404, "Order not found.")
        order = orders[0]
        if not _ACK_REFERENCE.fullmatch(order.get("externalDocumentNumber") or ""):
            raise ProblemError(409, "Fabrikam has not acknowledged this order.")
        parent = ("salesOrders", order["id"])
        rows = await bc.list("salesOrderLines", parent=parent)
        baseline = _snapshot(rows)
        intended = _plan(baseline, requested, order["partialShipping"])
        encoded = {key: _json_quantity(value) for key, value in intended.items()}
        prior = await _latest_shipment(bc, number)
        try:
            for row in rows:
                key = row["id"]
                if intended[key] or _decimal(row.get("shipQuantity") or 0):
                    await bc.patch("salesOrderLines", key, {"shipQuantity": encoded[key]},
                                   etag=row["@odata.etag"], parent=parent)
        except BusinessCentralPreconditionFailed:
            if retry:
                raise ProblemError(409, "Order lines changed while staging the shipment.") from None
            continue
        except (BusinessCentralUncertain, TimeoutError):
            state.blocked_orders.add(number)
            raise _unresolved() from None
        except asyncio.CancelledError:
            state.blocked_orders.add(number)
            raise

        staged = await bc.list("salesOrderLines", parent=parent)
        staged_quantities = {row["id"]: _decimal(row.get("shipQuantity") or 0) for row in staged}
        if (_snapshot(staged) != baseline or staged_quantities != intended
                or await _latest_shipment(bc, number) != prior):
            raise ProblemError(409, "Order fulfillment changed while staging the shipment.")
        return Posting(order["id"], baseline, intended, prior)
    raise AssertionError("staging did not terminate")


async def _reconcile(bc: BusinessCentral, entry: Confirmation, posting: Posting) -> ShipmentResult:
    expected = {
        key: replace(line, shipped=line.shipped + posting.intended[key])
        for key, line in posting.baseline.items()
    }
    fully_shipped = all(line.remaining == 0 for line in expected.values() if line.kind == "Item")
    try:
        rows = await bc.list("salesOrderLines", parent=("salesOrders", posting.order_id))
    except BusinessCentralNotFound:
        rows = []
    if _snapshot(rows) != expected:
        # A known successful full post can remove the source. A timeout or
        # disappearance alone is never proof of the intended line changes.
        if not (entry.action_returned and fully_shipped and not rows):
            raise _unresolved()
        if await bc.list("salesOrders", where={"number": entry.order_number}, top=1):
            raise _unresolved()

    latest = await _latest_shipment(bc, entry.order_number)
    if not latest or (posting.prior_number is not None and latest <= posting.prior_number):
        raise _unresolved()
    # The API has no per-confirmation document link. Exclusive BC fulfillment
    # access for these orders is required; the adapter lock covers only its callers.
    return ShipmentResult(entry.order_number, latest, fully_shipped)


async def confirm_shipment(
    bc: BusinessCentral, state: ShipmentState, number: str, shipment_id: str,
    fingerprint: str, requested: list[RequestedLine],
) -> ShipmentResult:
    async with order_lock(number):
        entry = state.by_id.get(shipment_id)
        if entry is not None:
            if entry.order_number != number or entry.fingerprint != fingerprint:
                raise ProblemError(409, "This Fabrikam shipment ID belongs to a different confirmation.")
            if entry.result is not None:
                return entry.result
        else:
            if number in state.blocked_orders:
                raise _unresolved()
            # Claim the business ID before awaiting, including across different orders.
            entry = state.by_id[shipment_id] = Confirmation(number, fingerprint)
            try:
                entry.posting = await _stage(bc, state, number, requested)
            except BaseException:
                if number not in state.blocked_orders:
                    del state.by_id[shipment_id]
                raise
            # Record the pre-post evidence before sending any action. Errors and
            # cancellation after this point must never cause another action call.
            state.blocked_orders.add(number)
            try:
                await bc.action("salesOrders", entry.posting.order_id, "shipAndInvoice")
                entry.action_returned = True  # 204 means both shipping and invoicing.
            except (BusinessCentralUncertain, TimeoutError):
                pass

        if entry.posting is None:
            raise _unresolved()
        result = await _reconcile(bc, entry, entry.posting)
        entry.result = result
        entry.posting = None
        state.blocked_orders.remove(number)
        return result
