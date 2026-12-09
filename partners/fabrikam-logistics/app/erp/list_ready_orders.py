"""Read released orders and their outstanding lines (bc-api-playbook.md#ready-orders)."""

import re
from datetime import date
from decimal import Decimal, DecimalException, localcontext
from email.headerregistry import Address
from typing import Any

from app.bc_client import BusinessCentral

OrderPosition = tuple[date, str]
ORDER_NUMBER_PATTERN = r"^[A-Z0-9-]{1,20}$"
_DATE_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
_DNS_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"


class InvalidOrderData(ValueError):
    """A required upstream value cannot be represented in the contract."""


def _blank_to_none(value: Any) -> Any:
    return None if isinstance(value, str) and not value.strip() else value


def _date(value: Any) -> date:
    if not isinstance(value, str) or not re.fullmatch(_DATE_PATTERN, value):
        raise InvalidOrderData()
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise InvalidOrderData() from None
    if parsed == date.min:
        raise InvalidOrderData()
    return parsed


def _position(header: dict[str, Any]) -> OrderPosition:
    number = header.get("number")
    if not isinstance(number, str) or not re.fullmatch(ORDER_NUMBER_PATTERN, number):
        raise InvalidOrderData()
    return _date(header.get("orderDate")), number


def _decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise InvalidOrderData()
    result = Decimal(str(value))
    if not result.is_finite():
        raise InvalidOrderData()
    return result


def _outstanding_lines(rows: list[dict]) -> list[dict[str, Any]]:
    lines = []
    for row in rows:
        line_type = row.get("lineType")
        if not isinstance(line_type, str) or not line_type:
            raise InvalidOrderData()
        if line_type != "Item":
            continue
        try:
            with localcontext() as context:
                context.prec = 64
                outstanding = _decimal(row.get("quantity")) - _decimal(row.get("shippedQuantity"))
        except DecimalException:
            raise InvalidOrderData() from None
        if outstanding <= 0:
            continue
        lines.append({
            "line_number": row.get("sequence"),
            "sku": row.get("lineObjectNumber"),
            "description": _blank_to_none(row.get("description")),
            "quantity": outstanding,
            "unit_of_measure": row.get("unitOfMeasureCode"),
        })
    return lines


def _email_or_none(value: Any) -> str | None:
    if not isinstance(value, str) or not value or "\n" in value or "\r" in value:
        return None
    try:
        address = Address(addr_spec=value)
        domain = address.domain.encode("idna").decode("ascii")
    except (ValueError, IndexError):
        return None
    if (
        not address.username
        or address.addr_spec != value
        or len(value.encode("utf-8")) > 254
        or not all(re.fullmatch(_DNS_LABEL, label) for label in domain.split("."))
    ):
        return None
    return value


def _map_order(header: dict[str, Any], position: OrderPosition, lines: list[dict]) -> dict[str, Any]:
    requested_date = _blank_to_none(header.get("requestedDeliveryDate"))
    country = header.get("shipToCountry")
    if not isinstance(country, str):
        raise InvalidOrderData()
    result = {
        "order_number": position[1],
        "order_date": position[0],
        "requested_delivery_date": (
            None if requested_date in (None, "0001-01-01") else _date(requested_date)
        ),
        "service_level": "STANDARD",
        "allow_partial_shipment": header.get("partialShipping"),
        "customer": {"number": header.get("customerNumber"), "name": header.get("customerName")},
        "ship_to": {
            "name": header.get("shipToName"),
            "address_line_1": header.get("shipToAddressLine1"),
            "address_line_2": _blank_to_none(header.get("shipToAddressLine2")),
            "city": header.get("shipToCity"),
            "state": _blank_to_none(header.get("shipToState")),
            "postal_code": header.get("shipToPostCode"),
            "country": country.strip().upper(),
        },
        "lines": lines,
    }
    contact = {
        "name": _blank_to_none(header.get("shipToContact")),
        "phone": _blank_to_none(header.get("phoneNumber")),
        "email": _email_or_none(header.get("email")),
    }
    if any(value is not None for value in contact.values()):
        result["contact"] = contact
    return result


async def list_ready_orders(
    bc: BusinessCentral, *, limit: int, after: OrderPosition | None
) -> tuple[list[dict[str, Any]], OrderPosition | None]:
    """Read a live keyset page; look ahead by one eligible order, not one header."""
    headers = await bc.list(
        "salesOrders", where={"status": "Open", "externalDocumentNumber": ""}, orderby="orderDate asc"
    )
    # Use the same ordinal number ordering here and at the cursor boundary,
    # regardless of the upstream collation for equal dates.
    ordered = sorted(((_position(header), header) for header in headers), key=lambda entry: entry[0])
    orders: list[dict[str, Any]] = []
    last: OrderPosition | None = None
    for position, header in ordered:
        if after is not None and position <= after:
            continue
        order_id = header.get("id")
        if not isinstance(order_id, str) or not order_id:
            raise InvalidOrderData()
        rows = await bc.list("salesOrderLines", parent=("salesOrders", order_id))
        lines = _outstanding_lines(rows)
        if not lines:
            continue
        if len(orders) == limit:
            return orders, last
        orders.append(_map_order(header, position, lines))
        last = position
    return orders, None
