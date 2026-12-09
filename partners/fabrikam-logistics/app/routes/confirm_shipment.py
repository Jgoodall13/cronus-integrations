"""Fabrikam shipment callback (integration-standards.md#idempotency)."""

import asyncio
import json
import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, NoReturn
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Depends, Header, Path, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictInt, StrictStr, ValidationError, field_validator

from app.bc_client import BusinessCentral, get_bc
from app.erp.confirm_shipment import ShipmentAttempts, ShipmentLine, confirm_shipment
from app.errors import ProblemError
from app.idempotency import IdempotencyStore, get_idempotency_store, run_idempotent
from app.locks import order_lock
from app.settings import IDEMPOTENCY_HEADER

router = APIRouter()
_WORK_BUDGET_SECONDS = 9.8
_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:[Zz]|\+00:00)")
_BUSINESS_SCOPE = "fabrikam-logistics:confirm-shipment:business"


def _json_numeric(value: object) -> object:
    if type(value) not in (int, float, Decimal):
        raise ValueError("Expected a JSON number.")
    return value


PositiveNumber = Annotated[Decimal, Field(gt=0, allow_inf_nan=False), BeforeValidator(_json_numeric)]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Carrier(ContractModel):
    code: Literal["UPS", "FEDEX", "USPS", "DHL", "LTL"]
    service: StrictStr | None = None


class Package(ContractModel):
    tracking_number: StrictStr = Field(alias="trackingNumber", min_length=1, max_length=50)
    weight_lb: PositiveNumber | None = Field(default=None, alias="weightLb")


class Line(ContractModel):
    line_number: StrictInt = Field(alias="lineNumber")
    sku: StrictStr
    quantity_shipped: PositiveNumber = Field(alias="quantityShipped")


class ShipmentConfirmation(ContractModel):
    fabrikam_shipment_id: StrictStr = Field(alias="fabrikamShipmentId", pattern=r"^FSH-[0-9]{4}-[0-9]{6}$")
    shipped_at: StrictStr = Field(alias="shippedAt", json_schema_extra={"format": "date-time"})
    carrier: Carrier
    packages: list[Package] = Field(min_length=1)
    lines: list[Line] = Field(min_length=1)

    @field_validator("shipped_at")
    @classmethod
    def validate_utc(cls, value: str) -> str:
        if not _UTC.fullmatch(value):
            raise ValueError("Expected an RFC 3339 UTC timestamp.")
        datetime.fromisoformat(value.upper())
        return value

    @field_validator("lines")
    @classmethod
    def validate_distinct_lines(cls, lines: list[Line]) -> list[Line]:
        if len({line.line_number for line in lines}) != len(lines):
            raise ValueError("Shipment line numbers must be distinct.")
        return lines


class ShipmentResponse(ContractModel):
    model_config = ConfigDict(populate_by_name=True)

    order_number: str = Field(alias="orderNumber")
    shipment_number: str = Field(alias="shipmentNumber")
    fully_shipped: bool = Field(alias="fullyShipped")


def _request_schema() -> dict:
    # Inline nested models so references resolve when embedded in the OpenAPI document.
    schema = ShipmentConfirmation.model_json_schema()
    definitions = schema.pop("$defs")

    def inline(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return inline(definitions[node["$ref"].rsplit("/", 1)[1]])
            return {key: inline(value) for key, value in node.items()}
        if isinstance(node, list):
            return [inline(value) for value in node]
        return node

    return inline(schema)


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError("Not a JSON constant")


async def _read_shipment(request: Request) -> ShipmentConfirmation:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise ProblemError(422, detail="The shipment body must use application/json.")
    try:
        payload = json.loads(
            (await request.body()).decode("utf-8"),
            parse_float=Decimal,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, ArithmeticError, RecursionError):
        raise ProblemError(400, detail="The request body is not valid JSON.") from None
    try:
        return ShipmentConfirmation.model_validate(payload)
    except ValidationError:
        raise ProblemError(422, detail="The shipment body is invalid.") from None


def _business_request(request: Request, shipment_id: str) -> Request:
    """Claim the shipment ID globally; the stored result names its owning order."""
    key = str(uuid5(NAMESPACE_URL, f"{_BUSINESS_SCOPE}:{shipment_id}"))
    path = "/_internal/fabrikam/shipment-result"
    scope = dict(request.scope, path=path, raw_path=path.encode(), query_string=b"", path_params={},
                 headers=[(IDEMPOTENCY_HEADER.lower().encode(), key.encode()),
                          (b"content-type", b"application/json")])

    async def receive() -> dict:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    return Request(scope, receive)


@router.post(
    "/orders/{orderNumber}/shipments",
    status_code=201,
    operation_id="confirmShipment",
    response_model=ShipmentResponse,
    openapi_extra={"requestBody": {
        "required": True, "content": {"application/json": {"schema": _request_schema()}},
    }},
)
async def post_confirm_shipment(
    order_number: Annotated[str, Path(alias="orderNumber", pattern=r"^[A-Z0-9-]{1,20}$")],
    request: Request,
    idempotency_key: Annotated[UUID, Header(alias=IDEMPOTENCY_HEADER)],
    bc: BusinessCentral = Depends(get_bc),
    store: IdempotencyStore = Depends(get_idempotency_store),
) -> Response:
    async def run() -> Response:
        body = await _read_shipment(request)
        shipment_id = body.fabrikam_shipment_id
        request.state.informational = {
            "fabrikamShipmentId": shipment_id,
            "shippedAt": body.shipped_at,
            "packageWeightsLb": [str(p.weight_lb) if p.weight_lb is not None else None for p in body.packages],
        }

        async with order_lock(order_number):
            if not hasattr(request.app.state, "shipment_attempts"):
                request.app.state.shipment_attempts = ShipmentAttempts()
            attempts = request.app.state.shipment_attempts
            rejected: ProblemError | None = None

            async def post_or_reconcile() -> Response:
                nonlocal rejected
                try:
                    result = await confirm_shipment(
                        bc, attempts, order_number, shipment_id,
                        [ShipmentLine(line.line_number, line.sku, line.quantity_shipped) for line in body.lines],
                    )
                except ProblemError as exc:
                    # Don't bind a shipment ID to a failed preflight. Only the outer
                    # UUID replay should see/cache the actual partner problem.
                    rejected = exc
                    return Response(status_code=503)
                response = ShipmentResponse(order_number=result.order_number, shipment_number=result.shipment_number,
                                            fully_shipped=result.fully_shipped)
                return JSONResponse(response.model_dump(by_alias=True), status_code=201)

            response = await run_idempotent(_business_request(request, shipment_id), store,
                                            _BUSINESS_SCOPE, post_or_reconcile)
            if rejected is not None:
                raise rejected
            if response.status_code == 201:
                if json.loads(response.body)["orderNumber"] != order_number:
                    raise ProblemError(409, detail="This shipment ID is already in use on another order.")
                attempts.release_completed(order_number, shipment_id)
            return response

    try:
        async with asyncio.timeout(_WORK_BUDGET_SECONDS):
            return await run_idempotent(request, store, "confirmShipment", run)
    except TimeoutError:
        raise ProblemError(503) from None
