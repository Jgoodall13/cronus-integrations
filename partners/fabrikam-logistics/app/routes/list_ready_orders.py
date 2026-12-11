"""Ready-order wire contract (integration-standards.md#project-layout)."""

import asyncio
import base64
import binascii
import json
import logging
import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.bc_client import BusinessCentral, get_bc
from app.erp.list_ready_orders import Position, SourceDataError, read_ready_orders
from app.errors import ProblemError

router = APIRouter()
logger = logging.getLogger(__name__)
_ORDER_NUMBER = r"^[A-Z0-9-]{1,20}$"
_INVALID_QUERY = "Invalid ready-order query."


class WireModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore", strict=True)


class Customer(WireModel):
    number: str
    name: str


class Address(WireModel):
    name: str = Field(max_length=100)
    address_line_1: str = Field(alias="addressLine1", max_length=100)
    address_line_2: str | None = Field(default=None, alias="addressLine2", max_length=50)
    city: str = Field(max_length=30)
    state: str | None = Field(default=None, max_length=30)
    postal_code: str = Field(alias="postalCode", max_length=20)
    country: str = Field(pattern=r"^[A-Z]{2}$")


class Contact(WireModel):
    name: str | None = None
    phone: str | None = None
    email: str | None = Field(default=None, json_schema_extra={"format": "email"})


class OrderLine(WireModel):
    line_number: int = Field(alias="lineNumber")
    sku: str = Field(min_length=1, max_length=20)
    description: str | None = None
    quantity: Decimal = Field(gt=0, allow_inf_nan=False)
    unit_of_measure: str = Field(alias="unitOfMeasure", max_length=10)


class Order(WireModel):
    order_number: str = Field(alias="orderNumber", pattern=_ORDER_NUMBER)
    order_date: date = Field(alias="orderDate")
    requested_delivery_date: date | None = Field(default=None, alias="requestedDeliveryDate")
    service_level: Literal["STANDARD", "EXPEDITED", "OVERNIGHT"] = Field(alias="serviceLevel")
    allow_partial_shipment: bool = Field(alias="allowPartialShipment")
    customer: Customer
    ship_to: Address = Field(alias="shipTo")
    contact: Contact | None = None
    lines: list[OrderLine] = Field(min_length=1)


class OrderPage(WireModel):
    orders: list[Order]
    next_cursor: str | None = Field(alias="nextCursor", max_length=512)


def _encode_cursor(position: Position) -> str:
    day, number = position
    payload = f"v1:{day.isoformat()}:{number}".encode("ascii")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(token: str) -> Position:
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", token):
            raise ValueError
        payload = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        version, day, number = payload.decode("ascii").split(":")
        if version != "v1" or not re.fullmatch(_ORDER_NUMBER, number):
            raise ValueError
        position = (date.fromisoformat(day), number)
        if position[0] == date.min or _encode_cursor(position) != token:
            raise ValueError
        return position
    except (ValueError, binascii.Error):
        raise ProblemError(400, detail=_INVALID_QUERY) from None


def _encode_json(value: object) -> str:
    """Write validated Decimals as exact JSON numbers, not strings or floats."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return json.dumps(value.isoformat())
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(key) + ":" + _encode_json(item) for key, item in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(_encode_json, value)) + "]"
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


class OrderPageResponse(JSONResponse):
    def render(self, content: object) -> bytes:
        return _encode_json(content).encode("utf-8")


@router.get("/orders", operation_id="listReadyOrders", response_model=OrderPage)
async def list_ready_orders(
    request: Request,
    status: Annotated[Literal["ready"], Query()],
    bc: Annotated[BusinessCentral, Depends(get_bc)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> OrderPageResponse:
    """The template authenticates before FastAPI validates the query."""
    params = request.query_params
    if any(len(params.getlist(name)) > 1 for name in ("status", "limit", "cursor")):
        raise ProblemError(400, detail=_INVALID_QUERY)
    if "limit" in params and not re.fullmatch(r"[0-9]+", params["limit"]):
        raise ProblemError(400, detail=_INVALID_QUERY)
    after = _decode_cursor(cursor) if cursor is not None else None

    try:
        # Several safe reads may be needed for one partner request. Bound the
        # operation as a whole; the client still owns all individual retries.
        async with asyncio.timeout(9.5):
            candidates = await read_ready_orders(bc, limit=limit, after=after)
            orders = []
            for candidate in candidates:
                try:
                    orders.append(Order.model_validate(candidate.data))
                except ValidationError:
                    raise SourceDataError(candidate.record_id, "wire_validation") from None
            page = OrderPage(
                orders=orders[:limit],
                next_cursor=_encode_cursor(candidates[limit - 1].position) if len(orders) > limit else None,
            )
            # Keep explicit null dates and nextCursor; omit an absent contact.
            return OrderPageResponse(page.model_dump(by_alias=True, exclude_unset=True))
    except TimeoutError:
        raise ProblemError(503, detail="Ready orders are temporarily unavailable.") from None
    except SourceDataError as exc:
        # Diagnostic event separate from the template's request access log.
        # Do not log validation exceptions: their inputs can contain personal data.
        logger.warning(
            "Ready-order source data failed validation",
            extra={"source_record_id": exc.record_id, "source_failure": exc.stage},
        )
        raise ProblemError(502, detail="Ready-order source data could not be validated.") from None
