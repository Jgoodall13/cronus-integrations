"""Acknowledge a sales order without overwriting its existing reference."""

from app.bc_client import (
    BusinessCentral,
    BusinessCentralNotFound,
    BusinessCentralPreconditionFailed,
    BusinessCentralUncertain,
)
from app.errors import ProblemError
from app.locks import order_lock


async def _confirm_uncertain_write(
    bc: BusinessCentral, order_id: str, order_number: str, fabrikam_order_id: str
) -> None:
    """Reconcile by reading; never repeat an ambiguous write in this attempt."""
    try:
        current = await bc.get("salesOrders", order_id)
    except BusinessCentralNotFound:
        current = None

    if (
        current is not None
        and current["number"] == order_number
        and current["externalDocumentNumber"] == fabrikam_order_id
    ):
        return
    raise ProblemError(503, detail="The acknowledgement could not be confirmed.")


async def acknowledge_order(
    bc: BusinessCentral, order_number: str, fabrikam_order_id: str
) -> None:
    """Apply the blank-only rule in bc-api-playbook.md#external-document-no.

    Hold the template order lock through lookup, PATCH, and any read-back.
    A stale ETag permits one retry under integration-standards.md#concurrency.
    """
    async with order_lock(order_number):
        try:
            await _acknowledge_locked(bc, order_number, fabrikam_order_id)
        except BusinessCentralNotFound:
            raise ProblemError(404, detail="Order not found.") from None


async def _acknowledge_locked(
    bc: BusinessCentral, order_number: str, fabrikam_order_id: str
) -> None:
    orders = await bc.list("salesOrders", where={"number": order_number})
    current = next((row for row in orders if row["number"] == order_number), None)
    if current is None:
        raise ProblemError(404, detail="Order not found.")
    order_id = current["id"]

    for attempt in range(2):
        if current["number"] != order_number:
            raise ProblemError(404, detail="Order not found.")
        reference = current["externalDocumentNumber"]
        if reference == fabrikam_order_id:
            return
        if reference != "":
            raise ProblemError(409, detail="The order already has a different reference.")

        try:
            await bc.patch(
                "salesOrders",
                order_id,
                {"externalDocumentNumber": fabrikam_order_id},
                etag=current["@odata.etag"],
            )
        except BusinessCentralPreconditionFailed:
            if attempt == 1:
                raise ProblemError(409, detail="The order changed during acknowledgement.") from None
            current = await bc.get("salesOrders", order_id)
        except BusinessCentralUncertain:
            await _confirm_uncertain_write(bc, order_id, order_number, fabrikam_order_id)
            return
        else:
            return
