"""Configuration from environment variables (integration-standards.md#configuration).

No secrets in code or in this repo. Partner API keys come from Key Vault through the
container's managed identity and arrive as environment variables; Business Central is
reached with an Entra app (client credentials, federated to the managed identity).
"""

import os
from dataclasses import dataclass, field
from functools import lru_cache

PARTNER = "Fabrikam Logistics"
BASE_PATH = "/fabrikam/v1"
API_KEY_HEADER = "X-Fabrikam-Api-Key"
IDEMPOTENCY_HEADER = "Idempotency-Key"


def _keys(raw: str) -> tuple[str, ...]:
    return tuple(k.strip() for k in raw.split(",") if k.strip())


@dataclass(frozen=True)
class Settings:
    # Up to two active partner keys, comma-separated, so keys rotate without downtime.
    partner_api_keys: tuple[str, ...] = field(default_factory=lambda: _keys(os.environ.get("PARTNER_API_KEYS", "")))
    bc_tenant_id: str = field(default_factory=lambda: os.environ.get("BC_TENANT_ID", ""))
    bc_environment: str = field(default_factory=lambda: os.environ.get("BC_ENVIRONMENT", "Production"))
    bc_company_id: str = field(default_factory=lambda: os.environ.get("BC_COMPANY_ID", ""))
    bc_api_base: str = field(
        default_factory=lambda: os.environ.get("BC_API_BASE", "https://api.businesscentral.dynamics.com/v2.0")
    )
    # "http" talks to Business Central; "fake" serves the in-memory fake (local runs, contract tests).
    bc_mode: str = field(default_factory=lambda: os.environ.get("BC_MODE", "http"))
    bc_max_attempts: int = field(default_factory=lambda: int(os.environ.get("BC_MAX_ATTEMPTS", "4")))
    bc_backoff_base_s: float = field(default_factory=lambda: float(os.environ.get("BC_BACKOFF_BASE_S", "0.5")))
    bc_budget_s: float = field(default_factory=lambda: float(os.environ.get("BC_BUDGET_S", "10")))
    idempotency_table_url: str = field(default_factory=lambda: os.environ.get("IDEMPOTENCY_TABLE_URL", ""))
    idempotency_ttl_hours: int = field(default_factory=lambda: int(os.environ.get("IDEMPOTENCY_TTL_HOURS", "24")))
    max_body_bytes: int = field(default_factory=lambda: int(os.environ.get("MAX_BODY_BYTES", str(256 * 1024))))


@lru_cache
def get_settings() -> Settings:
    return Settings()
