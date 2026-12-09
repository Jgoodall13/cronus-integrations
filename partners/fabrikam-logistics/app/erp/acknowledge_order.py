"""Confirm a Fabrikam reference without replacing an existing one."""

import asyncio
from dataclasses import dataclass

from app.bc_client import (
    BusinessCentral,
    BusinessCentralNotFound,
    BusinessCentralPreconditionFailed,
    BusinessCentralUncertain,
)
from app.errors import ProblemError
from app.locks import order_lock

_ORDERS = "salesOrders"
_REFERENCE = "externalDocumentNumber"


@dataclass(frozen=True)
class AcknowledgementEvidence:
    order_number: str
    reference: str
    confirmed: bool


# Reuse the process-local acknowledgement evidence for interrupted writes.
_evidence: dict[str, AcknowledgementEvidence] = {}


def has_confirmed_acknowledgement(order_number: str, order_id: str, reference: str) -> bool:
    """Check the current order and reference while holding the shared order lock."""
    return _evidence.get(str(order_id)) == AcknowledgementEvidence(order_number, reference, True)


def _unresolved() -> ProblemError:
    return ProblemError(503, detail="The acknowledgement could not be confirmed.")


def _is_confirmed(record: dict, reference: str) -> bool:
    stored = record[_REFERENCE]
    if stored == reference:
        return True
    if stored != "":
        raise ProblemError(409, detail="The order already has a different reference.")
    return False


async def _confirm_reference(
    bc: BusinessCentral, record: dict, order_number: str, reference: str,
) -> None:
    order_id = record["id"]
    key = str(order_id)
    prior = _evidence.get(key)
    confirmed = AcknowledgementEvidence(order_number, reference, True)
    if prior is not None and not prior.confirmed:
        # A blank read does not prove that the earlier PATCH won't commit.
        if record[_REFERENCE] != prior.reference:
            _is_confirmed(record, reference)  # Preserve the different-reference conflict.
            raise _unresolved()
        _evidence[key] = AcknowledgementEvidence(prior.order_number, prior.reference, True)

    for attempt in range(2):
        if _is_confirmed(record, reference):
            _evidence[key] = confirmed
            return
        _evidence[key] = AcknowledgementEvidence(order_number, reference, False)
        try:
            await bc.patch(_ORDERS, order_id, {_REFERENCE: reference}, etag=record["@odata.etag"])
        except BusinessCentralPreconditionFailed:
            # A 412 definitively rejected this attempt.
            del _evidence[key]
            record = await bc.get(_ORDERS, order_id)
            if _is_confirmed(record, reference):
                _evidence[key] = confirmed
                return
            if attempt == 1:
                raise ProblemError(409, detail="The order changed during acknowledgement.") from None
        except (BusinessCentralUncertain, TimeoutError):
            try:
                current = await bc.get(_ORDERS, order_id)
            except BusinessCentralNotFound:
                raise _unresolved() from None
            if not _is_confirmed(current, reference):
                raise _unresolved() from None
            _evidence[key] = confirmed
            return
        except asyncio.CancelledError:
            # The request deadline interrupted a write that may have reached BC.
            raise
        except Exception:
            # Non-uncertain client errors are definitive per the client interface.
            del _evidence[key]
            raise
        else:
            _evidence[key] = confirmed
            return


async def acknowledge_order(bc: BusinessCentral, order_number: str, reference: str) -> None:
    if not 1 <= len(reference) <= 35:
        raise ProblemError(422, detail="Invalid Fabrikam order reference.")

    async with order_lock(order_number):
        try:
            matches = await bc.list(_ORDERS, where={"number": order_number})
            record = next((row for row in matches if row["number"] == order_number), None)
            if record is None:
                raise ProblemError(404, detail="Order not found.")
            await _confirm_reference(bc, record, order_number, reference)
        except BusinessCentralNotFound:
            raise ProblemError(404, detail="Order not found.") from None
