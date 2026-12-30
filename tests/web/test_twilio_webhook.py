"""The Twilio inbound webhook: signatures, retries, routing and carrier keywords."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from twilio.request_validator import RequestValidator

from juniper.config import get_secrets
from juniper.models import Conversation, ConversationRole, Message
from juniper.models import database as db
from juniper.services import keywords, messaging, router
from juniper.web import app as web

TOKEN = "test-auth-token"
BASE_URL = "https://juniper.example.ngrok.app"
URL = BASE_URL + web.WEBHOOK_PATH
CUSTOMER = "+15557770002"
JUNIPER_NUMBER = "+15550009999"


class RecordingSms:
    def __init__(self):
        self.sent = []

    def deliver(self, to_phone, body):
        self.sent.append((to_phone, body))


@pytest.fixture
def sms():
    recorder = RecordingSms()
    messaging.set_transports(sms=recorder)
    return recorder


@pytest.fixture
def client(fresh_db):
    secrets = replace(
        get_secrets(),
        twilio_sms_enabled=True,
        twilio_auth_token=TOKEN,
        twilio_phone_number=JUNIPER_NUMBER,
        public_base_url=BASE_URL,
        resend_email_enabled=False,
    )
    return TestClient(web.create_app(secrets))


@pytest.fixture
def agents(monkeypatch):
    """Replace both agents with canned replies and record which one answered."""
    calls = []

    def fake(name):
        def respond(session, conv):
            calls.append((name, conv.phone))
            return SimpleNamespace(text=f"{name} reply", tools_used=[])

        return SimpleNamespace(respond=respond)

    monkeypatch.setattr(router, "baker_agent", fake("baker"))
    monkeypatch.setattr(router, "customer_agent", fake("customer"))
    return calls


def form(body, sid="SM0001", from_=CUSTOMER):
    return {"MessageSid": sid, "From": from_, "To": JUNIPER_NUMBER, "Body": body, "NumMedia": "0"}


def post(client, params, token=TOKEN, url=URL):
    signature = RequestValidator(token).compute_signature(url, params)
    return client.post(web.WEBHOOK_PATH, data=params, headers={"X-Twilio-Signature": signature})


def test_valid_signature_is_accepted_with_empty_twiml(client, agents, sms):
    response = post(client, form("Do you have bread Wednesday?"))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    assert "<Response/>" in response.text
    assert agents == [("customer", CUSTOMER)]
    assert sms.sent == [(CUSTOMER, router.with_opt_in_notice("customer reply"))]


def test_bad_signature_is_rejected(client, agents, sms):
    response = post(client, form("hello"), token="wrong-token")
    assert response.status_code == 403
    assert agents == []
    assert sms.sent == []


def test_missing_signature_is_rejected(client, agents):
    response = client.post(web.WEBHOOK_PATH, data=form("hello"))
    assert response.status_code == 403
    assert agents == []


def test_signature_is_checked_against_public_url(client, agents):
    # Signed for the local address rather than PUBLIC_BASE_URL: not what Twilio would sign.
    response = post(client, form("hello"), url="http://testserver" + web.WEBHOOK_PATH)
    assert response.status_code == 403


def test_repeated_message_sid_is_answered_once(client, agents, sms):
    assert post(client, form("hello", sid="SM42")).status_code == 200
    assert post(client, form("hello", sid="SM42")).status_code == 200
    assert agents == [("customer", CUSTOMER)]
    with db.session_scope() as session:
        inbound = session.scalars(select(Message).where(Message.direction == "inbound")).all()
        assert len(inbound) == 1


def test_baker_number_goes_to_baker_agent(client, agents, sms):
    baker = get_secrets().baker_phone
    post(client, form("How many loaves this week?", sid="SM1", from_=baker))
    post(client, form("Hi there", sid="SM2", from_=CUSTOMER))
    assert agents == [("baker", baker), ("customer", CUSTOMER)]
    with db.session_scope() as session:
        roles = {c.phone: c.role for c in session.scalars(select(Conversation))}
    assert roles == {baker: ConversationRole.baker, CUSTOMER: ConversationRole.customer}


def test_stop_is_left_to_twilio_and_baker_is_told(client, agents, sms):
    response = post(client, form("STOP"))
    assert response.status_code == 200
    assert agents == []
    baker = get_secrets().baker_phone
    assert [to for to, _ in sms.sent] == [baker]
    assert "opted out" in sms.sent[0][1]
    with db.session_scope() as session:
        bodies = [m.body for m in session.scalars(select(Message).where(Message.direction == "inbound"))]
    assert bodies == ["STOP"]


def test_help_gets_no_agent_reply(client, agents, sms):
    post(client, form("help"))
    assert agents == []
    assert sms.sent == []


def test_yes_still_reaches_the_agent(client, agents, sms):
    # YES confirms orders, so it is not treated as a carrier keyword.
    post(client, form("yes"))
    assert agents == [("customer", CUSTOMER)]


def test_cancel_alone_is_asked_about_not_treated_as_an_opt_out(client, agents, sms):
    post(client, form("Cancel"))
    assert agents == []
    assert sms.sent == [(CUSTOMER, router.with_opt_in_notice(keywords.CANCEL_QUESTION))]


def test_healthz(client):
    assert client.get("/healthz").json() == {"status": "ok", "sms": "twilio", "email": "outbox"}
