"""Fabrikam pull endpoint (integration-standards.md#project-layout)."""

import asyncio
import base64
import binascii
import hmac
import json
import re
import secrets
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, WithJsonSchema

from app.bc_client import BusinessCentral, get_bc
from app.erp.list_ready_orders import (
    ORDER_NUMBER_PATTERN,
    InvalidOrderData,
    OrderPosition,
    list_ready_orders,
)
from app.errors import ProblemError

router = APIRouter()
_CURSOR_KEY = secrets.token_bytes(32)
_CURSOR_CONTEXT = b"fabrikam/v1/list-ready-orders\x00"
# Leave time for the template middleware and response serialization.
_PULL_TIMEOUT_SECONDS = 9.5

_ISO_COUNTRIES = frozenset("""
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR
GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP
KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS
MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU
RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ
UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
""".split())


def _country(value: Any) -> str:
    if not isinstance(value, str) or value not in _ISO_COUNTRIES:
        raise ValueError("Expected an ISO 3166-1 alpha-2 code")
    return value


def _integer_query(value: Any) -> Any:
    if isinstance(value, str) and not re.fullmatch(r"[0-9]+", value):
        raise ValueError("Expected an integer")
    return value


class ContractModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, strict=True)


class Customer(ContractModel):
    number: str = Field(min_length=1)
    name: str


class ShipTo(ContractModel):
    name: str = Field(max_length=100)
    address_line_1: str = Field(alias="addressLine1", max_length=100)
    address_line_2: str | None = Field(default=None, alias="addressLine2", max_length=50)
    city: str = Field(max_length=30)
    state: str | None = Field(default=None, max_length=30)
    postal_code: str = Field(alias="postalCode", max_length=20)
    country: Annotated[str, BeforeValidator(_country)] = Field(pattern=r"^[A-Z]{2}$")


class Contact(ContractModel):
    name: str | None = None
    phone: str | None = None
    email: Annotated[str, WithJsonSchema({"type": "string", "format": "email"})] | None = None


class OrderLine(ContractModel):
    line_number: int = Field(alias="lineNumber")
    sku: str = Field(min_length=1, max_length=20)
    description: str | None = None
    quantity: Annotated[
        Decimal,
        Field(gt=0, allow_inf_nan=False),
        WithJsonSchema({"type": "number", "exclusiveMinimum": 0}, mode="serialization"),
    ]
    unit_of_measure: str = Field(alias="unitOfMeasure", min_length=1, max_length=10)


class Order(ContractModel):
    order_number: str = Field(alias="orderNumber", pattern=ORDER_NUMBER_PATTERN)
    order_date: date = Field(alias="orderDate")
    requested_delivery_date: date | None = Field(default=None, alias="requestedDeliveryDate")
    service_level: Literal["STANDARD", "EXPEDITED", "OVERNIGHT"] = Field(alias="serviceLevel")
    allow_partial_shipment: bool = Field(alias="allowPartialShipment")
    customer: Customer
    ship_to: ShipTo = Field(alias="shipTo")
    contact: Contact = Field(default_factory=Contact)
    lines: list[OrderLine] = Field(min_length=1)


class OrderPage(ContractModel):
    orders: list[Order]
    next_cursor: str | None = Field(alias="nextCursor", max_length=512)


def _cursor_mac(payload: bytes) -> bytes:
    return hmac.digest(_CURSOR_KEY, _CURSOR_CONTEXT + payload, "sha256")


def _base64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _encode_cursor(position: OrderPosition) -> str:
    order_date, number = position
    payload = f"{order_date.isoformat()}:{number}".encode("ascii")
    return _base64url(payload + _cursor_mac(payload))


def _decode_cursor(token: str) -> OrderPosition:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise ProblemError(400)
    try:
        raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
    except binascii.Error:
        raise ProblemError(400) from None
    payload, signature = raw[:-32], raw[-32:]
    if _base64url(raw) != token or not hmac.compare_digest(signature, _cursor_mac(payload)):
        raise ProblemError(400)
    # The authenticated payload was constructed from a validated order position.
    day, number = payload.decode("ascii").split(":", 1)
    return date.fromisoformat(day), number


def _render_json(value: Any) -> str:
    """Encode the validated page without turning Decimal into a string or float."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return json.dumps(value.isoformat())
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(key) + ":" + _render_json(item) for key, item in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_render_json(item) for item in value) + "]"
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


@router.get("/orders", operation_id="listReadyOrders", response_model=OrderPage, tags=["orders"])
async def get_ready_orders(
    request: Request,
    status: Annotated[Literal["ready"], Query()],
    bc: Annotated[BusinessCentral, Depends(get_bc)],
    limit: Annotated[int, Query(ge=1, le=100), BeforeValidator(_integer_query)] = 50,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> Response:
    if any(len(request.query_params.getlist(key)) > 1 for key in ("status", "limit", "cursor")):
        raise ProblemError(400)
    after = _decode_cursor(cursor) if cursor is not None else None
    try:
        async with asyncio.timeout(_PULL_TIMEOUT_SECONDS):
            orders, continuation = await list_ready_orders(bc, limit=limit, after=after)
        page = OrderPage.model_validate({
            "orders": orders,
            "next_cursor": _encode_cursor(continuation) if continuation is not None else None,
        })
    except TimeoutError:
        raise ProblemError(503) from None
    except (InvalidOrderData, ValidationError):
        raise ProblemError(502) from None
    return Response(
        content=_render_json(page.model_dump(by_alias=True, exclude_unset=True)),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )
