"""Idempotency for state-changing endpoints (integration-standards.md#idempotency).

    @router.post("/things", status_code=201)
    async def create_thing(request: Request, body: ThingIn, bc=Depends(get_bc),
                           store=Depends(get_idempotency_store)) -> Response:
        async def run() -> Response:
            ...  # raise ProblemError for 404/409; return JSONResponse(..., status_code=201)
        return await run_idempotent(request, store, "createThing", run)

- No Idempotency-Key header: 400. Same key and same request: the stored response, replayed
  exactly, with no Business Central call. Same key and a different request (body, path or
  operation): 422. Same key while the first request is still running: 409.
- Responses below 500 are stored for IDEMPOTENCY_TTL_HOURS (24 by default), problems included.
  5xx responses are not stored: the partner may retry with the same key.
- The key is claimed atomically before any work, so concurrent duplicates write once.
- Business-level deduplication (e.g. a partner's shipment ID) is separate and is the operation's job.
"""

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from typing import Literal, Protocol

from fastapi import Request
from fastapi.responses import Response
from pydantic import BaseModel

from .errors import ProblemError, problem_response
from .settings import IDEMPOTENCY_HEADER, get_settings

MAX_KEY_LENGTH = 255


class IdempotencyRecord(BaseModel):
    fingerprint: str
    state: Literal["in_progress", "completed"]
    status_code: int = 0
    body: str = ""
    media_type: str = "application/json"
    created_at: float


class IdempotencyStore(Protocol):
    async def claim(self, key: str, fingerprint: str) -> IdempotencyRecord | None:
        """Atomically claim the key for this request. None if claimed; otherwise the existing record."""
        ...

    async def complete(self, key: str, record: IdempotencyRecord) -> None: ...

    async def release(self, key: str) -> None: ...


class InMemoryIdempotencyStore:
    """For tests and local runs. Production uses TableIdempotencyStore."""

    def __init__(self, ttl_hours: int = 24) -> None:
        self.ttl_s = ttl_hours * 3600
        self.records: dict[str, IdempotencyRecord] = {}
        self._lock = asyncio.Lock()

    async def claim(self, key: str, fingerprint: str) -> IdempotencyRecord | None:
        async with self._lock:
            existing = self.records.get(key)
            if existing and time.time() - existing.created_at < self.ttl_s:
                return existing
            self.records[key] = IdempotencyRecord(fingerprint=fingerprint, state="in_progress", created_at=time.time())
            return None

    async def complete(self, key: str, record: IdempotencyRecord) -> None:
        self.records[key] = record

    async def release(self, key: str) -> None:
        self.records.pop(key, None)


class TableIdempotencyStore:
    """Azure Table Storage, through the container's managed identity (no keys)."""

    def __init__(self, table_url: str, ttl_hours: int = 24) -> None:
        from azure.data.tables.aio import TableClient
        from azure.identity.aio import DefaultAzureCredential

        self.ttl_s = ttl_hours * 3600
        self.table = TableClient.from_table_url(table_url, credential=DefaultAzureCredential())

    @staticmethod
    def _entity_key(key: str) -> dict[str, str]:
        return {"PartitionKey": "idempotency", "RowKey": hashlib.sha256(key.encode()).hexdigest()}

    async def claim(self, key: str, fingerprint: str) -> IdempotencyRecord | None:
        from azure.core.exceptions import ResourceExistsError

        record = IdempotencyRecord(fingerprint=fingerprint, state="in_progress", created_at=time.time())
        try:
            await self.table.create_entity({**self._entity_key(key), **record.model_dump()})
            return None
        except ResourceExistsError:
            entity = await self.table.get_entity(**self._entity_key(key))
            existing = IdempotencyRecord.model_validate({k: v for k, v in entity.items() if k in IdempotencyRecord.model_fields})
            if time.time() - existing.created_at < self.ttl_s:
                return existing
            await self.table.upsert_entity({**self._entity_key(key), **record.model_dump()})
            return None

    async def complete(self, key: str, record: IdempotencyRecord) -> None:
        await self.table.upsert_entity({**self._entity_key(key), **record.model_dump()})

    async def release(self, key: str) -> None:
        await self.table.delete_entity(**self._entity_key(key))


def make_idempotency_store() -> IdempotencyStore:
    settings = get_settings()
    if settings.idempotency_table_url:
        return TableIdempotencyStore(settings.idempotency_table_url, settings.idempotency_ttl_hours)
    return InMemoryIdempotencyStore(settings.idempotency_ttl_hours)


def get_idempotency_store(request: Request) -> IdempotencyStore:
    """FastAPI dependency. Tests replace it through app.dependency_overrides."""
    return request.app.state.idempotency


async def fingerprint(request: Request, operation: str) -> str:
    raw = await request.body()
    try:
        canonical = json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":")).encode()
    except ValueError:
        canonical = raw
    return hashlib.sha256(operation.encode() + b"\n" + request.url.path.encode() + b"\n" + canonical).hexdigest()


async def run_idempotent(
    request: Request, store: IdempotencyStore, operation: str, run: Callable[[], Awaitable[Response]]
) -> Response:
    key = request.headers.get(IDEMPOTENCY_HEADER, "").strip()
    if not key or len(key) > MAX_KEY_LENGTH:
        raise ProblemError(400, f"A valid {IDEMPOTENCY_HEADER} header is required.")
    request_fingerprint = await fingerprint(request, operation)
    existing = await store.claim(key, request_fingerprint)
    if existing is not None:
        if existing.fingerprint != request_fingerprint:
            raise ProblemError(422, f"This {IDEMPOTENCY_HEADER} was already used for a different request.")
        if existing.state == "in_progress":
            raise ProblemError(409, f"A request with this {IDEMPOTENCY_HEADER} is still being processed.")
        return Response(existing.body, status_code=existing.status_code, media_type=existing.media_type)

    try:
        try:
            response = await run()
        except ProblemError as error:
            response = problem_response(error.status, error.detail, title=error.title, instance=request.url.path)
    except BaseException:
        await store.release(key)  # unexpected failure: nothing stored, so the partner can retry
        raise
    if response.status_code >= 500:
        await store.release(key)
        return response
    await store.complete(
        key,
        IdempotencyRecord(
            fingerprint=request_fingerprint,
            state="completed",
            status_code=response.status_code,
            body=bytes(response.body).decode(),
            media_type=response.media_type or "application/json",
            created_at=time.time(),
        ),
    )
    return response
