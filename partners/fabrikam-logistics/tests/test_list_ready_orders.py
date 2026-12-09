"""Offline GET certification and edge cases (testing-standards.md#required-tests)."""

import json
from decimal import Decimal

import pytest

from app.settings import API_KEY_HEADER, BASE_PATH

PATH = f"{BASE_PATH}/orders"
FIRST = "S-ORD101001"
SECOND = "S-ORD101010"


def _assert_problem(response, status):
    assert response.status_code == status
    assert response.headers["content-type"].split(";")[0] == "application/problem+json"
    body = response.json()
    assert body["status"] == status
    assert isinstance(body["type"], str) and body["type"]
    assert isinstance(body["title"], str) and body["title"]


def _numbers(body):
    return [order["orderNumber"] for order in body["orders"]]


def test_list_ready_orders_cert_01(client, fake_bc, auth_headers):
    response = client.get(PATH, params={"status": "ready"}, headers=auth_headers)
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    page = response.json()
    assert _numbers(page) == [FIRST, SECOND]
    assert page["nextCursor"] is None
    first, second = page["orders"]
    assert first["orderDate"] == "2026-12-01"
    assert first["customer"] == {"number": "10000", "name": "Adatum Corporation"}
    assert first["shipTo"]["city"] == "Atlanta"
    assert first["shipTo"]["state"] == "GA"
    assert first["shipTo"]["country"] == "US"
    assert first["serviceLevel"] == second["serviceLevel"] == "STANDARD"
    assert first["allowPartialShipment"] is True
    assert second["allowPartialShipment"] is False
    assert second["requestedDeliveryDate"] is None
    assert [
        (line["lineNumber"], line["sku"], line["quantity"], line["unitOfMeasure"])
        for line in first["lines"]
    ] == [(10000, "1896-S", 2, "PCS"), (30000, "1900-S", 6, "PCS")]
    assert second["lines"][0]["sku"] == "1906-S"
    assert all(line["sku"] and line["quantity"] > 0 for order in page["orders"] for line in order["lines"])
    assert [(call.method, call.entity) for call in fake_bc.calls] == [
        ("list", "salesOrders"), ("list", "salesOrderLines"), ("list", "salesOrderLines")
    ]
    assert fake_bc.calls[0].args["where"] == {"status": "Open", "externalDocumentNumber": ""}
    assert not fake_bc.writes()


def test_list_ready_orders_positive_decimals_and_shipped_flag(client, fake_bc, auth_headers):
    fake_bc.order(FIRST)["fullyShipped"] = True
    rows = {row["sequence"]: row for row in fake_bc.lines(FIRST)}
    rows[10000].update(quantity=1.2, shippedQuantity=1.1)
    rows[30000].update(quantity=1, shippedQuantity=2)
    response = client.get(PATH, params={"status": "ready"}, headers=auth_headers)
    assert response.status_code == 200
    lines = json.loads(response.text, parse_float=Decimal)["orders"][0]["lines"]
    assert len(lines) == 1
    assert lines[0]["quantity"] == Decimal("0.1")
    assert lines[0]["unitOfMeasure"] == "PCS"
    assert not fake_bc.writes()


def test_list_ready_orders_limit_counts_eligible_orders(client, fake_bc, auth_headers):
    for row in fake_bc.lines(FIRST):
        if row["lineType"] == "Item":
            row["shippedQuantity"] = row["quantity"]
    response = client.get(PATH, params={"status": "ready", "limit": 1}, headers=auth_headers)
    assert response.status_code == 200
    assert _numbers(response.json()) == [SECOND]
    assert response.json()["nextCursor"] is None
    assert not fake_bc.writes()


def test_list_ready_orders_empty(client, fake_bc, auth_headers):
    fake_bc.order(FIRST)["externalDocumentNumber"] = "FAB-2026-000001"
    fake_bc.order(SECOND)["status"] = "Draft"
    response = client.get(PATH, params={"status": "ready"}, headers=auth_headers)
    assert response.status_code == 200
    assert response.json() == {"orders": [], "nextCursor": None}
    assert len(fake_bc.calls) == 1 and not fake_bc.writes()


def test_list_ready_orders_keyset_survives_acknowledgement(client, fake_bc, auth_headers):
    fake_bc.order(SECOND)["orderDate"] = fake_bc.order(FIRST)["orderDate"]
    params = {"status": "ready", "limit": 1}
    first = client.get(PATH, params=params, headers=auth_headers)
    assert first.status_code == 200
    assert _numbers(first.json()) == [FIRST]
    token = first.json()["nextCursor"]
    assert isinstance(token, str) and 0 < len(token) <= 512
    assert FIRST not in token and "http" not in token
    fake_bc.order(FIRST)["externalDocumentNumber"] = "FAB-2026-000002"
    second = client.get(PATH, params={**params, "cursor": token}, headers=auth_headers)
    assert second.status_code == 200
    assert _numbers(second.json()) == [SECOND]
    assert second.json()["nextCursor"] is None
    assert not fake_bc.writes()


