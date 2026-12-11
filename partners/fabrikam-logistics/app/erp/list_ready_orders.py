"""Map released, unacknowledged Business Central orders (bc-api-playbook.md#ready-orders)."""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from uuid import UUID

from app.bc_client import BusinessCentral

# ISO 3166-1 alpha-2 assignments, plus explicit aliases below. Do not infer
# the destination from an address, a country name, or an arbitrary prefix.
_ISO_ALPHA2 = frozenset("""
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ
BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ
DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR
GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY
HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP
KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY
MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ
NA NC NE NF NG NI NL NO NP NR NU NZ OM
PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW
SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ
TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ
UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
""".split())
_COUNTRY_ALIASES = {
    "AUS": "AU", "CAN": "CA", "CHN": "CN", "DEU": "DE", "FRA": "FR",
    "GBR": "GB", "IRL": "IE", "JPN": "JP", "MEX": "MX", "NZL": "NZ",
    "UK": "GB", "USA": "US",
}
_EMAIL_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_DNS_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_EMAIL = re.compile(rf"{_EMAIL_ATOM}(?:\.{_EMAIL_ATOM})*@{_DNS_LABEL}(?:\.{_DNS_LABEL})+")

Position = tuple[date, str]


class SourceDataError(Exception):
    """Carry only a fixed diagnostic stage and a non-personal ERP record ID."""

    def __init__(self, record_id: object, stage: str) -> None:
        try:
            self.record_id = str(UUID(record_id)) if isinstance(record_id, str) else None
        except ValueError:
            self.record_id = None
        self.stage = stage
        super().__init__(stage)


@dataclass(frozen=True)
class ReadyOrder:
    position: Position
    record_id: str
    data: dict


def _required_date(value: object) -> date:
    if not isinstance(value, str):
        raise ValueError
    parsed = date.fromisoformat(value)
    if parsed == date.min or value != parsed.isoformat():
        raise ValueError
    return parsed


def _blank_to_none(value: object) -> object:
    return None if isinstance(value, str) and not value.strip() else value


def _country(value: object) -> str:
    if not isinstance(value, str) or not value.isascii():
        raise ValueError
    code = value.strip().upper()
    code = _COUNTRY_ALIASES.get(code, code)
    if code not in _ISO_ALPHA2:
        raise ValueError
    return code


def _usable_email(value: object) -> str | None:
    # Accept plain ASCII mailbox addresses, not display names or comments.
    if isinstance(value, str):
        address = value.strip()
        if len(address) <= 254 and _EMAIL.fullmatch(address) and address.index("@") <= 64:
            return address
    return None


def _map_line(line: dict) -> dict | None:
    if line["lineType"] != "Item":
        return None
    ordered = Decimal(str(line["quantity"]))
    shipped = Decimal(str(line["shippedQuantity"]))
    if not ordered.is_finite() or not shipped.is_finite():
        raise ValueError
    # Enough precision to subtract across the range and scale of BC decimals.
    with localcontext(prec=64):
        outstanding = ordered - shipped
    if outstanding <= 0:
        return None
    return {
        "line_number": line["sequence"],
        "sku": line["lineObjectNumber"],
        "description": _blank_to_none(line.get("description")),
        "quantity": outstanding,
        "unit_of_measure": line["unitOfMeasureCode"],
    }


def _map_order(header: dict, position: Position, lines: list[dict]) -> dict:
    delivery_date = header.get("requestedDeliveryDate")
    data = {
        "order_number": position[1],
        "order_date": position[0],
        "requested_delivery_date": (
            None if delivery_date in (None, "", "0001-01-01") else _required_date(delivery_date)
        ),
        "service_level": "STANDARD",  # bc-api-playbook.md#shipment-methods
        "allow_partial_shipment": header["partialShipping"],
        "customer": {"number": header["customerNumber"], "name": header["customerName"]},
        "ship_to": {
            "name": header["shipToName"],
            "address_line_1": header["shipToAddressLine1"],
            "address_line_2": _blank_to_none(header.get("shipToAddressLine2")),
            "city": header["shipToCity"],
            "state": _blank_to_none(header.get("shipToState")),
            "postal_code": header["shipToPostCode"],
            "country": _country(header["shipToCountry"]),
        },
        "lines": lines,
    }
    contact = {
        "name": _blank_to_none(header.get("shipToContact")),
        "phone": _blank_to_none(header.get("phoneNumber")),
        "email": _usable_email(header.get("email")),
    }
    if any(value is not None for value in contact.values()):
        data["contact"] = contact
    return data


async def read_ready_orders(
    bc: BusinessCentral, *, limit: int, after: Position | None
) -> list[ReadyOrder]:
    """Return up to limit + 1 candidates; the extra candidate is lookahead."""
    # The shared interface provides equality filters and follows ERP paging.
    # Scan matching headers locally rather than pushing a fabricated range
    # filter or storing a live offset in the partner cursor.
    headers = await bc.list(
        "salesOrders",
        where={"status": "Open", "externalDocumentNumber": ""},
        orderby="orderDate asc, number asc",
    )
    positioned = []
    for header in headers:
        record_id = header.get("id")
        try:
            number = header["number"]
            if not isinstance(number, str) or not isinstance(record_id, str) or not record_id:
                raise ValueError
            position = (_required_date(header["orderDate"]), number)
        except (KeyError, ValueError):
            raise SourceDataError(record_id, "header_position") from None
        if after is None or position > after:
            positioned.append((position, record_id, header))
    positioned.sort(key=lambda entry: entry[0])

    candidates = []
    for position, record_id, header in positioned:
        rows = await bc.list("salesOrderLines", parent=("salesOrders", record_id))
        try:
            lines = [mapped for row in rows if (mapped := _map_line(row)) is not None]
            if not lines:
                continue
            data = _map_order(header, position, lines)
        except (KeyError, ValueError, InvalidOperation, OverflowError):
            raise SourceDataError(record_id, "order_mapping") from None
        candidates.append(ReadyOrder(position, record_id, data))
        if len(candidates) > limit:
            break
    return candidates
