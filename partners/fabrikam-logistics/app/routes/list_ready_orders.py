"""Fabrikam ready-order wire contract (integration-standards.md#naming)."""

import asyncio
import json
import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, WithJsonSchema, field_validator

from app.bc_client import BusinessCentral, get_bc
from app.erp.list_ready_orders import ORDER_NUMBER_PATTERN, InvalidReadyOrder, ReadyPosition, list_ready_orders
from app.errors import ProblemError

router = APIRouter()

# Officially assigned ISO 3166-1 alpha-2 codes (not reserved or user-assigned codes).
_COUNTRIES = frozenset("""
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR
GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP
KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ
NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ
TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
""".split())

# Unadorned dot-atom mailbox with DNS labels, not a display name or a URI.
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_EMAIL = re.compile(rf"{_ATOM}(?:\.{_ATOM})*@{_LABEL}(?:\.{_LABEL})+")


class WireModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, strict=True, hide_input_in_errors=True)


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

    @field_validator("country")
    @classmethod
    def assigned_country(cls, value: str) -> str:
        if value not in _COUNTRIES:
            raise ValueError("Unassigned country code")
        return value


class Contact(WireModel):
    name: str | None = None
    phone: str | None = None
    email: str | None = Field(default=None, json_schema_extra={"format": "email"})

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str | None) -> str | None:
        if value is not None and (
            len(value) > 254 or len(value.split("@", 1)[0]) > 64 or not _EMAIL.fullmatch(value)
        ):
            raise ValueError("Invalid email address")
        return value


class OrderLine(WireModel):
    line_number: int = Field(alias="lineNumber")
    sku: str = Field(max_length=20)
    description: str | None = None
    quantity: Annotated[
        Decimal,
        Field(gt=0, allow_inf_nan=False),
        WithJsonSchema({"type": "number", "exclusiveMinimum": 0}, mode="serialization"),
    ]
    unit_of_measure: str = Field(alias="unitOfMeasure", max_length=10)


class Order(WireModel):
    order_number: str = Field(alias="orderNumber", pattern=ORDER_NUMBER_PATTERN)
    order_date: date = Field(alias="orderDate")
    requested_delivery_date: date | None = Field(default=None, alias="requestedDeliveryDate")
    service_level: Literal["STANDARD", "EXPEDITED", "OVERNIGHT"] = Field(alias="serviceLevel")
    allow_partial_shipment: bool = Field(alias="allowPartialShipment")
    customer: Customer
    ship_to: Address = Field(alias="shipTo")
    contact: Contact = Field(default_factory=Contact)
    lines: list[OrderLine] = Field(min_length=1)


class OrderPage(WireModel):
    orders: list[Order]
    next_cursor: str | None = Field(alias="nextCursor", max_length=512)


def _json(value: object) -> str:
    """Serialize validated decimals as exact JSON numbers, not floats or strings."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        value = value.isoformat()
    if isinstance(value, dict):
        return "{" + ",".join(f"{_json(key)}:{_json(item)}" for key, item in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(_json, value)) + "]"
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


class _OrderPageResponse(JSONResponse):
    def render(self, content: object) -> bytes:
        return _json(content).encode("utf-8")


def _parse_limit(value: object) -> int:
    # Query values arrive as strings; do not let coercion accept 1.0 or 1e1.
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        raise ValueError("Expected an integer limit")
    digits = value.lstrip("0") or "0"
    if len(digits) > 3:
        raise ValueError("Limit is out of range")
    return int(digits)


@router.get("/orders", operation_id="listReadyOrders", response_model=OrderPage)
async def list_ready_orders_route(
    request: Request,
    bc: Annotated[BusinessCentral, Depends(get_bc)],
    status: Annotated[Literal["ready"], Query()],
    limit: Annotated[int, BeforeValidator(_parse_limit), Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> JSONResponse:
    """Authenticate in middleware and return only the validated partner shape."""
    if any(len(request.query_params.getlist(name)) > 1 for name in ("status", "limit", "cursor")):
        raise ProblemError(400, detail="Repeated ready-order query parameter.")
    try:
        after = ReadyPosition.decode(cursor) if cursor is not None else None
    except ValueError:
        raise ProblemError(400, detail="Invalid ready-order cursor.") from None

    try:
        # Bound the whole scan, not just individual client calls. Leave time to
        # render the page and finish the template middleware's request handling.
        async with asyncio.timeout(9.5):
            orders, next_position = await list_ready_orders(bc, limit, after)
        # Validate order numbers before encoding one into a cursor.
        page = OrderPage(orders=orders, next_cursor=None)
        if next_position is not None:
            page.next_cursor = next_position.encode()
    except TimeoutError:
        raise ProblemError(503, detail="Business Central is temporarily unavailable.") from None
    except (InvalidReadyOrder, ValidationError):
        raise ProblemError(502, detail="Business Central returned invalid ready-order data.") from None
    return _OrderPageResponse(page.model_dump(by_alias=True, exclude_unset=True))
