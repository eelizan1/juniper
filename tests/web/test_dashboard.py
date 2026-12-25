"""The dashboard API: sign-in, what it returns, order buttons and the test tools."""

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from juniper.config import get_secrets
from juniper.models import Customer, Message, Order
from juniper.models import database as db
from juniper.services import availability, conversations, orders, router
from juniper.web import app as web
from juniper.web import auth
from tests.conftest import PHONE, local

PASSWORD = "a-long-test-password"
BAKER_PHONE = "+15550000001"
HEADERS = {auth.APP_HEADER: "1"}


def make_client(**changes) -> TestClient:
    values = {
        "app_password": PASSWORD,
        "baker_phone": BAKER_PHONE,
        "database_url": "sqlite://",
        "twilio_sms_enabled": False,
        "dashboard_enabled": True,
        "test_tools_enabled": True,
        "clear_data_enabled": False,
        **changes,
    }
    return TestClient(web.create_app(replace(get_secrets(), **values)), headers=HEADERS)


@pytest.fixture
def anonymous(fresh_db):
    return make_client()


@pytest.fixture
def client(anonymous):
    assert anonymous.post("/api/login", json={"password": PASSWORD}).status_code == 200
    return anonymous


def place(loaves=2, **kwargs) -> str:
    with db.session_scope() as session:
        customer = orders.get_or_create_customer(session, PHONE)
        orders.update_customer_details(session, customer, "system", name="Ana Baker")
        items = [{"item_key": "white_sandwich", "quantity": loaves}]
        day = local(2026, 12, 16).date()
        return orders.create_order(session, customer, items, day, actor="customer agent", **kwargs).ref


def shown(client, ref) -> dict:
    return next(o for o in client.get("/api/dashboard").json()["orders"] if o["ref"] == ref)


def press(client, ref, action, **body):
    body.setdefault("expected_updated_at", shown(client, ref)["updatedAt"])
    return client.post(f"/api/orders/{ref}/action", json={"action": action, **body})


def texts_to(phone) -> list[str]:
    with db.session_scope() as session:
        conv = conversations.get_conversation(session, phone)
        return [m.body for m in conv.messages] if conv else []


# ---------------------------------------------------------------- sign-in


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/dashboard"),
        ("POST", "/api/orders/J-ABCDEF/action"),
        ("POST", "/api/test/text"),
        ("POST", "/api/test/sample"),
        ("POST", "/api/test/clear"),
    ],
)
def test_everything_needs_sign_in(anonymous, method, path):
    response = anonymous.request(method, path, json={} if method == "POST" else None)
    assert response.status_code == 401
    assert response.json() == {"error": "signed_out"}


def test_wrong_password_and_sign_out(anonymous):
    assert anonymous.post("/api/login", json={"password": "nope"}).json() == {"error": "wrong_password"}
    assert anonymous.get("/api/session").json() == {"signed_in": False, "test_tools": False, "clear_data": False}
    response = anonymous.post("/api/login", json={"password": PASSWORD})
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert anonymous.get("/api/session").json() == {"signed_in": True, "test_tools": True, "clear_data": True}
    anonymous.post("/api/logout")
    assert anonymous.get("/api/dashboard").status_code == 401


def test_forged_and_expired_cookies_are_refused(anonymous, monkeypatch):
    good = auth.make_token(PASSWORD)
    expires, signature = good.split(".")
    for token in ("", "x", "1.é", f"{int(expires) + 1}.{signature}", auth.make_token("another password")):
        assert not auth.token_valid(PASSWORD, token)
    assert auth.token_valid(PASSWORD, good)
    monkeypatch.setattr(auth.time, "time", lambda: int(expires) + 1)
    assert not auth.token_valid(PASSWORD, good)


def test_sign_in_pauses_after_many_wrong_passwords(anonymous):
    for _ in range(auth.MAX_FAILURES):
        assert anonymous.post("/api/login", json={"password": "guess"}).status_code == 401
    assert anonymous.post("/api/login", json={"password": PASSWORD}).status_code == 429


def test_requests_from_other_sites_are_refused(client):
    assert client.get("/api/dashboard", headers={auth.APP_HEADER: ""}).status_code == 403


def test_hosted_app_refuses_a_weak_password_and_marks_the_cookie_secure(fresh_db):
    weak = make_client(database_url="postgresql://db", app_password="juniper")
    assert weak.post("/api/login", json={"password": "juniper"}).status_code == 503
    assert weak.get("/api/dashboard").status_code == 401
    strong = make_client(database_url="postgresql://db")
    assert "secure" in strong.post("/api/login", json={"password": PASSWORD}).headers["set-cookie"].lower()


def test_dashboard_can_be_left_off(fresh_db):
    client = make_client(dashboard_enabled=False)
    assert client.get("/api/session").status_code == 404
    assert client.get("/healthz").status_code == 200


# ---------------------------------------------------------------- reading


def test_dashboard_shows_orders_customers_texts_and_live_hours(client):
    ref = place(notes="Extra crispy")
    with db.session_scope() as session:
        av = availability.set_closed_date(availability.load(session), local(2026, 12, 23).date(), "Holiday")
        availability.save(session, av, "baker")
        conversations.get_or_create_admin_conversation(session)
    data = client.get("/api/dashboard").json()
    order = next(o for o in data["orders"] if o["ref"] == ref)
    assert order["customer_name"] == "Ana Baker"
    assert (order["status"], order["loaves"], order["total"]) == ("CREATED", 2, 24.0)
    assert order["items"][0]["price"] == 12.0
    assert data["customers"][0]["phone"] == PHONE
    assert {t["phone"] for t in data["texts"]} == {PHONE, "baker"}
    assert {c["phone"] for c in data["chats"]} == {PHONE, "baker"}  # no Admin assistant chat
    assert BAKER_PHONE not in str(data)
    assert data["closed_dates"] == [{"date": "2026-12-23", "note": "Holiday"}]
    assert data["bakery"]["weekly_hours"][2] == {"start": "12:00", "end": "17:00"}
    assert data["bakery"]["weekly_hours"][0] is None


