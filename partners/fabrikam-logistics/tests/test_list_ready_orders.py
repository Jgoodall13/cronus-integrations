"""Ready-order certification and fake-only tests (testing-standards.md#required-tests)."""

import asyncio

import pytest

import app.routes.list_ready_orders as route_module
from app.settings import API_KEY_HEADER, BASE_PATH

ORDERS = f"{BASE_PATH}/orders"
FIRST = "S-ORD101001"
SECOND = "S-ORD101010"


def _assert_problem(response, status):
    assert response.status_code == status
    assert response.headers["content-type"].split(";")[0] == "application/problem+json"
    problem = response.json()
    assert isinstance(problem["type"], str)
    assert isinstance(problem["title"], str)
    assert problem["status"] == status


def _numbers(page):
    return [order["orderNumber"] for order in page["orders"]]


def test_list_ready_orders_cert_01(client, fake_bc, auth_headers):
    response = client.get(ORDERS, params={"status": "ready"}, headers=auth_headers)
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "application/json"
    page = response.json()
    assert _numbers(page) == [FIRST, SECOND]
    assert page["nextCursor"] is None
    first, second = page["orders"]
    assert first["customer"]["number"] == "10000"
    assert first["shipTo"]["country"] == "US"
    assert first["orderDate"] == "2026-12-01"
    assert first["requestedDeliveryDate"] == "2026-12-15"
    assert first["serviceLevel"] == "STANDARD"
    assert first["allowPartialShipment"] is True
    assert second["allowPartialShipment"] is False
    assert [(line["lineNumber"], line["sku"], line["quantity"]) for line in first["lines"]] == [
        (10000, "1896-S", 2), (30000, "1900-S", 6)
    ]
    assert all(line["sku"] and line["quantity"] > 0 and line["unitOfMeasure"] == "PCS"
               for order in page["orders"] for line in order["lines"])
    assert [(call.method, call.entity) for call in fake_bc.calls] == [
        ("list", "salesOrders"), ("list", "salesOrderLines"), ("list", "salesOrderLines")
    ]
    assert fake_bc.calls[0].args["where"] == {"status": "Open", "externalDocumentNumber": ""}
    assert fake_bc.writes() == []


@pytest.mark.parametrize("headers", [{}, {API_KEY_HEADER: "wrong-test-key"}])
def test_list_ready_orders_cert_06_auth_before_validation(client, fake_bc, headers):
    for params in ({"status": "ready"}, {"limit": "invalid"}):
        response = client.get(ORDERS, params=params, headers=headers)
        _assert_problem(response, 401)
        assert "wrong-test-key" not in response.text
    assert fake_bc.calls == []


@pytest.mark.parametrize("query", [
    "", "?status=", "?status=Open", "?status=ready&status=ready",
    "?status=ready&limit=", "?status=ready&limit=0", "?status=ready&limit=101",
    "?status=ready&limit=1.0", "?status=ready&limit=abc", "?status=ready&limit=1&limit=2",
    "?status=ready&cursor=", "?status=ready&cursor=abc", "?status=ready&cursor=%ZZ",
    "?status=ready&cursor=" + "a" * 513,
])
def test_list_ready_orders_invalid_query(client, fake_bc, auth_headers, query):
    _assert_problem(client.get(ORDERS + query, headers=auth_headers), 400)
    assert fake_bc.calls == []


def test_list_ready_orders_stable_tie_after_acknowledgement(client, fake_bc, auth_headers):
    fake_bc.order(SECOND)["orderDate"] = fake_bc.order(FIRST)["orderDate"]
    expected = sorted([FIRST, SECOND], key=lambda number: fake_bc.order(number)["id"].lower())
    params = {"status": "ready", "limit": 1}
    first = client.get(ORDERS, params=params, headers=auth_headers)
    assert first.status_code == 200
    assert _numbers(first.json()) == expected[:1]
    token = first.json()["nextCursor"]
    assert isinstance(token, str) and 0 < len(token) <= 512
    replay = client.get(ORDERS, params=params, headers=auth_headers)
    assert replay.json() == first.json()

    # Simulate an acknowledgement between requests without invoking another route.
    fake_bc.order(expected[0])["externalDocumentNumber"] = "FAB-2026-000002"
    final = client.get(ORDERS, params={**params, "cursor": token}, headers=auth_headers)
    assert final.status_code == 200
    assert _numbers(final.json()) == expected[1:]
    assert final.json()["nextCursor"] is None
    assert fake_bc.writes() == []


