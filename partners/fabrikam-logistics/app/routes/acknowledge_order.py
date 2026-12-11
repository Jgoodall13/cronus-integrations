"""Fabrikam's acknowledgement endpoint; authentication is template middleware."""

import asyncio
import json
from datetime import datetime
from typing import Annotated, Literal, Never
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.bc_client import BusinessCentral, get_bc
from app.erp.acknowledge_order import acknowledge_order as apply_acknowledgement
from app.errors import ProblemError
from app.idempotency import IdempotencyStore, get_idempotency_store, run_idempotent
from app.settings import IDEMPOTENCY_HEADER

router = APIRouter()
_ORDER_PATTERN = r"^[A-Z0-9-]{1,20}$"
_UTC_TIMESTAMP_PATTERN = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|\+00:00)$"
)
_WORK_BUDGET_SECONDS = 9.5


class Acknowledgement(BaseModel):
    """Validate contract fields and ignore future fields per security-checklist.md#input-validation."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore", strict=True)

    fabrikam_order_id: str = Field(
        alias="fabrikamOrderId", pattern=r"^FAB-[0-9]{4}-[0-9]{6}$", max_length=35
    )
    warehouse_code: str = Field(alias="warehouseCode", max_length=10, default_factory=str)
    received_at: str = Field(
        alias="receivedAt",
        pattern=_UTC_TIMESTAMP_PATTERN,
        json_schema_extra={"format": "date-time"},
    )

    @field_validator("received_at")
    @classmethod
    def validate_received_at(cls, value: str) -> str:
        datetime.fromisoformat(value.upper())
        return value


class AcknowledgementResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    order_number: str = Field(alias="orderNumber")
    fabrikam_order_id: str = Field(alias="fabrikamOrderId")
    status: Literal["acknowledged"] = "acknowledged"


def _reject_non_json_constant(value: str) -> Never:
    raise ValueError("A non-JSON numeric constant was supplied.")


def _attach_informational_fields(request: Request, body: Acknowledgement) -> None:
    """Pass only validated informational fields to the request logger; never to ERP."""
    fields = getattr(request.state, "log_fields", {})
    fields["receivedAt"] = body.received_at
    if "warehouse_code" in body.model_fields_set:
        fields["warehouseCode"] = body.warehouse_code
    request.state.log_fields = fields


@router.post(
    "/orders/{orderNumber}/acknowledgement",
    operation_id="acknowledgeOrder",
    response_model=AcknowledgementResult,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": Acknowledgement.model_json_schema()}},
        }
    },
)
async def acknowledge_order(
    request: Request,
    order_number: Annotated[str, Path(alias="orderNumber", pattern=_ORDER_PATTERN)],
    _idempotency_key: Annotated[UUID, Header(alias=IDEMPOTENCY_HEADER)],
    bc: BusinessCentral = Depends(get_bc),
    store: IdempotencyStore = Depends(get_idempotency_store),
) -> Response:
    """Use the template reservation and replay per integration-standards.md#idempotency."""
    if len(request.headers.getlist(IDEMPOTENCY_HEADER)) != 1:
        raise ProblemError(400, detail="Supply exactly one Idempotency-Key.")
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise ProblemError(400, detail="Content-Type must be application/json.")
    try:
        payload = json.loads(
            (await request.body()).decode("utf-8"), parse_constant=_reject_non_json_constant
        )
    except ValueError:
        raise ProblemError(400, detail="Malformed JSON body.") from None

    try:
        body = Acknowledgement.model_validate(payload)
    except ValidationError:
        body = None
    if body is not None:
        _attach_informational_fields(request, body)

    async def run() -> Response:
        if body is None:
            raise ProblemError(422, detail="The acknowledgement body is invalid.")
        await apply_acknowledgement(bc, order_number, body.fabrikam_order_id)
        result = AcknowledgementResult(
            order_number=order_number,
            fabrikam_order_id=body.fabrikam_order_id,
            status="acknowledged",
        )
        return JSONResponse(result.model_dump(by_alias=True))

    try:
        async with asyncio.timeout(_WORK_BUDGET_SECONDS):
            return await run_idempotent(request, store, "acknowledgeOrder", run)
    except TimeoutError:
        raise ProblemError(503, detail="The acknowledgement could not be completed in time.") from None