def test_list_ready_orders_exhausted_after_mutation(client, fake_bc, auth_headers):
    first = client.get(PATH, params={"status": "ready", "limit": 1}, headers=auth_headers)
    assert first.status_code == 200
    token = first.json()["nextCursor"]
    assert token
    fake_bc.order(SECOND)["externalDocumentNumber"] = "FAB-2026-000003"
    continuation = client.get(PATH, params={"status": "ready", "cursor": token}, headers=auth_headers)
    assert continuation.status_code == 200
    assert continuation.json() == {"orders": [], "nextCursor": None}
    assert not fake_bc.writes()


def test_list_ready_orders_tampered_cursor(client, fake_bc, auth_headers):
    first = client.get(PATH, params={"status": "ready", "limit": 1}, headers=auth_headers)
    assert first.status_code == 200
    token = first.json()["nextCursor"]
    assert token
    tampered = ("B" if token.startswith("A") else "A") + token[1:]
    before = len(fake_bc.calls)
    response = client.get(PATH, params={"status": "ready", "cursor": tampered}, headers=auth_headers)
    _assert_problem(response, 400)
    assert len(fake_bc.calls) == before
    assert not fake_bc.writes()


@pytest.mark.parametrize("query", [
    "", "?status=Open", "?status=ready&limit=0", "?status=ready&limit=101",
    "?status=ready&limit=1.0", "?status=ready&limit=abc", "?status=ready&cursor=",
    "?status=ready&cursor=A", "?status=ready&cursor=https://example.invalid/orders",
    "?status=ready&cursor=" + "a" * 513, "?status=ready&status=ready",
])
def test_list_ready_orders_malformed_query(client, fake_bc, auth_headers, query):
    _assert_problem(client.get(PATH + query, headers=auth_headers), 400)
    assert not fake_bc.calls


def test_list_ready_orders_ignores_unknown_query(client, fake_bc, auth_headers):
    response = client.get(PATH, params={"status": "ready", "futureOption": "true"}, headers=auth_headers)
    assert response.status_code == 200
    assert _numbers(response.json()) == [FIRST, SECOND]
    assert not fake_bc.writes()


@pytest.mark.parametrize("headers", [{}, {API_KEY_HEADER: "wrong-test-key-not-secret"}])
def test_list_ready_orders_cert_06_authentication_first(client, fake_bc, headers):
    _assert_problem(client.get(PATH, params={"status": "ready"}, headers=headers), 401)
    _assert_problem(client.get(PATH, params={"limit": "not-an-int", "cursor": "?"}, headers=headers), 401)
    assert not fake_bc.calls


def test_list_ready_orders_normalizes_optional_values(client, fake_bc, auth_headers):
    fake_bc.order(FIRST).update(
        shipToCountry=" us ", shipToAddressLine2=" ", shipToContact="Receiving desk",
        phoneNumber="", email="receiving@example.invalid", requestedDeliveryDate="2026-12-15",
    )
    fake_bc.order(SECOND).update(shipToContact="", phoneNumber=" ", email="not-an-email")
    response = client.get(PATH, params={"status": "ready", "limit": 100}, headers=auth_headers)
    assert response.status_code == 200
    first, second = response.json()["orders"]
    assert first["shipTo"]["country"] == "US"
    assert first["shipTo"]["addressLine2"] is None
    assert first["requestedDeliveryDate"] == "2026-12-15"
    assert first["contact"] == {"name": "Receiving desk", "phone": None, "email": "receiving@example.invalid"}
    assert "contact" not in second
    assert not fake_bc.writes()


@pytest.mark.parametrize("changes", [
    {"orderDate": "0001-01-01"}, {"orderDate": "2026-02-30"}, {"orderDate": "20261201"},
    {"requestedDeliveryDate": "bad-date"}, {"partialShipping": "true"},
    {"shipToCountry": "ZZ"}, {"shipToAddressLine1": None},
    {"shipToAddressLine1": "EXAMPLE-ADDRESS-" * 10}, {"number": "A" * 21},
])
def test_list_ready_orders_invalid_header_is_sanitized(client, fake_bc, auth_headers, changes):
    fake_bc.order(FIRST).update(changes)
    response = client.get(PATH, params={"status": "ready"}, headers=auth_headers)
    _assert_problem(response, 502)
    assert "EXAMPLE-ADDRESS-" not in response.text
    assert not fake_bc.writes()


@pytest.mark.parametrize("changes", [
    {"quantity": "NaN"}, {"shippedQuantity": None}, {"quantity": "unparseable"},
    {"lineObjectNumber": "A" * 21}, {"sequence": "10000"}, {"unitOfMeasureCode": "A" * 11},
])
def test_list_ready_orders_invalid_line_is_sanitized(client, fake_bc, auth_headers, changes):
    row = next(row for row in fake_bc.lines(FIRST) if row["sequence"] == 10000)
    row.update(changes)
    response = client.get(PATH, params={"status": "ready"}, headers=auth_headers)
    _assert_problem(response, 502)
    assert "unparseable" not in response.text
    assert not fake_bc.writes()


def test_list_ready_orders_upstream_unavailable(client, fake_bc, auth_headers):
    fake_bc.fail_with(503)
    _assert_problem(client.get(PATH, params={"status": "ready"}, headers=auth_headers), 503)
    assert fake_bc.attempts == 4
    assert not fake_bc.writes()
