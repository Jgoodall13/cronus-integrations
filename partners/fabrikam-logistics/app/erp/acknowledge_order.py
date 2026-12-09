"""Confirm a Fabrikam reference without replacing an existing one.

See bc-api-playbook.md#external-document-no and integration-standards.md#concurrency.
"""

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

# Positive evidence from this adapter, not a guess based on a reference's format.
# Order numbers can be reused, so evidence also binds the Business Central ID.
_confirmed: dict[str, tuple[str, str]] = {}


def has_confirmed_acknowledgement(
    order_number: str, order_id: str, reference: str,
) -> bool:
    """Check the current order and reference while holding the shared order lock."""
    return _confirmed.get(order_number) == (str(order_id), reference)


def _is_confirmed(record: dict, reference: str) -> bool:
    stored = record[_REFERENCE]
    if stored == reference:
        return True
    if stored != "":
        raise ProblemError(409, detail="The order already has a different reference.")
    return False


async def _confirm_reference(bc: BusinessCentral, record: dict, reference: str) -> None:
    order_id = record["id"]
    for attempt in range(2):
        if _is_confirmed(record, reference):
            return
        try:
            await bc.patch(
                _ORDERS, order_id, {_REFERENCE: reference}, etag=record["@odata.etag"],
            )
        except BusinessCentralPreconditionFailed:
            record = await bc.get(_ORDERS, order_id)
            if _is_confirmed(record, reference):
                return
            if attempt == 1:
                raise ProblemError(409, detail="The order changed during acknowledgement.") from None
        except BusinessCentralUncertain:
            # Do not retry the PATCH here, even if the read still shows a blank.
            try:
                current = await bc.get(_ORDERS, order_id)
            except BusinessCentralNotFound:
                raise ProblemError(503, detail="The acknowledgement could not be confirmed.") from None
            if _is_confirmed(current, reference):
                return
            raise ProblemError(503, detail="The acknowledgement could not be confirmed.") from None
        else:
            return


async def acknowledge_order(bc: BusinessCentral, order_number: str, reference: str) -> None:
    """Hold the template order lock through the write, reconciliation and confirmation."""
    if not 1 <= len(reference) <= 35:
        raise ProblemError(422, detail="Invalid Fabrikam order reference.")

    async with order_lock(order_number):
        try:
            matches = await bc.list(_ORDERS, where={"number": order_number})
            record = next((row for row in matches if row["number"] == order_number), None)
            if record is None:
                raise ProblemError(404, detail="Order not found.")
            await _confirm_reference(bc, record, reference)
        except BusinessCentralNotFound:
            raise ProblemError(404, detail="Order not found.") from None

        _confirmed[order_number] = (str(record["id"]), reference)
