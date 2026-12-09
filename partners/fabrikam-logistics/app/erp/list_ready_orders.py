"""Read and map released, unacknowledged orders (bc-api-playbook.md#ready-orders)."""

import base64
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext

from app.bc_client import BusinessCentral, BusinessCentralNotFound

ORDER_NUMBER_PATTERN = r"^[A-Z0-9-]{1,20}$"


class InvalidReadyOrder(ValueError):
    """A Business Central record cannot be represented by this operation."""


def _date(value: object) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise InvalidReadyOrder()
    try:
        result = date.fromisoformat(value)
    except ValueError:
        raise InvalidReadyOrder() from None
    if result == date.min:
        raise InvalidReadyOrder()
    return result


@dataclass(frozen=True, order=True)
class ReadyPosition:
    order_date: date
    order_number: str

    def encode(self) -> str:
        payload = f"1:{self.order_date.isoformat()}:{self.order_number}".encode("ascii")
        return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")

    @classmethod
    def decode(cls, token: str) -> "ReadyPosition":
        """Decode a scan position only; it is never a Business Central URL or filter."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", token):
            raise ValueError()
        payload = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("ascii")
        version, day, number = payload.split(":")
        if version != "1" or not re.fullmatch(ORDER_NUMBER_PATTERN, number):
            raise ValueError()
        position = cls(_date(day), number)
        if position.encode() != token:
            raise ValueError()
        return position


def _position(header: dict) -> ReadyPosition:
    number = header.get("number")
    if not isinstance(number, str):
        raise InvalidReadyOrder()
    return ReadyPosition(_date(header.get("orderDate")), number)


def _number(value: object) -> Decimal:
    if type(value) not in (int, float, Decimal):
        raise InvalidReadyOrder()
    result = Decimal(str(value))
    if not result.is_finite():
        raise InvalidReadyOrder()
    return result


def _outstanding(rows: list[dict]) -> list[tuple[dict, Decimal]]:
    """Check item balances rather than relying on a header flag."""
    lines = []
    with localcontext() as context:
        # Allow subtraction at Business Central decimal precision, even across signs.
        context.prec = 64
        for row in rows:
            if row.get("lineType") != "Item":
                continue
            remaining = _number(row.get("quantity")) - _number(row.get("shippedQuantity"))
            if remaining > 0:
                lines.append((row, remaining))
    return lines


def _blank_to_none(value: object) -> object:
    return None if isinstance(value, str) and not value.strip() else value


def _order(header: dict, position: ReadyPosition, lines: list[tuple[dict, Decimal]]) -> dict:
    """Map only contract data; use the speed fallback (bc-api-playbook.md#shipment-methods)."""
    delivery = header.get("requestedDeliveryDate")
    country = header.get("shipToCountry")
    if not isinstance(country, str) or not re.fullmatch(r"[A-Za-z]{2}", country.strip()):
        raise InvalidReadyOrder()
    contact = {
        "name": _blank_to_none(header.get("shipToContact")),
        "phone": _blank_to_none(header.get("phoneNumber")),
        "email": _blank_to_none(header.get("email")),
    }
    order = {
        "order_number": position.order_number,
        "order_date": position.order_date,
        "requested_delivery_date": None if delivery in (None, "0001-01-01") else _date(delivery),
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
        "lines": [
            {
                "line_number": row.get("sequence"),
                "sku": row.get("lineObjectNumber"),
                "description": _blank_to_none(row.get("description")),
                "quantity": remaining,
                "unit_of_measure": row.get("unitOfMeasureCode"),
            }
            for row, remaining in lines
        ],
    }
    if any(value is not None for value in contact.values()):
        order["contact"] = contact
    return order


async def list_ready_orders(
    bc: BusinessCentral, limit: int, after: ReadyPosition | None
) -> tuple[list[dict], ReadyPosition | None]:
    """Rescan the live ready set and resume strictly after (date, number)."""
    headers = await bc.list(
        "salesOrders",
        where={"status": "Open", "externalDocumentNumber": ""},
        orderby="orderDate asc, number asc",
    )
    # Use the same lexicographic ordering for both sorting and cursor comparisons,
    # independent of the server's collation for equal dates.
    positioned = [(_position(header), header) for header in headers]
    positioned.sort(key=lambda entry: entry[0])
    orders: list[dict] = []
    last: ReadyPosition | None = None
    for position, header in positioned:
        if after is not None and position <= after:
            continue
        order_id = header.get("id")
        if not isinstance(order_id, str) or not order_id:
            raise InvalidReadyOrder()
        try:
            rows = await bc.list("salesOrderLines", parent=("salesOrders", order_id))
        except BusinessCentralNotFound:
            # The order may have disappeared since the header read; this is not a snapshot.
            continue
        lines = _outstanding(rows)
        if not lines:
            continue
        if len(orders) == limit:
            return orders, last
        orders.append(_order(header, position, lines))
        last = position
    return orders, None
