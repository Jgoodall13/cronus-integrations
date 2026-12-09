"""Acknowledgement certification and regressions: testing-standards.md#required-tests."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest

from app.bc_client import BusinessCentralUncertain
from app.settings import API_KEY_HEADER, BASE_PATH, IDEMPOTENCY_HEADER

_ORDER = "S-ORD101001"
_FAB_ID = "FAB-2026-004211"
_OTHER_ID = "FAB-2026-004212"
_BODY = {"fabrikamOrderId": _FAB_ID, "warehouseCode": "ATL1", "receivedAt": "2026-12-14T15:04:05Z"}
_RESULT = {"orderNumber": _ORDER, "fabrikamOrderId": _FAB_ID, "status": "acknowledged"}


def _url(order_number=_ORDER):
    return f"{BASE_PATH}/orders/{order_number}/acknowledgement"


def _headers(auth_headers):
    return {**auth_headers, IDEMPOTENCY_HEADER: str(uuid4())}


def _assert_problem(response, status):
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    problem = response.json()
    assert problem["status"] == status
    assert problem["type"] and problem["title"]


def test_acknowledge_order_cert_02_removes_ready_order(client, auth_headers, fake_bc):
    before = client.get(f"{BASE_PATH}/orders", params={"status": "ready"}, headers=auth_headers)
    assert before.status_code == 200
    assert _ORDER in {row["orderNumber"] for row in before.json()["orders"]}

    response = client.post(
        _url(), json={**_BODY, "futureField": True}, headers=_headers(auth_headers)
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == _RESULT
    write, = fake_bc.writes()
    assert (write.method, write.entity, write.id) == (
        "patch", "salesOrders", fake_bc.order(_ORDER)["id"]
    )
    assert write.args["changes"] == {"externalDocumentNumber": _FAB_ID}
    assert fake_bc.order(_ORDER)["externalDocumentNumber"] == _FAB_ID

    after = client.get(f"{BASE_PATH}/orders", params={"status": "ready"}, headers=auth_headers)
    assert after.status_code == 200
    assert _ORDER not in {row["orderNumber"] for row in after.json()["orders"]}


def test_acknowledge_order_cert_03_replays_without_erp_calls(client, auth_headers, fake_bc):
    headers = _headers(auth_headers)
    first = client.post(_url(), json=_BODY, headers=headers)
    calls = list(fake_bc.calls)
    replay = client.post(_url(), json=_BODY, headers=headers)
    assert replay.status_code == first.status_code == 200
    assert replay.content == first.content
    assert replay.headers["content-type"] == first.headers["content-type"]
    assert fake_bc.calls == calls
    assert len(fake_bc.writes()) == 1


def test_acknowledge_order_matching_reference_is_noop_with_new_key(client, auth_headers, fake_bc):
    body = {"fabrikamOrderId": "FAB-2026-000001", "receivedAt": "2026-12-14T15:04:05+00:00"}
    for _ in range(2):
        response = client.post(_url("S-ORD101013"), json=body, headers=_headers(auth_headers))
        assert response.status_code == 200
        assert response.json() == {**_RESULT, "orderNumber": "S-ORD101013", "fabrikamOrderId": body["fabrikamOrderId"]}
    assert fake_bc.writes() == []


@pytest.mark.parametrize("order_number, stored", [("S-ORD101013", "FAB-2026-000001"), ("S-ORD101005", "Y-3")])
def test_acknowledge_order_cert_04_protects_partner_and_legacy_references(
    client, auth_headers, fake_bc, order_number, stored
):
    response = client.post(_url(order_number), json=_BODY, headers=_headers(auth_headers))
    _assert_problem(response, 409)
    assert fake_bc.order(order_number)["externalDocumentNumber"] == stored
    assert fake_bc.writes() == []


@pytest.mark.parametrize("credentials", [{}, {API_KEY_HEADER: "wrong-test-key-not-secret"}])
def test_acknowledge_order_cert_06_authenticates_before_validation(client, fake_bc, credentials):
    response = client.post(_url(), content="{", headers={**credentials, "Content-Type": "application/json"})
    _assert_problem(response, 401)
    assert fake_bc.calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"receivedAt": _BODY["receivedAt"]},
        {"fabrikamOrderId": _FAB_ID},
        {**_BODY, "fabrikamOrderId": "FAB-2026-4211"},
        {**_BODY, "warehouseCode": "W" * 11},
        {**_BODY, "warehouseCode": None},
        {**_BODY, "receivedAt": "2026-12-14T15:04:05+01:00"},
        {**_BODY, "receivedAt": "2026-02-30T15:04:05Z"},
        {**_BODY, "receivedAt": "2026-12-14T15:04:05"},
    ],
)
def test_acknowledge_order_invalid_body(client, auth_headers, fake_bc, body):
    _assert_problem(client.post(_url(), json=body, headers=_headers(auth_headers)), 422)
    assert fake_bc.calls == []


def test_acknowledge_order_wrong_media_type(client, auth_headers, fake_bc):
    headers = {**_headers(auth_headers), "Content-Type": "application/vendor+json"}
    _assert_problem(client.post(_url(), content="{", headers=headers), 422)
    assert fake_bc.calls == []


def test_acknowledge_order_malformed_json(client, auth_headers, fake_bc):
    headers = {**_headers(auth_headers), "Content-Type": "application/json"}
    _assert_problem(client.post(_url(), content="{", headers=headers), 400)
    assert fake_bc.calls == []


@pytest.mark.parametrize("key", [None, "not-a-uuid"])
def test_acknowledge_order_requires_uuid_key(client, auth_headers, fake_bc, key):
    headers = dict(auth_headers)
    if key is not None:
        headers[IDEMPOTENCY_HEADER] = key
    _assert_problem(client.post(_url(), json=_BODY, headers=headers), 400)
    assert fake_bc.calls == []


def test_acknowledge_order_invalid_path(client, auth_headers, fake_bc):
    _assert_problem(client.post(_url("s-ord101001"), json=_BODY, headers=_headers(auth_headers)), 400)
    assert fake_bc.calls == []


def test_acknowledge_order_unknown_order_problem_replays(client, auth_headers, fake_bc):
    headers = _headers(auth_headers)
    url = _url("S-ORD999999")
    response = client.post(url, json=_BODY, headers=headers)
    _assert_problem(response, 404)
    call, = fake_bc.calls
    assert call.method == "list" and call.args["where"] == {"number": "S-ORD999999"}
    replay = client.post(url, json=_BODY, headers=headers)
    _assert_problem(replay, 404)
    assert replay.content == response.content
    assert fake_bc.calls == [call]
    assert fake_bc.writes() == []


def test_acknowledge_order_same_key_changed_body(client, auth_headers, fake_bc):
    headers = _headers(auth_headers)
    assert client.post(_url(), json=_BODY, headers=headers).status_code == 200
    calls = list(fake_bc.calls)
    changed = client.post(_url(), json={**_BODY, "warehouseCode": "ATL2"}, headers=headers)
    _assert_problem(changed, 422)
    assert fake_bc.calls == calls
    assert len(fake_bc.writes()) == 1


def test_acknowledge_order_concurrent_claim(client, auth_headers, fake_bc, monkeypatch):
    entered, release = Event(), Event()
    original_list = fake_bc.list

    async def blocked_list(*args, **kwargs):
        entered.set()
        assert await asyncio.to_thread(release.wait, 5)
        return await original_list(*args, **kwargs)

    monkeypatch.setattr(fake_bc, "list", blocked_list)
    headers = _headers(auth_headers)
    with ThreadPoolExecutor(max_workers=1) as worker:
        first = worker.submit(client.post, _url(), json=_BODY, headers=headers)
        try:
            assert entered.wait(5)
            _assert_problem(client.post(_url(), json=_BODY, headers=headers), 409)
            assert fake_bc.calls == []
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 200
    assert len(fake_bc.writes()) == 1


@pytest.mark.parametrize("reference, expected_status, attempts", [("", 200, 2), (_FAB_ID, 200, 1), ("Y-3", 409, 1)])
def test_acknowledge_order_412_rereads_and_reevaluates(
    client, auth_headers, fake_bc, monkeypatch, reference, expected_status, attempts
):
    original_patch = fake_bc.patch
    etags = []

    async def racing_patch(entity, order_id, changes, *, etag):
        etags.append(etag)
        if len(etags) == 1:
            external_change = {"externalDocumentNumber": reference} if reference else {"requestedDeliveryDate": "2026-12-16"}
            await original_patch(entity, order_id, external_change, etag=etag)
        return await original_patch(entity, order_id, changes, etag=etag)

    monkeypatch.setattr(fake_bc, "patch", racing_patch)
    response = client.post(_url(), json=_BODY, headers=_headers(auth_headers))
    if expected_status == 200:
        assert response.status_code == 200 and response.json() == _RESULT
    else:
        _assert_problem(response, 409)
    assert any(call.method == "get" for call in fake_bc.calls)
    assert len(etags) == len(set(etags)) == attempts
    assert fake_bc.order(_ORDER)["externalDocumentNumber"] == (reference or _FAB_ID)


def test_acknowledge_order_uncertain_commit_is_reconciled_without_another_patch(
    client, auth_headers, fake_bc, monkeypatch
):
    class LostWriteResponse(BusinessCentralUncertain):
        def __init__(self):
            Exception.__init__(self, "simulated lost write response")

    original_patch = fake_bc.patch

    async def patch_then_lose_response(*args, **kwargs):
        await original_patch(*args, **kwargs)
        raise LostWriteResponse()

    monkeypatch.setattr(fake_bc, "patch", patch_then_lose_response)
    headers = _headers(auth_headers)
    response = client.post(_url(), json=_BODY, headers=headers)
    assert response.status_code == 200 and response.json() == _RESULT
    assert [call.method for call in fake_bc.calls] == ["list", "patch", "get"]
    replay = client.post(_url(), json=_BODY, headers=headers)
    assert replay.content == response.content
    assert [call.method for call in fake_bc.calls] == ["list", "patch", "get"]
    assert len(fake_bc.writes()) == 1


def test_acknowledge_order_upstream_unavailable(client, auth_headers, fake_bc):
    fake_bc.fail_with(503)
    response = client.post(_url(), json=_BODY, headers=_headers(auth_headers))
    _assert_problem(response, 503)
    assert fake_bc.attempts == 4
    assert fake_bc.writes() == []
