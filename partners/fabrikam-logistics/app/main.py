"""Fabrikam Logistics adapter: FastAPI app factory.

Every module in app/routes/ defines `router` (an APIRouter for one contract operation, with
paths relative to /fabrikam/v1). create_app() includes them all under the base path, so a new
operation is one new module and no change here.

Run locally against the fake ERP:  BC_MODE=fake PARTNER_API_KEYS=test-key-not-secret uvicorn app.main:app
"""

import importlib
import logging
import pkgutil

from fastapi import FastAPI

from . import routes
from .auth import install_middleware
from .bc_client import BusinessCentral, make_business_central
from .errors import install_error_handlers
from .idempotency import IdempotencyStore, make_idempotency_store
from .settings import BASE_PATH, PARTNER

logging.basicConfig(level=logging.INFO, format="%(message)s")


def create_app(bc: BusinessCentral | None = None, idempotency: IdempotencyStore | None = None) -> FastAPI:
    app = FastAPI(title=f"CRONUS USA adapter for {PARTNER}", docs_url=None, redoc_url=None)
    app.state.bc = bc or make_business_central()
    app.state.idempotency = idempotency or make_idempotency_store()
    install_error_handlers(app)
    install_middleware(app)
    for module in pkgutil.iter_modules(routes.__path__):
        router = getattr(importlib.import_module(f"{routes.__name__}.{module.name}"), "router", None)
        if router is not None:
            app.include_router(router, prefix=BASE_PATH)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
