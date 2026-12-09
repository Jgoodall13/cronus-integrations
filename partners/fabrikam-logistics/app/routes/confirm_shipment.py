"""Fabrikam shipment wire contract (integration-standards.md#idempotency)."""

import asyncio
import json
import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, field_validator

from app.bc_client import BusinessCentral, get_bc
from app.erp.confirm_shipment import ShipmentLine, ShipmentServices, Tracking
from app.erp.confirm_shipment import confirm_shipment as confirm_in_erp
from app.errors import ProblemError
from app.idempotency import IdempotencyStore, get_idempotency_store, run_idempotent
from app.routes.acknowledge_order import require_post_idempotency_key

router = APIRouter()


def _json_number(value: object) -> object:
    if type(value) not in (int, float, Decimal):
        raise ValueError('A JSON number is required.')
    return value


PositiveNumber = Annotated[Decimal, BeforeValidator(_json_number), Field(gt=0, allow_inf_nan=False)]


class WireModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra='ignore')


class Carrier(WireModel):
    code: Literal['UPS', 'FEDEX', 'USPS', 'DHL', 'LTL']
    service: str | None = None


class Package(WireModel):
    tracking_number: str = Field(alias='trackingNumber', min_length=1, max_length=50)
    weight_lb: PositiveNumber | None = Field(None, alias='weightLb')


class Line(WireModel):
    line_number: int = Field(alias='lineNumber', strict=True)
    sku: str
    quantity_shipped: PositiveNumber = Field(alias='quantityShipped')


class ShipmentConfirmation(WireModel):
    fabrikam_shipment_id: str = Field(alias='fabrikamShipmentId', pattern=r'^FSH-[0-9]{4}-[0-9]{6}$')
    shipped_at: str = Field(alias='shippedAt', json_schema_extra={'format': 'date-time'})
    carrier: Carrier
    packages: list[Package] = Field(min_length=1)
    lines: list[Line] = Field(min_length=1)

    @field_validator('shipped_at')
    @classmethod
    def _utc_timestamp(cls, value: str) -> str:
        if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}'
                            r'(?:\.[0-9]+)?(?:[Zz]|\+00:00)', value):
            raise ValueError('shippedAt must be an RFC 3339 UTC timestamp.')
        datetime.fromisoformat(value.upper())
        return value


class ShipmentResult(WireModel):
    order_number: str = Field(alias='orderNumber')
    shipment_number: str = Field(alias='shipmentNumber')
    fully_shipped: bool = Field(alias='fullyShipped')


def get_shipment_services(request: Request) -> ShipmentServices | None:
    """Only deployment composition can enable posting (partner-onboarding-runbook.md#escalation-rules)."""
    return getattr(request.app.state, 'confirm_shipment_services', None)


@router.post('/orders/{orderNumber}/shipments', operation_id='confirmShipment',
             status_code=201, response_model=ShipmentResult,
             dependencies=[Depends(require_post_idempotency_key)])
async def confirm_shipment(
    request: Request,
    body: ShipmentConfirmation,
    order_number: Annotated[str, Path(alias='orderNumber', pattern=r'^[A-Z0-9-]{1,20}$')],
    bc: BusinessCentral = Depends(get_bc),
    store: IdempotencyStore = Depends(get_idempotency_store),
    services: ShipmentServices | None = Depends(get_shipment_services),
) -> JSONResponse:
    if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
        raise ProblemError(422, 'An application/json body is required.')

    # Read original numeric lexemes instead of staging rounded binary floats.
    try:
        shipment = ShipmentConfirmation.model_validate(json.loads(await request.body(), parse_float=Decimal))
    except ValidationError:
        raise ProblemError(422, 'The shipment body failed validation.') from None
    # The template logger gets only informational fields, including on replay.
    request.state.informational = {
        'fabrikamShipmentId': shipment.fabrikam_shipment_id,
        'shippedAt': shipment.shipped_at,
        'packages': [package.model_dump(mode='json', by_alias=True, include={'weight_lb'}, exclude_unset=True)
                     for package in shipment.packages],
    }

    async def run() -> JSONResponse:
        if services is None:
            raise ProblemError(503, 'Shipment confirmation is not available.')
        try:
            async with asyncio.timeout(9):
                result = await confirm_in_erp(
                    bc, services, order_number, shipment.fabrikam_shipment_id,
                    tuple(ShipmentLine(line.line_number, line.sku, line.quantity_shipped) for line in shipment.lines),
                    Tracking(shipment.carrier.code, shipment.carrier.service,
                             tuple(package.tracking_number for package in shipment.packages)),
                )
        except TimeoutError:
            raise ProblemError(503, 'Shipment processing timed out; retry with the same key.') from None
        response = ShipmentResult(order_number=result.order_number, shipment_number=result.shipment_number,
                                  fully_shipped=result.fully_shipped)
        return JSONResponse(status_code=201, content=response.model_dump(by_alias=True))

    return await run_idempotent(request, store, 'confirmShipment', run)
