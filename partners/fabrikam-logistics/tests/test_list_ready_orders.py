"""Ready-order certification with the offline fake (testing-standards.md#required-tests)."""

import base64
from decimal import Decimal

import pytest

from app.settings import API_KEY_HEADER, BASE_PATH

ORDERS = f"{BASE_PATH}/orders"
FIRST = "S-ORD101001"
SECOND = "S-ORD101010"


def _assert_problem(response, status):
    assert response.status_code == status
    assert response.headers["content-type"].split(";", 1)[0] == "application/problem+json"
    problem = response.json()
    assert problem["status"] == status
    assert isinstance(problem["type"], str) and problem["type"]
    assert isinstance(problem["title"], str) and problem["title"]


def test_list_ready_orders_cert_01_and_filters(client, auth_headers, fake_bc):
    response = client.get(ORDERS, params={"status": "ready", "futureField": "ignored"}, headers=auth_headers)
    assert response.status_code == 200
    assert response.headers["content-type"].split(";", 1)[0] == "application/json"
    page = response.json()
    first, second = page["orders"]
    assert [first["orderNumber"], second["orderNumber"]] == [FIRST, SECOND]
    assert first["orderDate"] == "2026-12-01"
    assert first["requestedDeliveryDate"] == "2026-12-15"
    assert second["requestedDeliveryDate"] is None
    assert first["allowPartialShipment"] is True
    assert second["allowPartialShipment"] is False
    assert first["customer"] == {"number": "10000", "name": "Adatum Corporation"}
    assert first["shipTo"]["country"] == "US"
    assert [line["lineNumber"] for line in first["lines"]] == [10000, 30000]
    assert [line["quantity"] for line in first["lines"]] == [2, 6]
    for order in page["orders"]:
        assert order["serviceLevel"] == "STANDARD"
        assert order["lines"]
        for line in order["lines"]:
            assert line["sku"] and line["quantity"] > 0 and line["unitOfMeasure"] == "PCS"
    assert page["nextCursor"] is None
    call, *child_calls = fake_bc.calls
    assert call.method == "list" and call.entity == "salesOrders"
    assert call.args["where"] == {"status": "Open", "externalDocumentNumber": ""}
    assert [(call.method, call.entity) for call in child_calls] == [("list", "salesOrderLines")] * 2
    assert not fake_bc.writes()


@pytest.mark.parametrize("headers", [{}, {API_KEY_HEADER: "wrong-test-key-not-secret"}])
def test_list_ready_orders_cert_06_authenticates_before_validation(client, fake_bc, headers):
    response = client.get(ORDERS, params={"status": "draft", "limit": "bad"}, headers=headers)
    _assert_problem(response, 401)
    assert not fake_bc.calls


@pytest.mark.parametrize("query", [
    "", "status=", "status=Open", "status=ready&status=ready", "status=ready&limit=0",
    "status=ready&limit=101", "status=ready&limit=1.5", "status=ready&limit=1.0",
    "status=ready&limit=bad", "status=ready&limit=1&limit=2",
])
def test_list_ready_orders_invalid_query(client, auth_headers, fake_bc, query):
    _assert_problem(client.get(f"{ORDERS}?{query}", headers=auth_headers), 400)
    assert not fake_bc.calls


@pytest.mark.parametrize("cursor", [
    "", "!", "A", "x" * 513, "https://erp.example/orders?$skip=1",
    *[base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") for raw in (
        b"v2:2026-12-01:S-ORD101001", b"v1:2026-02-30:S-ORD101001",
        b"v1:20261201:S-ORD101001", b"v1:0001-01-01:S-ORD101001",
        b"v1:2026-12-01:invalid'number", b"v1:2026-12-01",
    )],
])
def test_list_ready_orders_invalid_cursor(client, auth_headers, fake_bc, cursor):
    response = client.get(ORDERS, params={"status": "ready", "cursor": cursor}, headers=auth_headers)
    _assert_problem(response, 400)
    assert not fake_bc.calls


