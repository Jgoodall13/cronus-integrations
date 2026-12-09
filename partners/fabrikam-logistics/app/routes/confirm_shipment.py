"""Fabrikam shipment contract (integration-standards.md#idempotency)."""

import asyncio
import hashlib
import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictInt

from app.bc_client import BusinessCentral, get_bc
from app.erp.confirm_shipment import RequestedLine, ShipmentState, confirm_shipment
from app.errors import ProblemError
from app.idempotency import IdempotencyStore, get_idempotency_store, run_idempotent
from app.settings import IDEMPOTENCY_HEADER

router = APIRouter()


def _number(value: object) -> object:
    if type(value) not in (int, float, Decimal):
        raise ValueError("Must be a JSON number.")
    return value


def _utc_timestamp(value: object) -> object:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]+)?(?:[Zz]|\+00:00)", value,
    ):
        raise ValueError("Must be an RFC 3339 UTC timestamp.")
    return value


PositiveDecimal = Annotated[Decimal, Field(gt=0, allow_inf_nan=False), BeforeValidator(_number)]
UtcTimestamp = Annotated[datetime, BeforeValidator(_utc_timestamp)]


class ContractModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class Carrier(ContractModel):
    code: Literal["UPS", "FEDEX", "USPS", "DHL", "LTL"]
    service: str | None = None


class Package(ContractModel):
    tracking_number: str = Field(alias="trackingNumber", min_length=1, max_length=50)
    weight_lb: PositiveDecimal | None = Field(default=None, alias="weightLb")


class ShipmentLine(ContractModel):
    line_number: StrictInt = Field(alias="lineNumber")
    sku: str
    quantity_shipped: PositiveDecimal = Field(alias="quantityShipped")


class ShipmentConfirmation(ContractModel):
    fabrikam_shipment_id: str = Field(alias="fabrikamShipmentId", pattern=r"^FSH-[0-9]{4}-[0-9]{6}$")
    shipped_at: UtcTimestamp = Field(alias="shippedAt")
    carrier: Carrier
    packages: list[Package] = Field(min_length=1)
    lines: list[ShipmentLine] = Field(min_length=1)


class ShipmentResponse(ContractModel):
    order_number: str = Field(alias="orderNumber")
    shipment_number: str = Field(alias="shipmentNumber")
    fully_shipped: bool = Field(alias="fullyShipped")


@router.post(
    "/orders/{orderNumber}/shipments", operation_id="confirmShipment", status_code=201,
    response_model=ShipmentResponse,
    description=(
        "Posts a shipment and invoice. In v1, carrier, optional service, and each package "
        "tracking number are validated but not stored in Business Central. Shipped time and "
        "package weight are informational; the Fabrikam shipment ID is used for adapter deduplication."
    ),
)
async def post_confirm_shipment(
    request: Request,
    order_number: Annotated[str, Path(alias="orderNumber", pattern=r"^[A-Z0-9-]{1,20}$")],
    body: ShipmentConfirmation,
    idempotency_key: Annotated[UUID, Header(alias=IDEMPOTENCY_HEADER)],
    bc: BusinessCentral = Depends(get_bc),
    store: IdempotencyStore = Depends(get_idempotency_store),
) -> JSONResponse:
    async def run() -> JSONResponse:
        # No raw request data is retained here or added to the middleware's request log.
        fingerprint = hashlib.sha256(await request.body()).hexdigest()
        state = getattr(request.app.state, "shipment_confirmations", None)
        if state is None:
            state = request.app.state.shipment_confirmations = ShipmentState()
        try:
            async with asyncio.timeout(9):
                result = await confirm_shipment(
                    bc, state, order_number, body.fabrikam_shipment_id, fingerprint,
                    [RequestedLine(line.line_number, line.sku, line.quantity_shipped) for line in body.lines],
                )
        except TimeoutError:
            raise ProblemError(503, "Shipment processing exceeded its time budget.") from None
        response = ShipmentResponse(
            order_number=result.order_number, shipment_number=result.shipment_number,
            fully_shipped=result.fully_shipped,
        )
        return JSONResponse(status_code=201, content=response.model_dump(by_alias=True))

    return await run_idempotent(request, store, "confirmShipment", run)
