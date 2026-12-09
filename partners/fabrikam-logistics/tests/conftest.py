"""Shared fixtures (testing-standards.md#business-central-fake, #fixtures).

    def test_op_happy_path(client, fake_bc, auth_headers): ...

- `fake_bc`: a seeded FakeBusinessCentral (see app/bc_fake.py for the seed orders).
- `client`: a TestClient for the app, with fake_bc and an in-memory idempotency store injected
  through dependency_overrides. Partner key: 'test-key-not-secret'.
- `auth_headers`: the partner API key header. Add the idempotency header per test:
  {**auth_headers, "Idempotency-Key": "<a fresh UUID>"}.
- `idempotency_store`: the in-memory store behind `client`.
"""

import pytest
from fastapi.testclient import TestClient

from app.bc_client import get_bc
from app.bc_fake import FakeBusinessCentral
from app.idempotency import InMemoryIdempotencyStore, get_idempotency_store
from app.settings import API_KEY_HEADER, get_settings

TEST_KEY = "test-key-not-secret"


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PARTNER_API_KEYS", f"{TEST_KEY},second-test-key-not-secret")
    monkeypatch.setenv("BC_MODE", "fake")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def fake_bc() -> FakeBusinessCentral:
    return FakeBusinessCentral.seeded()


@pytest.fixture
def idempotency_store() -> InMemoryIdempotencyStore:
    return InMemoryIdempotencyStore()


@pytest.fixture
def client(fake_bc: FakeBusinessCentral, idempotency_store: InMemoryIdempotencyStore):
    from app.main import create_app

    app = create_app(bc=fake_bc, idempotency=idempotency_store)
    app.dependency_overrides[get_bc] = lambda: fake_bc
    app.dependency_overrides[get_idempotency_store] = lambda: idempotency_store
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.fixture
def auth_headers() -> dict[str, str]:
    return {API_KEY_HEADER: TEST_KEY}
