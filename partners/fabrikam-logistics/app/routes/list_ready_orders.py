"""Ready-order wire models and route (integration-standards.md#project-layout)."""

import asyncio
import re
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, field_validator
from pydantic.json_schema import SkipJsonSchema

from app.bc_client import BusinessCentral, get_bc
from app.erp.list_ready_orders import InvalidCursor, InvalidReadyOrder, decode_cursor, read_ready_page
from app.errors import ProblemError

router = APIRouter()

# Leave time in the ten-second request budget for middleware and serialization.
_WORK_BUDGET_SECONDS = 9.8
_ISO_COUNTRIES = frozenset("""
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR
GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT
JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM
MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR
PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH
TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
""".split())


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
    def validate_country(cls, value: str) -> str:
        if value not in _ISO_COUNTRIES:
            raise ValueError("Unassigned country code")
        return value


class Contact(WireModel):
    name: str | None = None
    phone: str | None = None
    email: str | None = Field(default=None, json_schema_extra={"format": "email"})


class OrderLine(WireModel):
    line_number: int = Field(alias="lineNumber")
    sku: str = Field(max_length=20)
    description: str | None = None
    quantity: float = Field(gt=0, allow_inf_nan=False)
    unit_of_measure: str = Field(alias="unitOfMeasure", max_length=10)


class Order(WireModel):
    order_number: str = Field(alias="orderNumber", pattern=r"^[A-Z0-9-]{1,20}$")
    order_date: date = Field(alias="orderDate")
    requested_delivery_date: date | None = Field(default=None, alias="requestedDeliveryDate")
    service_level: Literal["STANDARD", "EXPEDITED", "OVERNIGHT"] = Field(alias="serviceLevel")
    allow_partial_shipment: bool = Field(alias="allowPartialShipment")
    customer: Customer
    ship_to: Address = Field(alias="shipTo")
    contact: Contact | SkipJsonSchema[None] = None
    lines: list[OrderLine] = Field(min_length=1)


class OrderPage(WireModel):
    orders: list[Order]
    next_cursor: str | None = Field(alias="nextCursor")


def _parse_limit(value: object) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        digits = value.lstrip("0")
        if len(digits) <= 3:
            return int(digits or "0")
    raise ValueError("Expected an integer page limit")


@router.get(
    "/orders",
    operation_id="listReadyOrders",
    tags=["orders"],
    response_model=OrderPage,
    response_model_exclude_unset=True,
)
async def list_ready_orders(
    request: Request,
    status: Annotated[Literal["ready"], Query()],
    bc: Annotated[BusinessCentral, Depends(get_bc)],
    limit: Annotated[int, BeforeValidator(_parse_limit), Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> OrderPage:
    """Use template authentication and problem handlers (integration-standards.md#error-contract)."""
    if any(len(request.query_params.getlist(name)) > 1 for name in ("status", "limit", "cursor")):
        raise ProblemError(400)
    try:
        after = None if cursor is None else decode_cursor(cursor)
    except InvalidCursor:
        raise ProblemError(400) from None

    try:
        async with asyncio.timeout(_WORK_BUDGET_SECONDS):
            return OrderPage.model_validate(await read_ready_page(bc, limit=limit, after=after))
    except TimeoutError:
        raise ProblemError(503) from None
    except (InvalidReadyOrder, ValidationError):
        raise ProblemError(502) from None
