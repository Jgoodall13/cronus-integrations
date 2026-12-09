"""Per-order serialization (integration-standards.md#concurrency, bc-api-playbook.md#shipping-an-order).

    async with order_lock(order_number):
        ...  # read, check, write and read back, with no other request for this order in between

In-process locks: correct while the adapter runs as a single replica (the CRONUS default for
partner adapters). Before scaling out, replace this with a distributed lock (an Azure Blob
lease per order) behind the same function.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

_locks: dict[str, asyncio.Lock] = {}


@asynccontextmanager
async def order_lock(order_number: str) -> AsyncIterator[None]:
    lock = _locks.setdefault(order_number, asyncio.Lock())
    async with lock:
        yield
