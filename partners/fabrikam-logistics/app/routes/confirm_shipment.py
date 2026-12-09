"""Fabrikam shipment contract (integration-standards.md#idempotency)."""

import asyncio
import hashlib
import json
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
_UTC_TIMESTAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.([0-9]+))?(?:[Zz]|\+00:00)"
)


def _number(value: object) -> object:
    if type(value) not in (int, float, Decimal):
        raise ValueError("Must be a JSON number.")
    return value


def _utc_timestamp(value: object) -> str:
    match = _UTC_TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("Must be an RFC 3339 UTC timestamp.")
    second, fraction = match.groups()
    second = second.upper()
    datetime.fromisoformat(second + "+00:00")
    fraction = (fraction or "").rstrip("0")
    return second + ("." + fraction if fraction else "") + "Z"


PositiveDecimal = Annotated[Decimal, Field(gt=0, allow_inf_nan=False), BeforeValidator(_number)]
UtcTimestamp = Annotated[str, BeforeValidator(_utc_timestamp)]


class RequestModel(BaseModel):
    model_config = ConfigDict(populate_by_name=False, extra="ignore", strict=True)


class Carrier(RequestModel):
    code: Literal["UPS", "FEDEX", "USPS", "DHL", "LTL"]
    service: str | None = None


class Package(RequestModel):
    tracking_number: str = Field(alias="trackingNumber", min_length=1, max_length=50)
    weight_lb: PositiveDecimal | None = Field(default=None, alias="weightLb", strict=False)


class ShipmentLine(RequestModel):
    line_number: StrictInt = Field(alias="lineNumber")
    sku: str
    quantity_shipped: PositiveDecimal = Field(alias="quantityShipped", strict=False)


class ShipmentConfirmation(RequestModel):
    fabrikam_shipment_id: str = Field(alias="fabrikamShipmentId", pattern=r"^FSH-[0-9]{4}-[0-9]{6}$")
    shipped_at: UtcTimestamp = Field(alias="shippedAt", json_schema_extra={"format": "date-time"})
    carrier: Carrier
    packages: list[Package] = Field(min_length=1)
    lines: list[ShipmentLine] = Field(min_length=1)


class ShipmentResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    order_number: str = Field(alias="orderNumber")
    shipment_number: str = Field(alias="shipmentNumber")
    fully_shipped: bool = Field(alias="fullyShipped")


def _decimal_key(value: object) -> str:
    if not isinstance(value, Decimal):
        raise TypeError("Unexpected value in validated shipment")
    _, digits, exponent = value.as_tuple()
    coefficient = "".join(map(str, digits))
    trimmed = coefficient.rstrip("0")
    return f"{trimmed}e{exponent + len(coefficient) - len(trimmed)}"


def _fingerprint(body: ShipmentConfirmation) -> str:
    normalized = json.dumps(
        body.model_dump(by_alias=True), sort_keys=True, separators=(",", ":"), default=_decimal_key,
    )
    return hashlib.sha256(normalized.encode("ascii")).hexdigest()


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
        state = getattr(request.app.state, "shipment_confirmations", None)
        if state is None:
            state = request.app.state.shipment_confirmations = ShipmentState()
        try:
            async with asyncio.timeout(9):
                result = await confirm_shipment(
                    bc, state, order_number, body.fabrikam_shipment_id, _fingerprint(body),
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