# ---------------------------------------------------------------- order buttons


def test_order_goes_from_start_to_paid(client):
    ref = place()
    for action in ("start", "complete", "mark_paid"):
        assert press(client, ref, action).json() == {"ok": True, "customer_texted": False}
    order = shown(client, ref)
    assert (order["status"], order["payment_status"]) == ("COMPLETED", "paid")
    assert press(client, ref, "mark_unpaid").status_code == 200
    assert shown(client, ref)["payment_status"] == "unpaid"


@pytest.mark.parametrize(("action", "status"), [("approve", "CREATED"), ("decline", "CANCELLED")])
def test_answering_a_waiting_order_texts_the_customer(client, action, status):
    ref = place(loaves=11)
    assert shown(client, ref)["status"] == "PENDING_APPROVAL"
    assert press(client, ref, action, note="See you soon").json()["customer_texted"] is True
    assert shown(client, ref)["status"] == status
    assert "See you soon" in texts_to(PHONE)[-1]


def test_cancel_texts_the_customer(client):
    ref = place()
    assert press(client, ref, "cancel").json()["customer_texted"] is True
    assert "cancelled" in texts_to(PHONE)[-1]


def test_change_from_an_old_view_is_refused(client):
    ref = place()
    old = shown(client, ref)["updatedAt"]
    with db.session_scope() as session:
        orders.find_order(session, ref).updated_at = local(2026, 12, 13, 10, 0)
    response = press(client, ref, "cancel", expected_updated_at=old)
    assert response.status_code == 409
    assert "has changed" in response.json()["message"]
    assert shown(client, ref)["status"] == "CREATED"


def test_rules_still_apply(client):
    ref = place()
    response = press(client, ref, "complete")
    assert (response.status_code, response.json()["error"]) == (409, "refused")
    assert press(client, ref, "delete").status_code == 400


# ---------------------------------------------------------------- test tools


@pytest.fixture
def agents(monkeypatch):
    calls = []

    def fake(name):
        def respond(session, conv):
            calls.append((name, conv.phone))
            return SimpleNamespace(text=f"{name} reply", tools_used=[])

        return SimpleNamespace(respond=respond, only_replied_to_customer=lambda result: False)

    monkeypatch.setattr(router, "baker_agent", fake("baker"))
    monkeypatch.setattr(router, "customer_agent", fake("customer"))
    monkeypatch.setattr(conversations, "get_secrets", lambda: SimpleNamespace(baker_phone=BAKER_PHONE))
    return calls


def test_simulator_reaches_the_right_agent_once(client, agents):
    body = {"id": str(uuid4()), "phone": PHONE, "text": "Hi"}
    assert client.post("/api/test/text", json=body).json() == {"ok": True, "replied": True}
    assert client.post("/api/test/text", json=body).json() == {"error": "duplicate"}
    client.post("/api/test/text", json={"id": str(uuid4()), "phone": "baker", "text": "Orders?"})
    assert agents == [("customer", PHONE), ("baker", BAKER_PHONE)]
    for phone in ("+442071234567", "5551234567", BAKER_PHONE):
        bad = {"id": str(uuid4()), "phone": phone, "text": "Hi"}
        assert client.post("/api/test/text", json=bad).status_code == 400


def test_sample_data_loads_once_and_clears(client):
    first = client.post("/api/test/sample").json()
    assert first == {"status": "loaded", "customers_added": 3, "orders_added": 5}
    assert client.post("/api/test/sample").json()["status"] == "already_loaded"
    assert client.post("/api/test/clear", json={}).status_code == 400
    assert client.post("/api/test/clear", json={"confirm": "delete everything"}).status_code == 200
    with db.session_scope() as session:
        for table in (Order, Customer, Message):
            assert session.scalar(select(func.count()).select_from(table)) == 0


@pytest.mark.parametrize("changes", [{"twilio_sms_enabled": True}, {"test_tools_enabled": False}])
def test_no_test_tools_with_real_texting_or_when_off(fresh_db, changes):
    client = make_client(**changes)
    client.post("/api/login", json={"password": PASSWORD})
    assert client.get("/api/session").json() == {"signed_in": True, "test_tools": False, "clear_data": False}
    for path in ("/api/test/text", "/api/test/sample", "/api/test/clear"):
        assert client.post(path, json={"confirm": "delete everything"}).status_code == 404


def test_clear_data_can_be_on_by_itself_with_real_texting(fresh_db):
    client = make_client(twilio_sms_enabled=True, clear_data_enabled=True)
    assert client.post("/api/test/clear", json={"confirm": "delete everything"}).status_code == 401
    client.post("/api/login", json={"password": PASSWORD})
    assert client.get("/api/session").json() == {"signed_in": True, "test_tools": False, "clear_data": True}
    place()
    for path in ("/api/test/text", "/api/test/sample"):
        assert client.post(path, json={}).status_code == 404
    assert client.post("/api/test/clear", json={"confirm": "delete everything"}).status_code == 200
    assert client.get("/api/dashboard").json()["orders"] == []
