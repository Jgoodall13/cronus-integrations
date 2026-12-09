# Fabrikam Logistics adapter

CRONUS USA's integration for Fabrikam Logistics (3PL): Enable Fabrikam Logistics to pull released sales orders, acknowledge them with its own order IDs, and confirm shipments.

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
| `POST /fabrikam/v1/orders/{orderNumber}/acknowledgement` | `acknowledgeOrder` | Record Fabrikam's order ID once Fabrikam accepts the client's order into its WMS. |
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

- The contract requires recording the carrier and one tracking number per package, but standard API v2.0 exposes neither the carrier/service fields nor Package Tracking No. on salesOrders or salesShipments. The underlying headers have only one Package Tracking No. field, so exposing it alone would not support multiple packages. **Decision:** Engineer accepted the recommendation: Choose the custom AL API so the shipment record meets the contract without losing tracking numbers; keep the partner card in Needs Engineer under escalation rule 1 until the engineer decides.

## Open questions

- What namespace should POST idempotency keys use across routes and orders, and which 5xx results should be replayed versus allowing a retry after reconciliation establishes that no write committed?
- Is fabrikamShipmentId unique per order or across all Fabrikam orders?
- What validation outcome should the shipment API use for an unknown lineNumber, a mismatched SKU or a repeated lineNumber within one request?
- What stable tie-breaker should follow orderDate, and what pagination consistency does Fabrikam expect when orders enter or leave the ready list between pages?
