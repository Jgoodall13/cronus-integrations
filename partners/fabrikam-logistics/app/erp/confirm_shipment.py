"""Stage and verify shipment posting (bc-api-playbook.md#shipping-an-order)."""

import re
from collections.abc import Awaitable
from dataclasses import dataclass, field
from decimal import Decimal
from math import isfinite

from app.bc_client import (
    BusinessCentral,
    BusinessCentralError,
    BusinessCentralNotFound,
    BusinessCentralPreconditionFailed,
    BusinessCentralUncertain,
)
from app.errors import ProblemError

_ZERO = Decimal(0)
_ACK = re.compile(r"FAB-[0-9]{4}-[0-9]{6}")


@dataclass(frozen=True)
class ShipmentLine:
    line_number: int
    sku: str
    quantity: Decimal


@dataclass(frozen=True)
class ShipmentResult:
    order_number: str
    shipment_number: str
    fully_shipped: bool


@dataclass(frozen=True)
class ItemBalance:
    sequence: int
    sku: str
    uom: str
    ordered: Decimal
    shipped: Decimal


@dataclass
class ShipmentAttempt:
    shipment_id: str
    order_id: str
    baseline: dict[str, ItemBalance]
    targets: dict[str, Decimal]
    previous_document: str | None
    write_outcome_unknown: bool = False
    posting_confirmed: bool = False
    result: ShipmentResult | None = None

    def expected_shipped(self, line_id: str) -> Decimal:
        return self.baseline[line_id].shipped + self.targets[line_id]


@dataclass
class ShipmentAttempts:
    """Process-local recovery state, accessed under the template's order lock."""

    by_order: dict[str, ShipmentAttempt] = field(default_factory=dict)
    orders_by_id: dict[str, str] = field(default_factory=dict)

    def remove(self, order_number: str, shipment_id: str) -> None:
        del self.by_order[order_number]
        del self.orders_by_id[shipment_id]

    def release_completed(self, order_number: str, shipment_id: str) -> None:
        attempt = self.by_order.get(order_number)
        if attempt and attempt.shipment_id == shipment_id and attempt.result is not None:
            self.remove(order_number, shipment_id)


async def _find_order(bc: BusinessCentral, order_number: str) -> dict | None:
    rows = await bc.list("salesOrders", where={"number": order_number}, top=1)
    return rows[0] if rows else None


async def _lines(bc: BusinessCentral, order_id: str) -> dict[str, dict]:
    rows = await bc.list("salesOrderLines", parent=("salesOrders", order_id))
    return {row["id"]: row for row in rows}


def _balances(rows: dict[str, dict]) -> dict[str, ItemBalance]:
    return {
        line_id: ItemBalance(
            line["sequence"], line["lineObjectNumber"], line["unitOfMeasureCode"],
            Decimal(str(line["quantity"])), Decimal(str(line["shippedQuantity"])),
        )
        for line_id, line in rows.items() if line["lineType"] == "Item"
    }


def _check_order(order: dict) -> None:
    """Recognize Fabrikam's reference, not arbitrary customer references."""
    if not _ACK.fullmatch(order.get("externalDocumentNumber") or ""):
        raise ProblemError(409, detail="The order has not been acknowledged by Fabrikam.")
    if order["status"] != "Open":
        raise ProblemError(409, detail="The order is not released for shipment.")


def _targets(order: dict, rows: dict[str, dict], balances: dict[str, ItemBalance],
             requested: list[ShipmentLine]) -> dict[str, Decimal]:
    targets = dict.fromkeys(rows, _ZERO)
    by_sequence = {line.sequence: (key, line) for key, line in balances.items()}
    seen: set[int] = set()
    for request_line in requested:
        match = by_sequence.get(request_line.line_number)
        if not match or match[1].sku != request_line.sku or request_line.line_number in seen:
            raise ProblemError(422, detail="Each shipment line must identify a distinct Item line by number and SKU.")
        seen.add(request_line.line_number)
        targets[match[0]] = request_line.quantity
    remaining = {key: line.ordered - line.shipped for key, line in balances.items()}
    if any(targets[key] > balance for key, balance in remaining.items()):
        raise ProblemError(409, detail="A shipment quantity exceeds the outstanding order quantity.")
    if not order["partialShipping"] and any(targets[key] != balance for key, balance in remaining.items()):
        raise ProblemError(409, detail="This order does not allow partial shipments.")
    return targets


def _json_number(quantity: Decimal) -> int | float:
    # The template PATCH accepts JSON primitives; never stage a rounded quantity.
    if quantity == quantity.to_integral_value():
        return int(quantity)
    number = float(quantity)
    if not isfinite(number) or Decimal(str(number)) != quantity:
        raise ProblemError(422, detail="A shipment quantity cannot be represented exactly for posting.")
    return number


async def _latest_document(bc: BusinessCentral, order_number: str) -> str | None:
    rows = await bc.list("salesShipments", where={"orderNumber": order_number}, orderby="number desc", top=1)
    return rows[0]["number"] if rows else None


def _staged(row: dict) -> Decimal:
    return Decimal(str(row.get("shipQuantity", 0) or 0))


async def _recheck(bc: BusinessCentral, order: dict, baseline: dict[str, ItemBalance],
                   targets: dict[str, Decimal]) -> dict[str, dict]:
    current = await _find_order(bc, order["number"])
    if not current or current["id"] != order["id"]:
        raise ProblemError(409, detail="The order changed while preparing the shipment.")
    _check_order(current)
    if any(current[key] != order[key] for key in ("externalDocumentNumber", "partialShipping")):
        raise ProblemError(409, detail="The order changed while preparing the shipment.")
    try:
        rows = await _lines(bc, current["id"])
    except BusinessCentralNotFound:
        raise ProblemError(409, detail="The order changed while preparing the shipment.") from None
    if rows.keys() != targets.keys() or _balances(rows) != baseline:
        raise ProblemError(409, detail="Order lines changed while preparing the shipment.")
    return rows


