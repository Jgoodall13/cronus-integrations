"""Stage, post and reconcile one shipment (bc-api-playbook.md#shipping-an-order)."""

from dataclasses import dataclass, field, replace
from decimal import Decimal

from app.bc_client import (
    BusinessCentral,
    BusinessCentralError,
    BusinessCentralNotFound,
    BusinessCentralPreconditionFailed,
    BusinessCentralUncertain,
)
from app.erp.acknowledge_order import has_confirmed_acknowledgement
from app.errors import ProblemError
from app.locks import order_lock

_ZERO = Decimal(0)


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
class Staging:
    posting: Posting
    original: dict[str, Decimal]
    applied: set[str] = field(default_factory=set)
    pending: str | None = None
    restoring: bool = False


@dataclass
class Confirmation:
    order_number: str
    fingerprint: str
    staging: Staging | None = None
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


def _quantities(rows: list[dict]) -> dict[str, Decimal]:
    return {row["id"]: _decimal(row.get("shipQuantity") or 0) for row in rows}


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
    encoded = int(value) if value == value.to_integral_value() else float(value)
    if _decimal(encoded) != value:
        raise ProblemError(422, "A shipment quantity cannot be sent without losing precision.")
    return encoded


async def _latest_shipment(bc: BusinessCentral, number: str) -> str | None:
    rows = await bc.list("salesShipments", where={"orderNumber": number}, orderby="number desc", top=1)
    return rows[0]["number"] if rows else None


def _unresolved() -> ProblemError:
    return ProblemError(503, "Shipment processing is unresolved. Retry the original confirmation.")


async def _read_order(bc: BusinessCentral, number: str) -> dict:
    orders = await bc.list("salesOrders", where={"number": number}, top=1)
    if not orders:
        raise ProblemError(404, "Order not found.")
    order = orders[0]
    if not has_confirmed_acknowledgement(number, order["id"], order.get("externalDocumentNumber") or ""):
        raise ProblemError(409, "Fabrikam has not acknowledged this order.")
    return order


async def _verify_staging(
    bc: BusinessCentral, number: str, stage: Staging, rows: list[dict], *, restored: str | None = None,
) -> None:
    expected = stage.original | {
        key: stage.posting.intended[key] for key in stage.applied if key != restored
    }
    if (_snapshot(rows) != stage.posting.baseline or _quantities(rows) != expected
            or await _latest_shipment(bc, number) != stage.posting.prior_number):
        raise _unresolved()


async def _restore(bc: BusinessCentral, number: str, stage: Staging) -> None:
    """Restore confirmed staging changes, never repeat an uncertain rollback PATCH."""
    stage.restoring = True
    parent = ("salesOrders", stage.posting.order_id)
    try:
        rows = await bc.list("salesOrderLines", parent=parent)
        # Only accept a lost rollback response if the original quantity is
        # visible and all other staging and posting evidence still matches.
        await _verify_staging(bc, number, stage, rows, restored=stage.pending)
        if stage.pending is not None:
            stage.applied.remove(stage.pending)
            stage.pending = None
        if not stage.applied:
            return

        originals = {key: _json_quantity(stage.original[key]) for key in stage.applied}
        by_id = {row["id"]: row for row in rows}
        for key, original in originals.items():
            for retry in (False, True):
                stage.pending = key
                try:
                    await bc.patch("salesOrderLines", key, {"shipQuantity": original},
                                   etag=by_id[key]["@odata.etag"], parent=parent)
                except BusinessCentralPreconditionFailed:
                    stage.pending = None
                    if retry:
                        raise
                    rows = await bc.list("salesOrderLines", parent=parent)
                    await _verify_staging(bc, number, stage, rows)
                    by_id = {row["id"]: row for row in rows}
                except (BusinessCentralUncertain, TimeoutError):
                    raise
                except BusinessCentralError:
                    stage.pending = None
                    raise
                else:
                    stage.applied.remove(key)
                    stage.pending = None
                    break
        await _verify_staging(bc, number, stage, await bc.list("salesOrderLines", parent=parent))
    except Exception:
        raise _unresolved() from None


