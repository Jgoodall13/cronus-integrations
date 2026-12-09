"""Apply the blank/identical/conflict rule (bc-api-playbook.md#external-document-no)."""

from app.bc_client import (
    BusinessCentral,
    BusinessCentralNotFound,
    BusinessCentralPreconditionFailed,
    BusinessCentralUncertain,
)
from app.errors import ProblemError
from app.locks import order_lock


def _already_acknowledged(order: dict, reference: str) -> bool:
    stored = order["externalDocumentNumber"]
    if stored == reference:
        return True
    if stored != "":
        raise ProblemError(409, detail="The order already has a different reference.")
    return False


async def acknowledge_order(
    bc: BusinessCentral, order_number: str, reference: str
) -> str:
    """Set the reference once, using the live ETag (integration-standards.md#concurrency)."""
    async with order_lock(order_number):
        try:
            matches = await bc.list("salesOrders", where={"number": order_number}, top=1)
            if not matches:
                raise ProblemError(404, detail="The order was not found.")

            order = matches[0]
            order_id = order["id"]
            for attempt in range(2):
                if _already_acknowledged(order, reference):
                    return reference

                try:
                    updated = await bc.patch(
                        "salesOrders",
                        order_id,
                        {"externalDocumentNumber": reference},
                        etag=order["@odata.etag"],
                    )
                except BusinessCentralPreconditionFailed:
                    order = await bc.get("salesOrders", order_id)
                    if _already_acknowledged(order, reference):
                        return reference
                    if attempt == 1:
                        raise ProblemError(
                            409, detail="The order changed during acknowledgement."
                        ) from None
                except BusinessCentralUncertain:
                    # A lost write response is not permission to issue another PATCH.
                    order = await bc.get("salesOrders", order_id)
                    if _already_acknowledged(order, reference):
                        return reference
                    raise
                else:
                    return updated["externalDocumentNumber"]
        except BusinessCentralNotFound:
            raise ProblemError(404, detail="The order was not found.") from None
