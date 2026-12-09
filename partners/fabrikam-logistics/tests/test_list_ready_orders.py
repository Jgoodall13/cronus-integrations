"""GET certification and contract tests (testing-standards.md#required-tests)."""

from decimal import Decimal

import pytest

from app.settings import API_KEY_HEADER, BASE_PATH

ORDERS = f"{BASE_PATH}/orders"
READY = {"status": "ready"}


def _get(client, auth_headers, **query):
    return client.get(ORDERS, params={**READY, **query}, headers=auth_headers)


def _problem(response, status):
    assert response.status_code == status
    assert response.headers["content-type"].split(";")[0] == "application/problem+json"
    error = response.json()
    assert error["status"] == status
    assert isinstance(error["type"], str) and error["type"]
    assert isinstance(error["title"], str) and error["title"]
    return error


def _item(**changes):
    return {
        "lineType": "Item", "sequence": 10000, "lineObjectNumber": "1896-S",
        "description": "Fictional desk", "quantity": 2, "shippedQuantity": 0,
        "unitOfMeasureCode": "PCS", **changes,
    }


def _numbers(page):
    return [order["orderNumber"] for order in page["orders"]]


def test_list_ready_orders_cert_01(client, fake_bc, auth_headers):
    response = _get(client, auth_headers, futureOption="ignored")
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "application/json"
    page = response.json()
    assert _numbers(page) == ["S-ORD101001", "S-ORD101010"]
    assert page["nextCursor"] is None
    first, second = page["orders"]
    assert first["orderDate"] == "2026-12-01"
    assert first["requestedDeliveryDate"] == "2026-12-15"
    assert first["serviceLevel"] == second["serviceLevel"] == "STANDARD"
    assert first["allowPartialShipment"] is True
    assert second["allowPartialShipment"] is False
    assert second["requestedDeliveryDate"] is None
    assert first["customer"] == {"number": "10000", "name": "Adatum Corporation"}
    assert first["shipTo"]["country"] == "US"
    assert [(line["lineNumber"], line["sku"], line["quantity"], line["unitOfMeasure"])
            for line in first["lines"]] == [(10000, "1896-S", 2, "PCS"), (30000, "1900-S", 6, "PCS")]
    assert all(line["sku"] and line["quantity"] > 0 for order in page["orders"] for line in order["lines"])
    assert [(call.method, call.entity) for call in fake_bc.calls] == [
        ("list", "salesOrders"), ("list", "salesOrderLines"), ("list", "salesOrderLines"),
    ]
    assert fake_bc.calls[0].args["where"] == {"status": "Open", "externalDocumentNumber": ""}
    assert not fake_bc.writes()


@pytest.mark.parametrize("headers", [{}, {API_KEY_HEADER: "wrong-fictional-key"}])
def test_list_ready_orders_cert_06_authentication_precedes_validation(client, fake_bc, headers):
    valid_query = client.get(ORDERS, params=READY, headers=headers)
    malformed_query = client.get(ORDERS, params={"limit": "no"}, headers=headers)
    for response in (valid_query, malformed_query):
        assert "wrong-fictional-key" not in response.text
        _problem(response, 401)
    assert not fake_bc.calls


@pytest.mark.parametrize("query", [
    {}, {"status": ""}, {"status": "Open"}, {"status": "Ready"},
    {**READY, "limit": "0"}, {**READY, "limit": "101"}, {**READY, "limit": "-1"},
    {**READY, "limit": "1.0"}, {**READY, "limit": "1e1"}, {**READY, "limit": ""},
    {**READY, "cursor": ""}, {**READY, "cursor": "abcde"}, {**READY, "cursor": "YQ"},
    {**READY, "cursor": "https://example.invalid/salesOrders"}, {**READY, "cursor": "A" * 513},
    [("status", "ready"), ("status", "ready")],
])
def test_list_ready_orders_invalid_query(client, fake_bc, auth_headers, query):
    _problem(client.get(ORDERS, params=query, headers=auth_headers), 400)
    assert not fake_bc.calls


def test_list_ready_orders_ties_filtering_and_full_last_page(client, fake_bc, auth_headers):
    # Insert the later tie first, and place an ineligible order after the final page.
    fake_bc.add_order("S-ORD101004", order_date="2026-12-01", lines=[_item()])
    fake_bc.add_order("S-ORD101002", order_date="2026-12-01", lines=[_item(shippedQuantity=2)])
    fake_bc.add_order("S-ORD101003", order_date="2026-12-01", lines=[_item()])
    fake_bc.add_order("S-ORD101030", order_date="2026-12-06", lines=[_item(lineType="Resource")])
    first = _get(client, auth_headers, limit=2)
    assert first.status_code == 200
    assert _numbers(first.json()) == ["S-ORD101001", "S-ORD101003"]
    token = first.json()["nextCursor"]
    assert isinstance(token, str) and 0 < len(token) <= 512
    second = _get(client, auth_headers, limit=2, cursor=token)
    assert second.status_code == 200
    assert _numbers(second.json()) == ["S-ORD101004", "S-ORD101010"]
    assert second.json()["nextCursor"] is None
    assert not fake_bc.writes()


