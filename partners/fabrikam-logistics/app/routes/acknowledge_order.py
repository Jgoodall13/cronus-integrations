"""Acknowledgement wire format and validation (security-checklist.md#input-validation)."""

import asyncio
import json
import re
from datetime import datetime
from typing import Annotated, Literal, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.bc_client import BusinessCentral, get_bc
from app.erp.acknowledge_order import acknowledge_order
from app.errors import ProblemError
from app.idempotency import IdempotencyStore, get_idempotency_store, run_idempotent
from app.settings import IDEMPOTENCY_HEADER

router = APIRouter()
_ORDER_NUMBER = r"^[A-Z0-9-]{1,20}$"
_FABRIKAM_ID = r"^FAB-[0-9]{4}-[0-9]{6}$"
_ACK_TIMEOUT_SECONDS = 9.0
_UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|\+00:00)"
)


class Acknowledgement(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore", strict=True)

    fabrikam_order_id: str = Field(alias="fabrikamOrderId", pattern=_FABRIKAM_ID)
    warehouse_code: str = Field(default="", alias="warehouseCode", max_length=10)
    received_at: str = Field(alias="receivedAt", json_schema_extra={"format": "date-time"})

    @field_validator("received_at")
    @classmethod
    def validate_received_at(cls, value: str) -> str:
        if not _UTC_TIMESTAMP.fullmatch(value):
            raise ValueError("Expected an RFC 3339 timestamp in UTC")
        datetime.fromisoformat(value.upper())
        return value


class AcknowledgementResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    order_number: str = Field(alias="orderNumber")
    fabrikam_order_id: str = Field(alias="fabrikamOrderId")
    status: Literal["acknowledged"] = "acknowledged"


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError("Non-JSON numeric constant")


@router.post(
    "/orders/{orderNumber}/acknowledgement",
    operation_id="acknowledgeOrder",
    response_model=AcknowledgementResult,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": Acknowledgement.model_json_schema()}},
        },
    },
)
async def post_acknowledgement(
    request: Request,
    orderNumber: Annotated[str, Path(pattern=_ORDER_NUMBER)],
    idempotency_key: Annotated[str, Header(alias=IDEMPOTENCY_HEADER, json_schema_extra={"format": "uuid"})],
    bc: BusinessCentral = Depends(get_bc),
    store: IdempotencyStore = Depends(get_idempotency_store),
) -> Response:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _ACK_TIMEOUT_SECONDS
    try:
        canonical_key = str(UUID(idempotency_key))
    except ValueError:
        raise ProblemError(400, detail="Idempotency-Key must be a UUID.") from None
    if canonical_key != idempotency_key.lower():
        raise ProblemError(400, detail="Idempotency-Key must be a UUID.")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise ProblemError(400, detail="Content-Type must be application/json.")

    async def run() -> Response:
        try:
            data = json.loads((await request.body()).decode("utf-8"), parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            raise ProblemError(400, detail="Malformed JSON request body.") from None
        if not isinstance(data, dict):
            raise ProblemError(422, detail="Expected an acknowledgement object.")
        wire_fields = {field.alias for field in Acknowledgement.model_fields.values()}
        try:
            body = Acknowledgement.model_validate({k: v for k, v in data.items() if k in wire_fields})
        except ValidationError:
            raise ProblemError(422, detail="Invalid acknowledgement fields.") from None

        request.state.informational = body.model_dump(
            by_alias=True, include={"warehouse_code", "received_at"}, exclude_unset=True,
        )
        if loop.time() >= deadline:
            raise ProblemError(503, detail="Acknowledgement exceeded its time budget.")
        try:
            # One deadline covers lock acquisition and every ERP call. Translate
            # cancellation here so the template can release its request claim normally.
            async with asyncio.timeout_at(deadline):
                await acknowledge_order(bc, orderNumber, body.fabrikam_order_id)
        except TimeoutError:
            raise ProblemError(503, detail="Acknowledgement exceeded its time budget.") from None
        result = AcknowledgementResult(order_number=orderNumber, fabrikam_order_id=body.fabrikam_order_id)
        return JSONResponse(result.model_dump(by_alias=True))

    return await run_idempotent(request, store, "acknowledgeOrder", run)
