"""Fabrikam acknowledgement contract.

See security-checklist.md#input-validation and
integration-standards.md#idempotency.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Path, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.bc_client import BusinessCentral, get_bc
from app.erp.acknowledge_order import acknowledge_order as record_acknowledgement
from app.errors import ProblemError
from app.idempotency import IdempotencyStore, get_idempotency_store, run_idempotent
from app.settings import IDEMPOTENCY_HEADER

_ORDER_PATTERN = r"^[A-Z0-9-]{1,20}$"
_UUID_PATTERN = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
_UTC_PATTERN = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|\+00:00)$"
)


class JsonBodyRoute(APIRoute):
    """Reject the wrong media type before FastAPI attempts to parse the body."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()

        async def require_json(request: Request) -> Response:
            content_type = request.headers.get("content-type", "")
            if content_type.split(";", 1)[0].strip().lower() != "application/json":
                raise ProblemError(422, detail="Content-Type must be application/json.")
            return await handle(request)

        return require_json


router = APIRouter(route_class=JsonBodyRoute)


async def require_post_idempotency_key(
    key: Annotated[str, Header(alias=IDEMPOTENCY_HEADER, pattern=_UUID_PATTERN)],
) -> None:
    """Shared UUID header dependency; the template owns claims and replay."""


class Acknowledgement(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore", strict=True)

    fabrikam_order_id: str = Field(alias="fabrikamOrderId", pattern=r"^FAB-[0-9]{4}-[0-9]{6}$")
    warehouse_code: str = Field(default="", alias="warehouseCode", max_length=10)
    received_at: str = Field(
        alias="receivedAt", pattern=_UTC_PATTERN, json_schema_extra={"format": "date-time"}
    )

    @field_validator("received_at")
    @classmethod
    def validate_calendar_time(cls, value: str) -> str:
        datetime.fromisoformat(value.upper())
        return value


class AcknowledgementResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    order_number: str = Field(alias="orderNumber")
    fabrikam_order_id: str = Field(alias="fabrikamOrderId")
    status: Literal["acknowledged"] = "acknowledged"


@router.post(
    "/orders/{orderNumber}/acknowledgement",
    operation_id="acknowledgeOrder",
    response_model=AcknowledgementResult,
    dependencies=[Depends(require_post_idempotency_key)],
)
async def acknowledge_order(
    request: Request,
    order_number: Annotated[str, Path(alias="orderNumber", pattern=_ORDER_PATTERN)],
    body: Acknowledgement,
    bc: Annotated[BusinessCentral, Depends(get_bc)],
    store: Annotated[IdempotencyStore, Depends(get_idempotency_store)],
) -> Response:
    # Supply only validated informational fields to the template request logger.
    informational = {"receivedAt": body.received_at}
    if "warehouse_code" in body.model_fields_set:
        informational["warehouseCode"] = body.warehouse_code
    request.state.informational = informational

    async def run() -> JSONResponse:
        await record_acknowledgement(bc, order_number, body.fabrikam_order_id)
        result = AcknowledgementResult(
            order_number=order_number, fabrikam_order_id=body.fabrikam_order_id
        )
        return JSONResponse(result.model_dump(mode="json", by_alias=True))

    return await run_idempotent(request, store, "acknowledgeOrder", run)
