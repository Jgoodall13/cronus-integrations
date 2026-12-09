"""FakeBusinessCentral: an in-memory BusinessCentral for tests, local runs and contract tests.

It enforces what tests depend on (testing-standards.md#business-central-fake):
- FIELDS is the live API v2.0 field list per entity, captured by the ERP Integrator's
  erp_analyst from CRONUS USA's Business Central. Any other property in a filter, order-by
  or PATCH is a 400, exactly like the real API ("Could not find a property named ...").
- PATCH needs the record's current '@odata.etag' (If-Match); a stale one raises
  BusinessCentralPreconditionFailed (412).
- shipAndInvoice posts each line's shipQuantity (bc-api-playbook.md#shipping-an-order):
  shippedQuantity and invoicedQuantity go up, shipQuantity goes back to 0, and a
  salesShipments record is created with the next number in the series.
- Every call is recorded in `calls`, so tests can assert on writes.
- `fail_with(status)` makes every following call fail as the retrying client would after
  all attempts: 503/429/504 raise BusinessCentralUnavailable(attempts=4).

Seed data (fictional, CRONUS demo style), all orders for customer 10000:
- S-ORD101001: Open (released), no external document number, partialShipping true.
  Lines: 10000 Item 1896-S qty 4 (2 already shipped), 20000 Comment, 30000 Item 1900-S qty 6.
- S-ORD101005: Open, externalDocumentNumber 'Y-3' (a customer reference, so not ready).
- S-ORD101010: Open, no external document number, partialShipping false, requested delivery
  date blank ('0001-01-01'). Line 10000 Item 1906-S qty 2.
- S-ORD101013: Open, externalDocumentNumber 'FAB-2026-000001' (acknowledged by the partner).
  Line 10000 Item 1896-S qty 3.
- S-ORD101020: Draft (not released). Line 10000 Item 1896-S qty 1.
"""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from .bc_client import (
    BusinessCentralError,
    BusinessCentralNotFound,
    BusinessCentralPreconditionFailed,
    BusinessCentralUnavailable,
    Parent,
    Scalar,
)

# Live API v2.0 fields per entity (from the ERP Integrator's erp_analyst, via the Business Central MCP server).
FIELDS: dict[str, frozenset[str]] = {
    "salesOrderLines": frozenset({
        "accountId", "amountExcludingTax", "amountIncludingTax", "description", "description2",
        "discountAmount", "discountAppliedBeforeTax", "discountPercent", "documentId", "id",
        "invoiceDiscountAllocation", "invoiceQuantity", "invoicedQuantity", "itemId", "itemVariantId",
        "lineObjectNumber", "lineType", "locationId", "netAmount", "netAmountIncludingTax",
        "netTaxAmount", "quantity", "sequence", "shipQuantity", "shipmentDate", "shippedQuantity",
        "taxCode", "taxPercent", "totalTaxAmount", "unitOfMeasureCode", "unitOfMeasureId", "unitPrice"
    }),
    "salesOrders": frozenset({
        "billToAddressLine1", "billToAddressLine2", "billToCity", "billToCountry", "billToCustomerId",
        "billToCustomerNumber", "billToName", "billToPostCode", "billToState", "currencyCode",
        "currencyId", "customerId", "customerName", "customerNumber", "discountAmount",
        "discountAppliedBeforeTax", "email", "externalDocumentNumber", "fullyShipped", "id",
        "lastModifiedDateTime", "number", "orderDate", "partialShipping", "paymentTermsId",
        "phoneNumber", "postingDate", "pricesIncludeTax", "requestedDeliveryDate", "salesperson",
        "sellToAddressLine1", "sellToAddressLine2", "sellToCity", "sellToCountry", "sellToPostCode",
        "sellToState", "shipToAddressLine1", "shipToAddressLine2", "shipToCity", "shipToContact",
        "shipToCountry", "shipToName", "shipToPostCode", "shipToState", "shipmentMethodId",
        "shortcutDimension1Code", "shortcutDimension2Code", "status", "totalAmountExcludingTax",
        "totalAmountIncludingTax", "totalTaxAmount"
    }),
    "salesShipments": frozenset({
        "billToAddressLine1", "billToAddressLine2", "billToCity", "billToCountry", "billToCustomerId",
        "billToCustomerNumber", "billToName", "billToPostCode", "billToState", "currencyCode",
        "customerId", "customerName", "customerNumber", "customerPurchaseOrderReference", "dueDate",
        "email", "externalDocumentNumber", "id", "invoiceDate", "lastModifiedDateTime", "number",
        "orderNumber", "paymentTermsCode", "phoneNumber", "postingDate", "pricesIncludeTax",
        "salesperson", "sellToAddressLine1", "sellToAddressLine2", "sellToCity", "sellToCountry",
        "sellToPostCode", "sellToState", "shipToAddressLine1", "shipToAddressLine2", "shipToCity",
        "shipToContact", "shipToCountry", "shipToName", "shipToPostCode", "shipToState",
        "shipmentMethodCode"
    }),
}

