"""Read the live ready set through the template client (bc-api-playbook.md#ready-orders)."""

import base64
import binascii
import re
from datetime import date
from decimal import Decimal
from uuid import UUID

from app.bc_client import BusinessCentral

OrderKey = tuple[str, str]

_EMAIL = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
    r"(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
)


class InvalidCursor(ValueError):
    """The supplied cursor is not a canonical v1 continuation."""


class InvalidReadyOrder(ValueError):
    """Business Central data cannot be represented by the partner contract."""


def _encode_cursor(key: OrderKey) -> str:
    day, order_id = key
    payload = f"1:{day}:{order_id}".encode("ascii")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_cursor(token: str) -> OrderKey:
    """Decode a sort key, never a BC filter or paging URL."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", token):
        raise InvalidCursor
    try:
        payload = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        version, raw_day, raw_id = payload.decode("ascii").split(":")
        day = _required_date(raw_day)
        key = (day.isoformat(), str(UUID(raw_id)))
    except (binascii.Error, ValueError):
        raise InvalidCursor from None
    if version != "1" or _encode_cursor(key) != token:
        raise InvalidCursor
    return key


def _required_date(value: str) -> date:
    if not isinstance(value, str):
        raise ValueError
    parsed = date.fromisoformat(value)
    if parsed == date.min or parsed.isoformat() != value:
        raise ValueError
    return parsed


def _optional_date(value: str | None) -> date | None:
    return None if value in (None, "", "0001-01-01") else _required_date(value)


def _blank_to_none(value: str | None) -> str | None:
    return None if value == "" else value


def _usable_email(value: object) -> str | None:
    if isinstance(value, str) and len(value) <= 254 and _EMAIL.fullmatch(value):
        if len(value.split("@", 1)[0]) <= 64:
            return value
    return None


def _order_key(header: dict) -> OrderKey:
    raw_date = header.get("orderDate")
    if raw_date is None:
        raw_date = ""
    if not isinstance(raw_date, str):
        raise InvalidReadyOrder
    return raw_date, str(UUID(header["id"]))


def _exportable_lines(rows: list[dict]) -> list[dict]:
    lines = []
    for row in rows:
        if row["lineType"] != "Item":
            continue
        balance = Decimal(str(row["quantity"])) - Decimal(str(row["shippedQuantity"]))
        if not balance.is_finite():
            raise InvalidReadyOrder
        if balance <= 0:
            continue
        lines.append({
            "line_number": row["sequence"],
            "sku": row["lineObjectNumber"],
            "description": _blank_to_none(row.get("description")),
            "quantity": float(balance),
            "unit_of_measure": row["unitOfMeasureCode"],
        })
    return lines


def _export_order(header: dict, lines: list[dict]) -> dict:
    country = header["shipToCountry"]
    if isinstance(country, str) and country.isascii():
        country = country.strip().upper()
    order = {
        "order_number": header["number"],
        "order_date": _required_date(header["orderDate"]),
        "requested_delivery_date": _optional_date(header.get("requestedDeliveryDate")),
        "service_level": "STANDARD",
        "allow_partial_shipment": header["partialShipping"],
        "customer": {"number": header["customerNumber"], "name": header["customerName"]},
        "ship_to": {
            "name": header["shipToName"],
            "address_line_1": header["shipToAddressLine1"],
            "address_line_2": _blank_to_none(header.get("shipToAddressLine2")),
            "city": header["shipToCity"],
            "state": _blank_to_none(header.get("shipToState")),
            "postal_code": header["shipToPostCode"],
            "country": country,
        },
        "lines": lines,
    }
    contact = {
        "name": _blank_to_none(header.get("shipToContact")),
        "phone": _blank_to_none(header.get("phoneNumber")),
        "email": _usable_email(header.get("email")),
    }
    if any(value is not None for value in contact.values()):
        order["contact"] = contact
    return order


async def read_ready_page(
    bc: BusinessCentral, *, limit: int, after: OrderKey | None
) -> dict:
    """Seek by (date, GUID) in the current ready set, not by a shifting row offset."""
    # The template follows BC nextLinks but only exposes equality filters. Read all
    # matching headers, then apply the local tie-break and seek. Read child pages
    # only for candidates after the cursor, stopping at one qualifying lookahead.
    headers = await bc.list(
        "salesOrders",
        where={"status": "Open", "externalDocumentNumber": ""},
        orderby="orderDate asc",
    )
    try:
        candidates = sorted(((_order_key(row), row) for row in headers), key=lambda pair: pair[0])
    except (KeyError, ValueError, TypeError, AttributeError):
        raise InvalidReadyOrder from None

    orders = []
    last_key: OrderKey | None = None
    for key, header in candidates:
        if after is not None and key <= after:
            continue
        rows = await bc.list(
            "salesOrderLines", parent=("salesOrders", header["id"]), orderby="sequence asc"
        )
        try:
            lines = _exportable_lines(rows)
            if not lines:
                continue
            if last_key is not None and len(orders) == limit:
                return {"orders": orders, "next_cursor": _encode_cursor(last_key)}
            orders.append(_export_order(header, lines))
            last_key = key
        except (KeyError, ValueError, TypeError, ArithmeticError):
            raise InvalidReadyOrder from None
    return {"orders": orders, "next_cursor": None}
