# Fabrikam Logistics adapter

CRONUS USA's integration for Fabrikam Logistics (3PL): The integration must let Fabrikam pull released sales orders, acknowledge them with its own order ID, and confirm shipments.

Built by the ERP Integrator on the CRONUS adapter template, from `Fabrikam Connect - Client Order API` v1.4.0
(`contract/fabrikam-logistics.openapi.yaml`). The review panel's verdict: **REJECTED** after 3
round(s), 11 blocking finding(s) raised and addressed in review. Mappings, gaps and decisions are in
[`integration.yaml`](integration.yaml).

## Endpoints

Fabrikam Logistics calls these; every request needs the `X-Fabrikam-Api-Key` header, and every `POST`
needs `Idempotency-Key`.

| Endpoint | Operation | Purpose |
|---|---|---|
| `GET /fabrikam/v1/orders` | `listReadyOrders` | List orders ready for Fabrikam to fulfil. |
| `POST /fabrikam/v1/orders/{orderNumber}/acknowledgement` | `acknowledgeOrder` | Record Fabrikam's order ID against the client's order after the WMS accepts it. |
| `POST /fabrikam/v1/orders/{orderNumber}/shipments` | `confirmShipment` | Confirm that some or all of an order has shipped from Fabrikam's warehouse. |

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

- Fabrikam requires carrier information and one tracking number per package to be recorded against each shipment. API v2.0 exposes neither Shipping Agent Code, Shipping Agent Service Code nor Package Tracking No. from Sales Header (36) or Sales Shipment Header (110), and the table's single tracking field cannot represent a package array. **Decision:** For v1, take option 1: accept and validate carrier, service and tracking numbers, don't persist them in Business Central, and document the limitation in integration.yaml and the README. The Business Central team builds the custom API for v2.

## Open questions

- Which error responses must be retained for exact replay, and may a retryable 5xx be reprocessed once reconciliation proves there was no side effect?
- Is an Idempotency-Key scoped across both POST operations and all orders, and what response should a reuse on a different operation or order with the same body receive?
- Which outcomes should apply to unknown line numbers, SKU mismatches and duplicate line numbers, and should duplicate quantities ever be summed (Needs Engineer under escalation rule 2 because this affects inventory)?
- May the ready list use orderNumber as the orderDate tie-breaker and continue from that position in the live ready set when acknowledgements or new releases change it between pages?