ENTITY_TYPE = {"salesOrders": "salesOrder", "salesOrderLines": "salesOrderLine", "salesShipments": "salesShipment"}
BLANK_DATE = "0001-01-01"


@dataclass
class Call:
    method: str  # list | get | patch | action
    entity: str
    id: str | None = None
    args: dict[str, Any] = field(default_factory=dict)


class FakeBusinessCentral:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {entity: [] for entity in FIELDS}
        self.calls: list[Call] = []
        self.attempts = 0  # attempts the retrying client would have made on the last failure
        self._failure: int | None = None
        self._next_shipment = 102001

    # ------------------------------------------------------------------ test helpers

    @classmethod
    def seeded(cls) -> "FakeBusinessCentral":
        fake = cls()
        fake.add_order("S-ORD101001", order_date="2026-12-01", partial_shipping=True, lines=[
            {"sequence": 10000, "lineType": "Item", "lineObjectNumber": "1896-S", "description": "ATHENS Desk", "quantity": 4, "shippedQuantity": 2},
            {"sequence": 20000, "lineType": "Comment", "lineObjectNumber": "", "description": "Deliver to loading dock B", "quantity": 0},
            {"sequence": 30000, "lineType": "Item", "lineObjectNumber": "1900-S", "description": "PARIS Guest Chair, black", "quantity": 6},
        ])
        fake.add_order("S-ORD101005", order_date="2026-12-02", external_document_number="Y-3", lines=[
            {"sequence": 10000, "lineType": "Item", "lineObjectNumber": "1896-S", "description": "ATHENS Desk", "quantity": 1},
        ])
        fake.add_order("S-ORD101010", order_date="2026-12-03", partial_shipping=False, requested_delivery_date=BLANK_DATE, lines=[
            {"sequence": 10000, "lineType": "Item", "lineObjectNumber": "1906-S", "description": "ATHENS Mobile Pedestal", "quantity": 2},
        ])
        fake.add_order("S-ORD101013", order_date="2026-12-04", external_document_number="FAB-2026-000001", lines=[
            {"sequence": 10000, "lineType": "Item", "lineObjectNumber": "1896-S", "description": "ATHENS Desk", "quantity": 3},
        ])
        fake.add_order("S-ORD101020", order_date="2026-12-05", status="Draft", lines=[
            {"sequence": 10000, "lineType": "Item", "lineObjectNumber": "1896-S", "description": "ATHENS Desk", "quantity": 1},
        ])
        return fake

    def add_order(
        self,
        number: str,
        *,
        lines: list[dict[str, Any]],
        status: str = "Open",
        external_document_number: str = "",
        order_date: str = "2026-12-01",
        requested_delivery_date: str = "2026-12-15",
        partial_shipping: bool = True,
        **fields: Any,
    ) -> dict[str, Any]:
        """Add a sales order with its lines. Extra keyword arguments are salesOrders fields."""
        order = self._record("salesOrders", {
            "number": number,
            "status": status,
            "externalDocumentNumber": external_document_number,
            "orderDate": order_date,
            "postingDate": order_date,
            "requestedDeliveryDate": requested_delivery_date,
            "partialShipping": partial_shipping,
            "fullyShipped": False,
            "customerId": "c0000000-0000-0000-0000-000000010000",
            "customerNumber": "10000",
            "customerName": "Adatum Corporation",
            "shipToName": "Adatum Corporation",
            "shipToContact": "Robert Townes",
            "shipToAddressLine1": "192 Market Square",
            "shipToAddressLine2": "",
            "shipToCity": "Atlanta",
            "shipToState": "GA",
            "shipToPostCode": "31772",
            "shipToCountry": "US",
            "phoneNumber": "",
            "email": "robert.townes@contoso.example",
            **fields,
        })
        for line in lines:
            self._record("salesOrderLines", {
                "documentId": order["id"],
                "itemId": str(uuid.uuid4()) if line.get("lineType", "Item") == "Item" else "",
                "lineType": "Item",
                "unitOfMeasureCode": "PCS",
                "shippedQuantity": 0,
                "shipQuantity": 0,
                "invoicedQuantity": 0,
                "invoiceQuantity": 0,
                "shipmentDate": order_date,
                **line,
            })
        return order

    def order(self, number: str) -> dict[str, Any]:
        """The stored sales order with this number (not a copy)."""
        return next(o for o in self.tables["salesOrders"] if o["number"] == number)

    def lines(self, number: str) -> list[dict[str, Any]]:
        """The stored lines of the sales order with this number (not copies), by sequence."""
        order_id = self.order(number)["id"]
        return sorted((l for l in self.tables["salesOrderLines"] if l["documentId"] == order_id), key=lambda l: l["sequence"])

    def writes(self) -> list[Call]:
        return [c for c in self.calls if c.method in ("patch", "action")]

    def fail_with(self, status: int | None) -> None:
        """Make every following call fail with this status (None to recover)."""
        self._failure = status

    # ------------------------------------------------------------------ BusinessCentral

    async def list(self, entity: str, *, where: dict[str, Scalar] | None = None, orderby: str | None = None,
                   top: int | None = None, parent: Parent | None = None) -> list[dict[str, Any]]:
        self._call(Call("list", entity, None, {"where": dict(where or {}), "orderby": orderby, "top": top, "parent": parent}))
        self._check_fields(entity, list(where or {}) + [part.split()[0] for part in (orderby or "").split(",") if part.strip()])
        rows = self._rows(entity, parent)
        for name, value in (where or {}).items():
            wanted = value.isoformat() if isinstance(value, date) else value
            rows = [r for r in rows if r.get(name) == wanted]
        for part in reversed([p.strip() for p in (orderby or "").split(",") if p.strip()]):
            name, *direction = part.split()
            rows.sort(key=lambda r: (r.get(name) is None, r.get(name)), reverse=bool(direction) and direction[0].lower() == "desc")
        return copy.deepcopy(rows[:top] if top else rows)

    async def get(self, entity: str, id: str, *, parent: Parent | None = None) -> dict[str, Any]:
        self._call(Call("get", entity, id, {"parent": parent}))
        return copy.deepcopy(self._find(entity, id, parent))

    async def patch(self, entity: str, id: str, changes: dict[str, Scalar], *, etag: str,
                    parent: Parent | None = None) -> dict[str, Any]:
        self._call(Call("patch", entity, id, {"changes": dict(changes), "etag": etag, "parent": parent}))
        self._check_fields(entity, list(changes))
        record = self._find(entity, id, parent)
        if etag != record["@odata.etag"]:
            raise BusinessCentralPreconditionFailed("The record was changed by another user.", status=412)
        for name, value in changes.items():
            record[name] = value.isoformat() if isinstance(value, date) else value
        self._touch(record)
        return copy.deepcopy(record)

    async def action(self, entity: str, id: str, name: str) -> None:
        self._call(Call("action", entity, id, {"name": name}))
        if entity != "salesOrders" or name.removeprefix("Microsoft.NAV.") != "shipAndInvoice":
            raise BusinessCentralError(f"The fake doesn't support {entity}/{name}.", status=400)
        order = self._find("salesOrders", id, None)
        lines = [l for l in self.tables["salesOrderLines"] if l["documentId"] == id]
        to_ship = [l for l in lines if l.get("shipQuantity")]
        if order["status"] != "Open" or not to_ship:
            raise BusinessCentralError("There is nothing to post.", status=400)
        for line in to_ship:
            if line["shipQuantity"] > line["quantity"] - line["shippedQuantity"]:
                raise BusinessCentralError("You cannot ship more than the outstanding quantity.", status=400)
        for line in to_ship:
            line["shippedQuantity"] += line["shipQuantity"]
            line["invoicedQuantity"] += line["shipQuantity"]
            line["shipQuantity"] = 0
            self._touch(line)
        order["fullyShipped"] = all(l["shippedQuantity"] >= l["quantity"] for l in lines if l["lineType"] == "Item")
        self._touch(order)
        self._record("salesShipments", {
            "number": f"S-SHP{self._next_shipment}",
            "orderNumber": order["number"],
            "externalDocumentNumber": order["externalDocumentNumber"],
            "customerNumber": order["customerNumber"],
            "customerName": order["customerName"],
            "postingDate": date.today().isoformat(),
        })
        self._next_shipment += 1

    # ------------------------------------------------------------------ internals

    def _call(self, call: Call) -> None:
        self.calls.append(call)
        if self._failure in (429, 503, 504):
            self.attempts = 4
            raise BusinessCentralUnavailable(f"Business Central returned {self._failure}.", attempts=4, status=self._failure)
        if self._failure:
            raise BusinessCentralError(f"Business Central returned {self._failure}.", status=self._failure)

    def _check_fields(self, entity: str, names: list[str]) -> None:
        if entity not in FIELDS:
            raise BusinessCentralNotFound(f"No entity set named '{entity}'.", status=404)
        for name in names:
            if name not in FIELDS[entity]:
                raise BusinessCentralError(
                    f"Could not find a property named '{name}' on type 'Microsoft.NAV.{ENTITY_TYPE.get(entity, entity)}'.",
                    status=400,
                )

    def _rows(self, entity: str, parent: Parent | None) -> list[dict[str, Any]]:
        self._check_fields(entity, [])
        rows = self.tables[entity]
        if parent:
            rows = [r for r in rows if r.get("documentId") == parent[1]]
        return rows

    def _find(self, entity: str, id: str, parent: Parent | None) -> dict[str, Any]:
        for row in self._rows(entity, parent):
            if row["id"] == id:
                return row
        raise BusinessCentralNotFound(f"{entity}({id}) does not exist.", status=404)

    def _record(self, entity: str, values: dict[str, Any]) -> dict[str, Any]:
        known = FIELDS.get(entity, frozenset())
        record = {name: value for name, value in values.items() if name in known}  # never store an invented field
        record["id"] = str(uuid.uuid4())
        record["@odata.etag"] = 'W/"1"'
        if "lastModifiedDateTime" in known:
            record["lastModifiedDateTime"] = datetime.now(timezone.utc).isoformat()
        self.tables.setdefault(entity, []).append(record)
        return record

    @staticmethod
    def _touch(record: dict[str, Any]) -> None:
        version = int(record["@odata.etag"].split('"')[1]) + 1
        record["@odata.etag"] = f'W/"{version}"'
        if "lastModifiedDateTime" in record:
            record["lastModifiedDateTime"] = datetime.now(timezone.utc).isoformat()
