"""Fabrikam acknowledgement wire contract (integration-standards.md#naming)."""

import asyncio
import json
import re
from datetime import datetime
from typing import Annotated, Literal, NoReturn

from fastapi import APIRouter, Depends, Header, Path, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.bc_client import BusinessCentral, get_bc
from app.erp.acknowledge_order import acknowledge_order as acknowledge_in_erp
from app.errors import ProblemError
from app.idempotency import IdempotencyStore, get_idempotency_store, run_idempotent
from app.settings import IDEMPOTENCY_HEADER

router = APIRouter()

_WORK_BUDGET_SECONDS = 9.8
_ORDER_NUMBER = r"^[A-Z0-9-]{1,20}$"
_UUID = r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
_UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|\+00:00)"
)
_SAFE_WAREHOUSE = re.compile(r"[A-Za-z0-9_-]{1,10}")


class Acknowledgement(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    fabrikam_order_id: str = Field(
        alias="fabrikamOrderId", pattern=r"^FAB-[0-9]{4}-[0-9]{6}$", max_length=35
    )
    warehouse_code: str = Field(default="", alias="warehouseCode", max_length=10)
    received_at: str = Field(alias="receivedAt", json_schema_extra={"format": "date-time"})

    @field_validator("received_at")
    @classmethod
    def validate_utc_timestamp(cls, value: str) -> str:
        if _UTC_TIMESTAMP.fullmatch(value) is None:
            raise ValueError("receivedAt must be an RFC 3339 UTC timestamp")
        datetime.fromisoformat(value.upper())
        return value


class AcknowledgementResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    order_number: str = Field(alias="orderNumber")
    fabrikam_order_id: str = Field(alias="fabrikamOrderId")
    status: Literal["acknowledged"] = "acknowledged"


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError("Not a JSON constant")


async def _read_acknowledgement(request: Request) -> Acknowledgement:
    """Distinguish JSON syntax from schema failures without reflecting input."""
    try:
        payload = json.loads(
            (await request.body()).decode("utf-8"), parse_constant=_reject_json_constant
        )
    except (ValueError, RecursionError):
        raise ProblemError(400, detail="The request body is not valid JSON.") from None
    try:
        return Acknowledgement.model_validate(payload)
    except ValidationError:
        raise ProblemError(422, detail="The acknowledgement body failed validation.") from None


def _set_request_log_fields(request: Request, acknowledgement: Acknowledgement) -> None:
    """Attach only safe informational values to the request log context."""
    fields = getattr(request.state, "log_fields", {})
    fields["received_at"] = acknowledgement.received_at
    if _SAFE_WAREHOUSE.fullmatch(acknowledgement.warehouse_code):
        fields["warehouse_code"] = acknowledgement.warehouse_code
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
    order_number: Annotated[str, Path(alias="orderNumber", pattern=_ORDER_NUMBER)],
    idempotency_key: Annotated[str, Header(alias=IDEMPOTENCY_HEADER, pattern=_UUID)],
    bc: Annotated[BusinessCentral, Depends(get_bc)],
    store: Annotated[IdempotencyStore, Depends(get_idempotency_store)],
) -> Response:
    """Use the template claim and response replay (integration-standards.md#idempotency)."""
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise ProblemError(400, detail="Content-Type must be application/json.")

    async def run() -> Response:
        acknowledgement = await _read_acknowledgement(request)
        _set_request_log_fields(request, acknowledgement)
        reference = await acknowledge_in_erp(bc, order_number, acknowledgement.fabrikam_order_id)
        result = AcknowledgementResult(order_number=order_number, fabrikam_order_id=reference)
        return JSONResponse(result.model_dump(mode="json", by_alias=True))

    try:
        async with asyncio.timeout(_WORK_BUDGET_SECONDS):
            return await run_idempotent(request, store, "acknowledgeOrder", run)
    except TimeoutError:
        raise ProblemError(503) from None
