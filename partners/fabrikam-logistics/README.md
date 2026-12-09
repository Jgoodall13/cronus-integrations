# Fabrikam Logistics adapter

CRONUS USA's integration for Fabrikam Logistics (3PL): The integration must let Fabrikam Logistics pull released sales orders, acknowledge them with its own order ID, and confirm shipments.

Built by the ERP Integrator on the CRONUS adapter template, from `Fabrikam Connect - Client Order API` v1.4.0
(`contract/fabrikam-logistics.openapi.yaml`). The review panel's verdict: **APPROVED** after 3
round(s), 12 blocking finding(s) raised and addressed in review. Mappings, gaps and decisions are in
[`integration.yaml`](integration.yaml).

## Endpoints

Fabrikam Logistics calls these; every request needs the `X-Fabrikam-Api-Key` header, and every `POST`
needs `Idempotency-Key`.

| Endpoint | Operation | Purpose |
|---|---|---|
| `GET /fabrikam/v1/orders` | `listReadyOrders` | Let Fabrikam pull orders that are released for shipping and not yet acknowledged. |
| `POST /fabrikam/v1/orders/{orderNumber}/acknowledgement` | `acknowledgeOrder` | Let Fabrikam record its WMS order ID against an accepted order so the order stops appearing in the ready list. |
| `POST /fabrikam/v1/orders/{orderNumber}/shipments` | `confirmShipment` | Let Fabrikam report what shipped, with quantities per order line, the carrier, and one tracking number per package. |

Errors are RFC 9457 problem details (`application/problem+json`).

## Configuration

Environment variables only (`app/settings.py`); secrets come from Key Vault through the managed identity.

| Variable | What |
|---|---|
| `PARTNER_API_KEYS` | The partner's active API keys, comma-separated (two during a rotation) |
| `BC_TENANT_ID`, `BC_ENVIRONMENT`, `BC_COMPANY_ID` | The Business Central environment |
| `IDEMPOTENCY_TABLE_URL` | Azure Table for idempotency records (in-memory if unset: local runs only) |
| `BC_MODE` | `http` (default) or `fake` for local runs against the in-memory Business Central |

## Run and test locally

```
pip install -r requirements.txt
pytest                       # uses the fake Business Central; coverage must stay >= 85%
BC_MODE=fake PARTNER_API_KEYS=test-key-not-secret uvicorn app.main:app
```

## Partner certification

Fabrikam Logistics runs these against the test endpoint, with separately issued test keys:

- CERT-01: Pull ready orders - 200 with at least one order; every line has a sku and a quantity above 0.
- CERT-02: Acknowledge an order - 200; the order no longer appears in GET /orders?status=ready.
- CERT-03: Replay an acknowledgement with the same Idempotency-Key - The identical response; the order is acknowledged once.
- CERT-04: Acknowledge an order with a different fabrikamOrderId - 409 problem+json; the stored ID is unchanged.
- CERT-05: Partial shipment, then the rest - 201 twice; the second response has fullyShipped true.
- CERT-06: Wrong API key - 401 problem+json on every operation.

## Known limitations and decisions

- The contract requires recording carrier, optional carrier service and one tracking number per package, but API v2.0 exposes none of the corresponding fields on salesOrders or salesShipments. The underlying Sales Header and Sales Shipment Header have only one header tracking field each, which cannot represent multiple packages. **Not yet decided.** Recommendation: Choose the custom API with one record per package and a durable link to the posted shipment; exposing the single header tracking field alone does not satisfy the contract.

## Open questions

- Which 5xx responses must be retained and replayed, and may a same-key retry proceed when reconciliation proves the original attempt did not commit?
- Across which orders and operations is an Idempotency-Key scoped, and is fabrikamShipmentId unique per order or globally, with what response for conflicting payloads under a previously used shipment ID?
- For shipment lines with an unknown lineNumber, a mismatched SKU or a duplicate lineNumber, can Fabrikam confirm that each should reject the entire request with 422 and no writes?
- Can Fabrikam confirm orderNumber ascending as the orderDate tie-breaker and live keyset pagination, where removals are skipped and newly eligible rows before the cursor appear on a fresh poll?