def _unknown_write() -> ProblemError:
    return ProblemError(503, detail="The shipment write outcome is unknown and requires operator review.")


def _definite_rejection(error: BusinessCentralError) -> bool:
    status = getattr(error, "status", None)
    return isinstance(status, int) and 400 <= status < 500 and status not in (408, 429)


async def _write(attempt: ShipmentAttempt, operation: Awaitable[object]) -> None:
    # A cancelled or ambiguous write keeps the existing attempt blocked. Reads
    # never set this flag, including the verification reads between writes.
    attempt.write_outcome_unknown = True
    try:
        await operation
    except BusinessCentralUncertain:
        raise _unknown_write() from None
    except (BusinessCentralNotFound, BusinessCentralPreconditionFailed):
        attempt.write_outcome_unknown = False
        raise
    except BusinessCentralError as exc:
        if _definite_rejection(exc):
            attempt.write_outcome_unknown = False
            raise
        raise _unknown_write() from None
    else:
        attempt.write_outcome_unknown = False


async def _stage(bc: BusinessCentral, order: dict, rows: dict[str, dict], attempt: ShipmentAttempt,
                 values: dict[str, int | float]) -> None:
    """On 412 recheck the order and balances before one retry."""
    parent = ("salesOrders", attempt.order_id)

    async def patch(key: str, value: int | float) -> None:
        await _write(attempt, bc.patch(
            "salesOrderLines", key, {"shipQuantity": value},
            etag=rows[key]["@odata.etag"], parent=parent,
        ))

    for key, value in values.items():
        if key not in attempt.baseline and _staged(rows[key]) == _ZERO:
            continue
        try:
            try:
                await patch(key, value)
            except BusinessCentralPreconditionFailed:
                rows = await _recheck(bc, order, attempt.baseline, attempt.targets)
                await patch(key, value)
        except (BusinessCentralNotFound, BusinessCentralPreconditionFailed):
            raise ProblemError(409, detail="An order line changed while preparing the shipment.") from None
    rows = await _recheck(bc, order, attempt.baseline, attempt.targets)
    if any(_staged(row) != attempt.targets[key] for key, row in rows.items()):
        raise ProblemError(409, detail="The staged shipment quantities changed before posting.")


async def _read_posted_result(bc: BusinessCentral, order_number: str, attempt: ShipmentAttempt) -> ShipmentResult:
    if attempt.result is not None:
        return attempt.result
    fully_shipped = all(attempt.expected_shipped(key) == line.ordered for key, line in attempt.baseline.items())
    expected = {
        key: ItemBalance(line.sequence, line.sku, line.uom, line.ordered, attempt.expected_shipped(key))
        for key, line in attempt.baseline.items()
    }
    order = await _find_order(bc, order_number)
    balances_match = fully_shipped if order is None else False
    if order and order["id"] == attempt.order_id:
        try:
            balances_match = _balances(await _lines(bc, attempt.order_id)) == expected
        except BusinessCentralNotFound:
            balances_match = fully_shipped and await _find_order(bc, order_number) is None
    if balances_match:
        document = await _latest_document(bc, order_number)
        if document and (attempt.previous_document is None or document > attempt.previous_document):
            attempt.result = ShipmentResult(order_number, document, fully_shipped)
            return attempt.result
    raise ProblemError(503, detail="The posted shipment is not yet visible; retry the original shipment.")


async def confirm_shipment(bc: BusinessCentral, attempts: ShipmentAttempts, order_number: str,
                           shipment_id: str, requested: list[ShipmentLine]) -> ShipmentResult:
    """The caller holds the order lock through recording the business result."""
    pending_order = attempts.orders_by_id.get(shipment_id)
    if pending_order is not None and pending_order != order_number:
        raise ProblemError(409, detail="This shipment ID is already in use on another order.")
    pending = attempts.by_order.get(order_number)
    if pending:
        if not pending.posting_confirmed:
            raise _unknown_write()
        if pending.shipment_id != shipment_id:
            raise ProblemError(503, detail="An earlier shipment on this order still needs confirmation.")
        return await _read_posted_result(bc, order_number, pending)

    order = await _find_order(bc, order_number)
    if order is None:
        raise ProblemError(404, detail="The order does not exist.")
    _check_order(order)
    try:
        rows = await _lines(bc, order["id"])
    except BusinessCentralNotFound:
        raise ProblemError(409, detail="The order changed while preparing the shipment.") from None
    baseline = _balances(rows)
    targets = _targets(order, rows, baseline, requested)
    values = {key: _json_number(value) for key, value in targets.items()}
    previous = await _latest_document(bc, order_number)
    attempt = ShipmentAttempt(shipment_id, order["id"], baseline, targets, previous)

    attempts.by_order[order_number] = attempt
    attempts.orders_by_id[shipment_id] = order_number
    try:
        await _stage(bc, order, rows, attempt, values)
        await _write(attempt, bc.action("salesOrders", order["id"], "shipAndInvoice"))
        attempt.posting_confirmed = True
    finally:
        if not attempt.write_outcome_unknown and not attempt.posting_confirmed:
            attempts.remove(order_number, shipment_id)

    return await _read_posted_result(bc, order_number, attempt)