def test_list_ready_orders_skips_headers_and_checks_lookahead(client, fake_bc, auth_headers):
    fake_bc.add_order("S-ORD101030", order_date="2026-11-30", lines=[{
        "sequence": 10000, "lineType": "Item", "lineObjectNumber": "1896-S",
        "quantity": 1, "shippedQuantity": 2, "unitOfMeasureCode": "PCS",
    }])
    fake_bc.add_order("S-ORD101031", order_date="2026-12-06", lines=[])
    fake_bc.order(FIRST)["fullyShipped"] = True
    for line in fake_bc.lines(SECOND):
        line["shippedQuantity"] = line["quantity"]
    response = client.get(ORDERS, params={"status": "ready", "limit": 1}, headers=auth_headers)
    assert response.status_code == 200
    assert _numbers(response.json()) == [FIRST]
    assert response.json()["nextCursor"] is None
    assert sum(call.entity == "salesOrderLines" for call in fake_bc.calls) == 4
    assert fake_bc.writes() == []


def test_list_ready_orders_empty_continuation(client, fake_bc, auth_headers):
    params = {"status": "ready", "limit": 1}
    first = client.get(ORDERS, params=params, headers=auth_headers)
    assert first.status_code == 200
    assert first.json()["nextCursor"]
    fake_bc.order(SECOND)["externalDocumentNumber"] = "FAB-2026-000002"
    empty = client.get(ORDERS, params={**params, "cursor": first.json()["nextCursor"]}, headers=auth_headers)
    assert empty.status_code == 200
    assert empty.json() == {"orders": [], "nextCursor": None}
    assert fake_bc.writes() == []


def test_list_ready_orders_blank_requested_date_and_optional_contact(client, fake_bc, auth_headers):
    fake_bc.order(SECOND).update(shipToContact="", phoneNumber="", email="not-an-email")
    response = client.get(ORDERS, params={"status": "ready", "limit": 100}, headers=auth_headers)
    assert response.status_code == 200
    second = response.json()["orders"][1]
    assert second["requestedDeliveryDate"] is None
    assert "contact" not in second
    assert fake_bc.writes() == []


@pytest.mark.parametrize(("field", "value"), [
    ("number", "not-a-valid-order-number"), ("orderDate", "0001-01-01"),
    ("requestedDeliveryDate", "2026-02-30"), ("shipToCity", "X" * 31),
    ("shipToCountry", "ZZ"), ("lineObjectNumber", "S" * 21), ("unitOfMeasureCode", "U" * 11),
])
def test_list_ready_orders_invalid_outbound_data(client, fake_bc, auth_headers, field, value):
    record = fake_bc.lines(FIRST)[0] if field in {"lineObjectNumber", "unitOfMeasureCode"} else fake_bc.order(FIRST)
    record[field] = value
    response = client.get(ORDERS, params={"status": "ready"}, headers=auth_headers)
    _assert_problem(response, 502)
    assert value not in response.text
    assert fake_bc.writes() == []


def test_list_ready_orders_retry_exhaustion(client, fake_bc, auth_headers):
    fake_bc.fail_with(503)
    _assert_problem(client.get(ORDERS, params={"status": "ready"}, headers=auth_headers), 503)
    assert fake_bc.attempts == 4
    assert fake_bc.writes() == []


def test_list_ready_orders_page_timeout(client, fake_bc, auth_headers, monkeypatch):
    original_list = fake_bc.list

    async def slow_child_read(entity, **kwargs):
        result = await original_list(entity, **kwargs)
        if entity == "salesOrderLines":
            await asyncio.sleep(2)
        return result

    monkeypatch.setattr(fake_bc, "list", slow_child_read)
    monkeypatch.setattr(route_module, "_WORK_BUDGET_SECONDS", 0.05)
    _assert_problem(client.get(ORDERS, params={"status": "ready"}, headers=auth_headers), 503)
    assert fake_bc.writes() == []