def test_list_ready_orders_decimal_balances_and_country_conversion(client, auth_headers, fake_bc):
    first = fake_bc.order(FIRST)
    first.update(shipToCountry=" usa ", shipToContact="Receiving desk", phoneNumber="", email="not an email")
    fake_bc.order(SECOND).update(shipToCountry="GBR", shipToContact="", phoneNumber="", email="")
    for line in fake_bc.lines(FIRST):
        if line["sequence"] == 10000:
            line.update(quantity=Decimal("1.234567890123456789"), shippedQuantity=Decimal("0.1"))
        elif line["sequence"] == 30000:
            line["shippedQuantity"] = line["quantity"]
    response = client.get(ORDERS, params={"status": "ready"}, headers=auth_headers)
    assert response.status_code == 200
    one, two = response.json(parse_float=Decimal)["orders"]
    assert one["shipTo"]["country"] == "US"
    assert two["shipTo"]["country"] == "GB"
    assert one["contact"] == {"name": "Receiving desk", "phone": None, "email": None}
    assert "contact" not in two
    assert len(one["lines"]) == 1
    assert one["lines"][0]["quantity"] == Decimal("1.134567890123456789")
    assert not fake_bc.writes()


def test_list_ready_orders_paging_after_acknowledgement_with_tied_dates(client, auth_headers, fake_bc):
    # Put an ineligible header between two ready orders on the same date.
    middle = fake_bc.order("S-ORD101005")
    middle.update(externalDocumentNumber="", orderDate="2026-12-01")
    for line in fake_bc.lines("S-ORD101005"):
        line["shippedQuantity"] = line["quantity"]
    fake_bc.order(SECOND)["orderDate"] = "2026-12-01"
    params = {"status": "ready", "limit": 1}
    first_page = client.get(ORDERS, params=params, headers=auth_headers)
    assert first_page.status_code == 200
    first = first_page.json()
    assert [order["orderNumber"] for order in first["orders"]] == [FIRST]
    cursor = first["nextCursor"]
    assert isinstance(cursor, str) and 0 < len(cursor) <= 512 and "://" not in cursor

    # Model the acknowledgement's effect without depending on a POST package.
    fake_bc.order(FIRST)["externalDocumentNumber"] = "FAB-2026-000002"
    response = client.get(ORDERS, params={**params, "cursor": cursor}, headers=auth_headers)
    assert response.status_code == 200
    last = response.json()
    assert [order["orderNumber"] for order in last["orders"]] == [SECOND]
    assert last["nextCursor"] is None
    assert not fake_bc.writes()


def test_list_ready_orders_empty_when_no_eligible_lines(client, auth_headers, fake_bc):
    for number in (FIRST, SECOND):
        for line in fake_bc.lines(number):
            if line["lineType"] == "Item":
                line["shippedQuantity"] = line["quantity"]
    response = client.get(ORDERS, params={"status": "ready", "limit": 100}, headers=auth_headers)
    assert response.status_code == 200
    assert response.json() == {"orders": [], "nextCursor": None}
    assert not fake_bc.writes()


@pytest.mark.parametrize("changes", [
    {"shipToCountry": "ZZ"},
    {"shipToCountry": ""},
    {"shipToAddressLine1": "Fictional address " * 10},
    {"number": "S-ORD-IDENTIFIER-TOO-LONG"},
    {"orderDate": "0001-01-01"},
])
def test_list_ready_orders_invalid_source_data_is_not_published(client, auth_headers, fake_bc, changes):
    record = fake_bc.order(FIRST)
    record.update(changes)
    response = client.get(ORDERS, params={"status": "ready"}, headers=auth_headers)
    _assert_problem(response, 502)
    assert "Fictional address" not in response.text
    assert "S-ORD-IDENTIFIER-TOO-LONG" not in response.text
    assert record["customerName"] not in response.text
    assert "orders" not in response.json()
    assert not fake_bc.writes()


def test_list_ready_orders_business_central_unavailable(client, auth_headers, fake_bc):
    fake_bc.fail_with(503)
    response = client.get(ORDERS, params={"status": "ready"}, headers=auth_headers)
    _assert_problem(response, 503)
    assert fake_bc.attempts == 4
    assert not fake_bc.writes()
