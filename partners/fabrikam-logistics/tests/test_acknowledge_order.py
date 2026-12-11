"""Acknowledgement certification and regressions (testing-standards.md#required-tests)."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from uuid import uuid4

import pytest

from app.bc_client import BusinessCentralUncertain
from app.settings import API_KEY_HEADER, BASE_PATH, IDEMPOTENCY_HEADER

ORDER = "S-ORD101001"
REFERENCE = "FAB-2026-004211"
OTHER_REFERENCE = "FAB-2026-004212"
BODY = {
    "fabrikamOrderId": REFERENCE,
    "warehouseCode": "ATL1",
    "receivedAt": "2026-12-14T15:04:05Z",
}


def _url(order=ORDER):
    return f"{BASE_PATH}/orders/{order}/acknowledgement"


def _headers(auth_headers, key=None):
    return {**auth_headers, IDEMPOTENCY_HEADER: key or str(uuid4())}


def _assert_problem(response, status):
    assert response.status_code == status
    assert response.headers["content-type"].split(";", 1)[0] == "application/problem+json"
    assert response.json()["status"] == status
    assert response.json()["type"]
    assert response.json()["title"]


def test_acknowledge_order_cert_02_removes_order_from_ready_list(client, fake_bc, auth_headers):
    def ready_numbers():
        response = client.get(f"{BASE_PATH}/orders?status=ready", headers=auth_headers)
        assert response.status_code == 200
        return {row["orderNumber"] for row in response.json()["orders"]}

    assert ORDER in ready_numbers()
    response = client.post(_url(), json={**BODY, "futureField": "ignored"}, headers=_headers(auth_headers))
    assert response.status_code == 200
    assert response.json() == {
        "orderNumber": ORDER, "fabrikamOrderId": REFERENCE, "status": "acknowledged"
    }
    assert ORDER not in ready_numbers()
    write, = fake_bc.writes()
    assert (write.method, write.entity, write.id) == ("patch", "salesOrders", fake_bc.order(ORDER)["id"])
    assert write.args["changes"] == {"externalDocumentNumber": REFERENCE}


def test_acknowledge_order_cert_03_replays_without_erp(client, fake_bc, auth_headers):
    headers = _headers(auth_headers)
    original = client.post(_url(), json=BODY, headers=headers)
    calls = list(fake_bc.calls)
    replay = client.post(_url(), json=BODY, headers=headers)
    assert original.status_code == replay.status_code == 200
    assert replay.content == original.content
    assert replay.headers["content-type"] == original.headers["content-type"]
    assert fake_bc.calls == calls
    assert len(fake_bc.writes()) == 1


@pytest.mark.parametrize(("order", "stored"), [("S-ORD101013", "FAB-2026-000001"), ("S-ORD101005", "Y-3")])
def test_acknowledge_order_cert_04_keeps_existing_reference(client, fake_bc, auth_headers, order, stored):
    response = client.post(_url(order), json=BODY, headers=_headers(auth_headers))
    _assert_problem(response, 409)
    assert fake_bc.order(order)["externalDocumentNumber"] == stored
    assert not fake_bc.writes()


def test_acknowledge_order_cert_06_authenticates_before_replay_and_parsing(client, fake_bc, auth_headers):
    headers = _headers(auth_headers)
    assert client.post(_url(), json=BODY, headers=headers).status_code == 200
    calls = list(fake_bc.calls)
    wrong = {**headers, API_KEY_HEADER: "wrong-test-key"}
    _assert_problem(client.post(_url(), json=BODY, headers=wrong), 401)
    _assert_problem(client.post(_url("bad_path"), content="{", headers=wrong), 401)
    _assert_problem(client.post(_url(), json=BODY, headers={IDEMPOTENCY_HEADER: headers[IDEMPOTENCY_HEADER]}), 401)
    assert fake_bc.calls == calls


def test_acknowledge_order_same_reference_with_new_key_is_noop(client, fake_bc, auth_headers):
    first = client.post(_url(), json=BODY, headers=_headers(auth_headers))
    second = client.post(_url(), json=BODY, headers=_headers(auth_headers))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(fake_bc.writes()) == 1


def test_acknowledge_order_same_key_changed_body_is_rejected(client, fake_bc, auth_headers):
    headers = _headers(auth_headers)
    assert client.post(_url(), json=BODY, headers=headers).status_code == 200
    calls = list(fake_bc.calls)
    changed = {**BODY, "fabrikamOrderId": OTHER_REFERENCE}
    _assert_problem(client.post(_url(), json=changed, headers=headers), 422)
    assert fake_bc.calls == calls


def test_acknowledge_order_same_key_changed_target_is_rejected(client, fake_bc, auth_headers):
    headers = _headers(auth_headers)
    assert client.post(_url(), json=BODY, headers=headers).status_code == 200
    calls = list(fake_bc.calls)
    _assert_problem(client.post(_url("S-ORD101010"), json=BODY, headers=headers), 422)
    assert fake_bc.calls == calls


def test_acknowledge_order_concurrent_retry_writes_once(client, fake_bc, auth_headers, monkeypatch):
    entered = Event()
    release = Event()
    patch = fake_bc.patch

    async def paused_patch(*args, **kwargs):
        entered.set()
        assert await asyncio.to_thread(release.wait, 8), "Test did not release the first PATCH"
        return await patch(*args, **kwargs)

    monkeypatch.setattr(fake_bc, "patch", paused_patch)
    headers = _headers(auth_headers)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(client.post, _url(), json=BODY, headers=headers)
        try:
            assert entered.wait(3), "First acknowledgement did not reach PATCH"
            _assert_problem(client.post(_url(), json=BODY, headers=headers), 409)
        finally:
            release.set()
        original = first.result(timeout=5)
    replay = client.post(_url(), json=BODY, headers=headers)
    assert original.status_code == replay.status_code == 200
    assert original.content == replay.content
    assert len(fake_bc.writes()) == 1


@pytest.mark.parametrize("intervening_reference", ["", "Y-3", REFERENCE])
def test_acknowledge_order_stale_etag_rereads_and_rechecks_rules(
    client, fake_bc, auth_headers, monkeypatch, intervening_reference
):
    patch = fake_bc.patch
    supplied_etags = []

    async def race(entity, record_id, changes, *, etag, parent=None):
        assert etag == fake_bc.order(ORDER)["@odata.etag"]
        supplied_etags.append(etag)
        if len(supplied_etags) == 1:
            await patch(entity, record_id, {"externalDocumentNumber": intervening_reference}, etag=etag)
            return await patch(entity, record_id, changes, etag="stale-test-etag")
        return await patch(entity, record_id, changes, etag=etag, parent=parent)

    monkeypatch.setattr(fake_bc, "patch", race)
    response = client.post(_url(), json=BODY, headers=_headers(auth_headers))
    assert [call.method for call in fake_bc.calls].count("get") == 1
    if intervening_reference == "Y-3":
        _assert_problem(response, 409)
    else:
        assert response.status_code == 200
    assert len(supplied_etags) == (1 if intervening_reference else 2)
    assert fake_bc.order(ORDER)["externalDocumentNumber"] == (intervening_reference or REFERENCE)


def test_acknowledge_order_second_stale_etag_does_not_retry(client, fake_bc, auth_headers, monkeypatch):
    patch = fake_bc.patch

    async def always_stale(entity, record_id, changes, *, etag, parent=None):
        return await patch(entity, record_id, changes, etag="stale-test-etag")

    monkeypatch.setattr(fake_bc, "patch", always_stale)
    _assert_problem(client.post(_url(), json=BODY, headers=_headers(auth_headers)), 409)
    assert [call.method for call in fake_bc.calls] == ["list", "patch", "get", "patch"]
    assert fake_bc.order(ORDER)["externalDocumentNumber"] == ""


def test_acknowledge_order_confirms_committed_patch_after_lost_response(client, fake_bc, auth_headers, monkeypatch):
    class LostResponse(BusinessCentralUncertain):
        def __init__(self):
            Exception.__init__(self, "Test write response lost")

    patch = fake_bc.patch

    async def commit_then_lose_response(*args, **kwargs):
        await patch(*args, **kwargs)
        raise LostResponse()

    monkeypatch.setattr(fake_bc, "patch", commit_then_lose_response)
    headers = _headers(auth_headers)
    original = client.post(_url(), json=BODY, headers=headers)
    assert original.status_code == 200
    calls = list(fake_bc.calls)
    assert [call.method for call in calls] == ["list", "patch", "get"]
    replay = client.post(_url(), json=BODY, headers=headers)
    assert replay.status_code == 200
    assert replay.content == original.content
    assert fake_bc.calls == calls
    assert len(fake_bc.writes()) == 1


def test_acknowledge_order_unknown_order_problem_is_replayed(client, fake_bc, auth_headers):
    headers = _headers(auth_headers)
    url = _url("S-ORD999999")
    original = client.post(url, json=BODY, headers=headers)
    _assert_problem(original, 404)
    assert len(fake_bc.calls) == 1
    assert fake_bc.calls[0].args["where"] == {"number": "S-ORD999999"}
    replay = client.post(url, json=BODY, headers=headers)
    _assert_problem(replay, 404)
    assert replay.content == original.content
    assert len(fake_bc.calls) == 1
    assert not fake_bc.writes()


@pytest.mark.parametrize("change", [
    {"fabrikamOrderId": "FAB-2026-4211"}, {"receivedAt": None},
    {"receivedAt": "2026-02-30T15:04:05Z"}, {"receivedAt": "2026-12-14T15:04:05-05:00"},
    {"warehouseCode": "12345678901"}, {"warehouseCode": None},
])
def test_acknowledge_order_invalid_body(client, fake_bc, auth_headers, change):
    _assert_problem(client.post(_url(), json={**BODY, **change}, headers=_headers(auth_headers)), 422)
    assert not fake_bc.calls


def test_acknowledge_order_malformed_requests(client, fake_bc, auth_headers):
    headers = _headers(auth_headers)
    _assert_problem(client.post(_url("s-ord101001"), json=BODY, headers=headers), 400)
    _assert_problem(client.post(_url(), json=BODY, headers=auth_headers), 400)
    _assert_problem(client.post(_url(), json=BODY, headers=_headers(auth_headers, "not-a-uuid")), 400)
    _assert_problem(client.post(_url(), content="{}", headers={**headers, "Content-Type": "text/plain"}), 400)
    _assert_problem(client.post(_url(), content="{", headers={**headers, "Content-Type": "application/json"}), 400)
    assert not fake_bc.calls


def test_acknowledge_order_erp_unavailable_within_deadline(client, fake_bc, auth_headers):
    fake_bc.fail_with(503)
    start = monotonic()
    response = client.post(_url(), json=BODY, headers=_headers(auth_headers))
    assert monotonic() - start < 10
    _assert_problem(response, 503)
    assert fake_bc.attempts == 4
    assert not fake_bc.writes()
