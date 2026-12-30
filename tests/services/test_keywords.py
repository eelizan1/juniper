"""STOP, START, HELP and a bare "cancel", as texted in the simulator."""

import pytest
from sqlalchemy import select

from juniper.agents import base
from juniper.config import get_secrets, get_settings
from juniper.models import Conversation, Message
from juniper.models import database as db
from juniper.services import actions, conversations, keywords, router
from tests.conftest import PHONE


@pytest.fixture
def agent(monkeypatch):
    """The customer agent answers "agent reply"; returns the texts it was asked to answer."""
    asked = []

    def run(system, history, tools):
        asked.append(history[-1]["content"])
        return base.AgentReply(text="agent reply")

    monkeypatch.setattr("juniper.agents.customer.run_agent", run)
    with db.session_scope() as s:
        customer = keywords.orders.get_or_create_customer(s, PHONE)
        keywords.orders.update_customer_details(s, customer, "test", name="Ana Lee", email="ana@example.com")
        conversations.record_inbound(s, PHONE, "hi")  # not their first text, so no opt-in notice
    return asked


def texts_to(phone):
    with db.session_scope() as s:
        conv = s.scalar(select(Conversation).where(Conversation.phone == phone))
        rows = s.scalars(select(Message).where(Message.conversation_id == conv.id).order_by(Message.sent_at)).all()
        return [m.body for m in rows if m.direction.value == "outbound"]


def propose(kind):
    with db.session_scope() as s:
        conv = conversations.get_or_create_conversation(s, PHONE)
        actions.propose(s, conv, kind, {}, "summary")


def pending():
    with db.session_scope() as s:
        return conversations.get_conversation(s, PHONE).pending_action


def test_keywords_are_whole_texts_only():
    assert keywords.carrier_keyword(" stop ") == "STOP"
    assert keywords.carrier_keyword("Help!") == "HELP"
    for body in ("please stop by tomorrow", "yes", "cancel", "help me order"):
        assert keywords.carrier_keyword(body) is None


@pytest.mark.parametrize(("body", "kind"), [("HELP", "help"), ("info", "help"), ("Stop", "stop"), ("start", "start")])
def test_simulator_shows_the_twilio_reply(fresh_db, agent, body, kind):
    reply = router.handle_inbound(PHONE, body)
    assert reply and reply == get_settings().twilio_replies[kind]
    assert agent == []


def test_opting_out_in_the_simulator_tells_the_baker(fresh_db, agent):
    router.handle_inbound(PHONE, "STOP")
    assert "Ana Lee" in texts_to(get_secrets().baker_phone)[-1]
    assert "opted out" in texts_to(get_secrets().baker_phone)[-1]


@pytest.mark.parametrize("body", ["cancel", "CANCEL", " Cancel. "])
def test_cancel_alone_asks_what_to_cancel(fresh_db, agent, body):
    assert router.handle_inbound(PHONE, body) == keywords.CANCEL_QUESTION
    assert agent == []


def test_cancel_with_more_words_goes_to_the_agent(fresh_db, agent):
    assert router.handle_inbound(PHONE, "cancel my order") == "agent reply"


def test_answering_order_goes_to_the_agent(fresh_db, agent):
    router.handle_inbound(PHONE, "cancel")
    assert router.handle_inbound(PHONE, "ORDER") == "agent reply"


@pytest.mark.parametrize("body", ["the texts", "stop them please", "Stop texting me"])
def test_answering_texts_says_to_reply_stop(fresh_db, agent, body):
    router.handle_inbound(PHONE, "cancel")
    assert router.handle_inbound(PHONE, body) == keywords.HOW_TO_STOP


def test_asking_to_stop_texts_at_any_time_says_to_reply_stop(fresh_db, agent):
    assert router.handle_inbound(PHONE, "please stop sending me these messages") == keywords.HOW_TO_STOP
    assert router.handle_inbound(PHONE, "can I stop by at 3 and text you?") == "agent reply"
    assert router.handle_inbound(PHONE, "do you text when it's ready?") == "agent reply"


def test_cancel_drops_a_waiting_proposal_so_yes_cannot_place_it(fresh_db, agent):
    propose("place_order")
    assert router.handle_inbound(PHONE, "cancel") == keywords.CANCEL_QUESTION
    assert pending() is None


def test_cancel_while_cancelling_an_order_stays_with_the_agent(fresh_db, agent):
    propose("cancel_order")
    assert router.handle_inbound(PHONE, "cancel") == "agent reply"
    assert pending() is not None