async def _stage(bc: BusinessCentral, entry: Confirmation, requested: list[RequestedLine]) -> Posting:
    number = entry.order_number
    if entry.staging is not None and entry.staging.restoring:
        await _restore(bc, number, entry.staging)
        entry.staging = None

    for retry in (False, True):
        stage = entry.staging
        if stage is None:
            order = await _read_order(bc, number)
            parent = ("salesOrders", order["id"])
            rows = await bc.list("salesOrderLines", parent=parent)
            baseline = _snapshot(rows)
            intended = _plan(baseline, requested, order["partialShipping"])
            prior = await _latest_shipment(bc, number)
            stage = entry.staging = Staging(Posting(order["id"], baseline, intended, prior), _quantities(rows))
        else:
            parent = ("salesOrders", stage.posting.order_id)
            rows = await bc.list("salesOrderLines", parent=parent)
            try:
                order = await _read_order(bc, number)
                plan = _plan(_snapshot(rows), requested, order["partialShipping"])
            except ProblemError:
                raise _unresolved() from None
            if order["id"] != stage.posting.order_id or plan != stage.posting.intended:
                raise _unresolved()
            if stage.pending is not None:
                key = stage.pending
                if _quantities(rows).get(key) != stage.posting.intended[key]:
                    # A read of the original value does not prove the write failed.
                    raise _unresolved()
                stage.applied.add(key)
                await _verify_staging(bc, number, stage, rows)
                stage.pending = None
            else:
                await _verify_staging(bc, number, stage, rows)

        encoded = {key: _json_quantity(value) for key, value in stage.posting.intended.items()}
        try:
            for row in rows:
                key = row["id"]
                if key in stage.applied or stage.original[key] == stage.posting.intended[key]:
                    continue
                # Capture both values and the line ID before the request can be interrupted.
                stage.pending = key
                await bc.patch("salesOrderLines", key, {"shipQuantity": encoded[key]},
                               etag=row["@odata.etag"], parent=parent)
                stage.applied.add(key)
                stage.pending = None
        except BusinessCentralPreconditionFailed:
            stage.pending = None
            if stage.applied:
                await _restore(bc, number, stage)
            entry.staging = None
            if retry:
                raise ProblemError(409, "Order lines changed while staging the shipment.") from None
            continue
        except (BusinessCentralUncertain, TimeoutError):
            raise _unresolved() from None
        except BusinessCentralError:
            # The client distinguishes definitive failure from an uncertain write.
            stage.pending = None
            if stage.applied:
                await _restore(bc, number, stage)
            entry.staging = None
            raise

        staged = await bc.list("salesOrderLines", parent=parent)
        await _verify_staging(bc, number, stage, staged)
        posting = stage.posting
        entry.staging = None
        return posting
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
        if not (entry.action_returned and fully_shipped and not rows):
            raise _unresolved()
        if await bc.list("salesOrders", where={"number": entry.order_number}, top=1):
            raise _unresolved()

    latest = await _latest_shipment(bc, entry.order_number)
    if not latest or (posting.prior_number is not None and latest <= posting.prior_number):
        raise _unresolved()
    # API v2.0 cannot link a document to this confirmation. Exclusive Business
    # Central fulfillment access is a production prerequisite, not an adapter lock guarantee.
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
            entry = state.by_id[shipment_id] = Confirmation(number, fingerprint)

        if entry.posting is None:
            try:
                entry.posting = await _stage(bc, entry, requested)
            except BaseException:
                stage = entry.staging
                if stage is not None and (stage.pending is not None or stage.applied or stage.restoring):
                    state.blocked_orders.add(number)
                else:
                    state.blocked_orders.discard(number)
                    del state.by_id[shipment_id]
                raise
            state.blocked_orders.add(number)
            try:
                await bc.action("salesOrders", entry.posting.order_id, "shipAndInvoice")
                entry.action_returned = True
            except (BusinessCentralUncertain, TimeoutError):
                pass

        result = await _reconcile(bc, entry, entry.posting)
        entry.result = result
        entry.posting = None
        state.blocked_orders.remove(number)
        return result
