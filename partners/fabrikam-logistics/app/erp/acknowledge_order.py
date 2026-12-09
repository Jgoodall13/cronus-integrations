"""Acknowledge a sales order without replacing an existing reference.

See bc-api-playbook.md#external-document-no and
integration-standards.md#concurrency.
"""

from typing import Any

from app.bc_client import (
    BusinessCentral,
    BusinessCentralError,
    BusinessCentralNotFound,
    BusinessCentralPreconditionFailed,
    BusinessCentralUncertain,
)
from app.errors import ProblemError
from app.locks import order_lock

_ORDERS = "salesOrders"
_REFERENCE = "externalDocumentNumber"


async def _find_order(bc: BusinessCentral, order_number: str) -> dict[str, Any]:
    rows = await bc.list(_ORDERS, where={"number": order_number}, top=1)
    if not rows:
        raise ProblemError(404, detail="Order not found.")
    return rows[0]


def _needs_update(order: dict[str, Any], fabrikam_order_id: str) -> bool:
    reference = order[_REFERENCE]
    if reference == fabrikam_order_id:
        return False
    if reference != "":
        raise ProblemError(409, detail="The order already has a different reference.")
    return True


async def _reconcile_acknowledgement(
    bc: BusinessCentral, order_id: str, fabrikam_order_id: str
) -> None:
    """Read by immutable ID and return success only if the reference is confirmed."""
    detail = "The acknowledgement could not be confirmed."
    try:
        order = await bc.get(_ORDERS, order_id)
    except BusinessCentralError as exc:
        raise ProblemError(503, detail=detail) from exc
    if order[_REFERENCE] != fabrikam_order_id:
        raise ProblemError(503, detail=detail)


async def acknowledge_order(
    bc: BusinessCentral, order_number: str, fabrikam_order_id: str
) -> None:
    """Hold the template order lock through the write and any reconciliation."""
    async with order_lock(order_number):
        try:
            order = await _find_order(bc, order_number)
            order_id = order["id"]
            for attempt in range(2):
                if not _needs_update(order, fabrikam_order_id):
                    return
                try:
                    await bc.patch(
                        _ORDERS,
                        order_id,
                        {_REFERENCE: fabrikam_order_id},
                        etag=order["@odata.etag"],
                    )
                except BusinessCentralPreconditionFailed as exc:
                    if attempt == 1:
                        raise ProblemError(
                            409, detail="The order changed during acknowledgement."
                        ) from exc
                    order = await bc.get(_ORDERS, order_id)
                except BusinessCentralUncertain:
                    await _reconcile_acknowledgement(bc, order_id, fabrikam_order_id)
                    return
                else:
                    return
        except BusinessCentralNotFound as exc:
            raise ProblemError(404, detail="Order not found.") from exc
