"""Fabrikam shipment contract (integration-standards.md#naming)."""

import asyncio
import json
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal, Never
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Request, Response
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    WithJsonSchema,
    field_validator,
)

from app.bc_client import BusinessCentral, get_bc
from app.erp.confirm_shipment import ShipmentLine, ShipmentServices, Tracking, confirm_shipment
from app.errors import ProblemError
from app.idempotency import IdempotencyStore, get_idempotency_store, run_idempotent
from app.settings import IDEMPOTENCY_HEADER

router = APIRouter()
_WORK_BUDGET_SECONDS = 9.5


def _number(value: object) -> Decimal:
    if type(value) is int:
        return Decimal(value)
    if isinstance(value, Decimal):
        return value
    raise ValueError('Expected a JSON number.')


PositiveDecimal = Annotated[
    Decimal,
    BeforeValidator(_number),
    Field(gt=0, allow_inf_nan=False),
    WithJsonSchema({'type': 'number', 'exclusiveMinimum': 0}, mode='validation'),
]
_UTC_TIMESTAMP = re.compile(
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}'
    r'(?:\.[0-9]+)?(?:[Zz]|\+00:00)'
)


class WireModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra='ignore', strict=True)


class Carrier(WireModel):
    code: Literal['UPS', 'FEDEX', 'USPS', 'DHL', 'LTL']
    service: str | None = None


class Package(WireModel):
    tracking_number: str = Field(alias='trackingNumber', min_length=1, max_length=50)
    weight_lb: PositiveDecimal | None = Field(None, alias='weightLb')


class Line(WireModel):
    line_number: StrictInt = Field(alias='lineNumber')
    sku: str
    quantity_shipped: PositiveDecimal = Field(alias='quantityShipped')


class ShipmentConfirmation(WireModel):
    fabrikam_shipment_id: str = Field(alias='fabrikamShipmentId', pattern=r'^FSH-[0-9]{4}-[0-9]{6}$')
    shipped_at: str = Field(alias='shippedAt', json_schema_extra={'format': 'date-time'})
    carrier: Carrier
    packages: list[Package] = Field(min_length=1)
    lines: list[Line] = Field(min_length=1)

    @field_validator('shipped_at')
    @classmethod
    def check_utc(cls, value: str) -> str:
        if not _UTC_TIMESTAMP.fullmatch(value):
            raise ValueError('Expected an RFC 3339 timestamp in UTC.')
        parsed = datetime.fromisoformat(value.upper())
        if parsed.utcoffset() != timedelta(0):
            raise ValueError('Expected an RFC 3339 timestamp in UTC.')
        return value


class ShipmentResult(WireModel):
    order_number: str = Field(alias='orderNumber')
    shipment_number: str = Field(alias='shipmentNumber')
    fully_shipped: bool = Field(alias='fullyShipped')


def get_shipment_services() -> ShipmentServices | None:
    """Unwired deployments fail closed; no package data is dropped."""
    return None


def _request_schema() -> dict:
    # This schema is embedded in the OpenAPI document, so inline Pydantic's
    # local definitions rather than emitting references to the document root.
    schema = ShipmentConfirmation.model_json_schema()
    definitions = schema.pop('$defs', {})

    def inline(value):
        if isinstance(value, dict):
            if '$ref' in value:
                definition = definitions[value['$ref'].rsplit('/', 1)[-1]]
                value = {**definition, **{key: item for key, item in value.items() if key != '$ref'}}
            return {key: inline(item) for key, item in value.items()}
        if isinstance(value, list):
            return [inline(item) for item in value]
        return value

    return inline(schema)


def _reject_non_json_constant(value: str) -> Never:
    raise ValueError('A non-JSON numeric constant was supplied.')


async def _read_body(request: Request) -> ShipmentConfirmation | None:
    media_type = request.headers.get('content-type', '').partition(';')[0].strip().lower()
    if media_type != 'application/json':
        raise ProblemError(400, detail='Content-Type must be application/json.')
    try:
        payload = json.loads(
            (await request.body()).decode('utf-8'),
            parse_float=Decimal,
            parse_constant=_reject_non_json_constant,
        )
    except (ValueError, InvalidOperation, RecursionError):
        raise ProblemError(400, detail='Malformed JSON body.') from None
    try:
        return ShipmentConfirmation.model_validate(payload)
    except ValidationError:
        return None


@router.post(
    '/orders/{orderNumber}/shipments', operation_id='confirmShipment', status_code=201,
    response_model=ShipmentResult,
    openapi_extra={
        'requestBody': {'required': True, 'content': {'application/json': {'schema': _request_schema()}}},
    },
)
async def confirm_shipment_route(
    request: Request,
    order_number: Annotated[str, Path(alias='orderNumber', pattern=r'^[A-Z0-9-]{1,20}$')],
    _idempotency_key: Annotated[UUID, Header(alias=IDEMPOTENCY_HEADER)],
    bc: Annotated[BusinessCentral, Depends(get_bc)],
    store: Annotated[IdempotencyStore, Depends(get_idempotency_store)],
    services: Annotated[ShipmentServices | None, Depends(get_shipment_services)],
) -> Response:
    """Use transport idempotency before ERP work (integration-standards.md#idempotency)."""
    if len(request.headers.getlist(IDEMPOTENCY_HEADER)) != 1:
        raise ProblemError(400, detail='Supply exactly one Idempotency-Key.')

    try:
        async with asyncio.timeout(_WORK_BUDGET_SECONDS):
            body = await _read_body(request)
            if body is not None:
                # Expose only approved informational values to the request logger.
                request.state.informational = {
                    'fabrikamShipmentId': body.fabrikam_shipment_id,
                    'shippedAt': body.shipped_at,
                    'weightLb': [str(package.weight_lb) if package.weight_lb is not None else None
                                 for package in body.packages],
                }

            async def run() -> JSONResponse:
                if body is None:
                    raise ProblemError(422, detail='The shipment confirmation body is invalid.')
                if services is None:
                    raise ProblemError(503, detail='Shipment confirmation is not configured.')
                result = await confirm_shipment(
                    bc, services, order_number, body.fabrikam_shipment_id,
                    tuple(ShipmentLine(line.line_number, line.sku, line.quantity_shipped) for line in body.lines),
                    Tracking(body.carrier.code, body.carrier.service,
                             tuple(package.tracking_number for package in body.packages)),
                )
                response = ShipmentResult(order_number=result.order_number, shipment_number=result.shipment_number,
                                          fully_shipped=result.fully_shipped)
                return JSONResponse(status_code=201, content=response.model_dump(by_alias=True))

            return await run_idempotent(request, store, 'confirmShipment', run)
    except TimeoutError:
        raise ProblemError(503, detail='Shipment confirmation could not be completed in time.') from None