def test_list_ready_orders_rescans_mutable_ready_set(client, fake_bc, auth_headers):
    first = _get(client, auth_headers, limit=1)
    assert first.status_code == 200
    assert _numbers(first.json()) == ["S-ORD101001"]
    token = first.json()["nextCursor"]
    assert token
    fake_bc.order("S-ORD101001")["externalDocumentNumber"] = "FAB-2026-004201"
    fake_bc.order("S-ORD101010")["externalDocumentNumber"] = "FAB-2026-004210"
    fake_bc.add_order("S-ORD100999", order_date="2026-11-30", lines=[_item()])
    fake_bc.add_order("S-ORD101011", order_date="2026-12-04", lines=[_item()])
    resumed = _get(client, auth_headers, limit=1, cursor=token)
    assert resumed.status_code == 200
    assert _numbers(resumed.json()) == ["S-ORD101011"]
    assert resumed.json()["nextCursor"] is None
    fresh = _get(client, auth_headers, limit=100)
    assert fresh.status_code == 200
    assert _numbers(fresh.json()) == ["S-ORD100999", "S-ORD101011"]
    assert all(call.args["where"] == {"status": "Open", "externalDocumentNumber": ""}
               for call in fake_bc.calls if call.entity == "salesOrders")
    assert not fake_bc.writes()


def test_list_ready_orders_empty(client, fake_bc, auth_headers):
    fake_bc.order("S-ORD101001")["status"] = "Draft"
    fake_bc.order("S-ORD101010")["externalDocumentNumber"] = "FAB-2026-004210"
    response = _get(client, auth_headers)
    assert response.status_code == 200
    assert response.json() == {"orders": [], "nextCursor": None}
    assert [call.entity for call in fake_bc.calls] == ["salesOrders"]
    assert not fake_bc.writes()


def test_list_ready_orders_output_conversion(client, fake_bc, auth_headers):
    fake_bc.order("S-ORD101001").update(
        fullyShipped=True, shipToCountry="us", shipToAddressLine2="", shipToState="",
        shipToContact="Receiving desk", phoneNumber="", email="receiving@adatum.example",
    )
    fake_bc.order("S-ORD101010").update(shipToContact="", phoneNumber="", email="")
    quantity_line = next(row for row in fake_bc.lines("S-ORD101001") if row["sequence"] == 10000)
    quantity_line.update(quantity=0.3, shippedQuantity=0.2, description="")
    response = _get(client, auth_headers)
    assert response.status_code == 200
    first, second = response.json(parse_float=Decimal)["orders"]
    assert first["lines"][0]["quantity"] == Decimal("0.1")
    assert first["lines"][0]["description"] is None
    assert first["shipTo"]["addressLine2"] is None
    assert first["shipTo"]["state"] is None
    assert first["shipTo"]["country"] == "US"
    assert first["contact"] == {"name": "Receiving desk", "phone": None, "email": "receiving@adatum.example"}
    assert "contact" not in second
    assert not fake_bc.writes()


@pytest.mark.parametrize(("field", "value"), [
    ("shipToAddressLine1", "Fictional address " * 20), ("shipToCountry", "ZZ"),
    ("shipToCountry", "USA"), ("number", "incompatible/order"),
    ("partialShipping", "false"), ("orderDate", "2026-02-30"),
    ("requestedDeliveryDate", "20261215"), ("email", "fictional.invalid-email"),
])
def test_list_ready_orders_invalid_erp_header_is_sanitized(client, fake_bc, auth_headers, field, value):
    fake_bc.order("S-ORD101001")[field] = value
    error = _problem(_get(client, auth_headers), 502)
    assert error["detail"] == "Business Central returned invalid ready-order data."
    assert not fake_bc.writes()


@pytest.mark.parametrize(("field", "value"), [
    ("lineObjectNumber", "X" * 21), ("unitOfMeasureCode", "X" * 11),
    ("sequence", "10000"), ("quantity", "2"),
])
def test_list_ready_orders_invalid_erp_line_is_sanitized(client, fake_bc, auth_headers, field, value):
    line = next(row for row in fake_bc.lines("S-ORD101001") if row["sequence"] == 10000)
    line[field] = value
    error = _problem(_get(client, auth_headers), 502)
    assert error["detail"] == "Business Central returned invalid ready-order data."
    assert not fake_bc.writes()


def test_list_ready_orders_business_central_unavailable(client, fake_bc, auth_headers):
    fake_bc.fail_with(503)
    _problem(_get(client, auth_headers), 503)
    assert fake_bc.attempts == 4
    assert not fake_bc.writes()
