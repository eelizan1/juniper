"""The record of each text, the problems found, and the alert emails."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from juniper.agents import base
from juniper.agents.base import AgentReply, AgentUnavailable, Tool
from juniper.config import get_secrets, get_settings
from juniper.models import Problem, TextDelivery, Turn
from juniper.models import database as db
from juniper.services import activity, conversations, messaging, monitor, orders, router
from juniper.services.messaging import SendOutcome, TwilioSmsTransport
from juniper.utils import clock
from juniper.web import app as web
from tests.conftest import PHONE, local


class Mailbox:
    def __init__(self):
        self.sent, self.broken = [], False

    def deliver(self, to_address, subject, body):
        if self.broken:
            raise RuntimeError("Resend is down")
        self.sent.append((to_address, subject, body))


class Twilio:
    """A Twilio client that takes every text and reports the status the test sets."""

    def __init__(self):
        self.state, self.count = SimpleNamespace(status="delivered", error_code=None, error_message=None), 0
        self.messages = self

    def create(self, to, from_, body):
        self.count += 1
        return SimpleNamespace(sid=f"SM{self.count}")

    def __call__(self, sid):
        return SimpleNamespace(fetch=lambda: self.state)


@pytest.fixture
def mail(fresh_db, monkeypatch):
    messaging.outcomes.clear()
    box = Mailbox()
    messaging.set_transports(email=box)
    secrets = replace(get_secrets(), resend_email_enabled=True, alert_email="ops@example.com")
    monkeypatch.setattr(monitor, "get_secrets", lambda: secrets)
    return box


@pytest.fixture
def twilio(mail):
    client = Twilio()
    messaging.set_transports(sms=TwilioSmsTransport("AC", "token", "+15550009999", client=client))
    return client


def agent(monkeypatch, respond):
    monkeypatch.setattr(router, "customer_agent", SimpleNamespace(respond=respond))


def rows(model):
    with db.session_scope() as session:
        return session.scalars(select(model)).all()


def later(**delta):
    clock.set_now(clock.now() + timedelta(**delta))


def response(stop="end_turn", content=(), model="claude-sonnet-5-5", tokens=(1000, 100), iterations=None):
    usage = SimpleNamespace(
        input_tokens=tokens[0],
        output_tokens=tokens[1],
        cache_read_input_tokens=0,
        cache_creation_input_tokens=None,
        iterations=iterations,
        model=model,
    )
    return SimpleNamespace(stop_reason=stop, content=list(content), model=model, usage=usage)


def model_answers(monkeypatch, *answers):
    queue = list(answers)
    create = lambda **_: queue.pop(0)  # noqa: E731
    fake = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    monkeypatch.setattr(base, "client", lambda: fake)


def test_a_turn_keeps_the_steps_reply_and_cost(fresh_db, monkeypatch):
    use = SimpleNamespace(type="tool_use", id="1", name="get_menu", input={"day": "Wed"})
    text = SimpleNamespace(type="text", text="We have white loaves.")
    model_answers(monkeypatch, response("tool_use", [use]), response(content=[text]))
    tool = Tool("get_menu", "", {}, lambda day: {"menu": day})
    agent(monkeypatch, lambda session, conv: base.run_agent("", [], [tool]))
    reply = router.handle_inbound(PHONE, "what do you have?")

    [turn] = rows(Turn)
    assert (turn.status, turn.body, turn.reply) == ("answered", "what do you have?", reply)
    assert [s["kind"] for s in turn.steps] == ["model", "tool", "model"]
    assert turn.steps[1]["call"] == "get_menu(day='Wed')"
    assert (turn.input_tokens, turn.output_tokens) == (2000, 200)
    assert float(turn.cost) == pytest.approx(2000 * 2e-6 + 200 * 10e-6)
    assert len(turn.message_ids) == 1
    assert rows(Problem) == []


def test_a_fallback_answer_is_priced_per_attempt(fresh_db, monkeypatch):
    first = response(tokens=(1000, 0)).usage
    second = response(tokens=(1000, 100), model="claude-sonnet-5").usage
    answer = response(content=[SimpleNamespace(type="text", text="Hi")], iterations=[first, second])
    model_answers(monkeypatch, answer)
    agent(monkeypatch, lambda session, conv: base.run_agent("", [], []))
    router.handle_inbound(PHONE, "hi")
    [turn] = rows(Turn)
    assert float(turn.cost) == pytest.approx(2000 * 2e-6 + 100 * 10e-6)


def test_an_unknown_model_has_tokens_but_no_cost(fresh_db, monkeypatch):
    model_answers(monkeypatch, response(content=[SimpleNamespace(type="text", text="Hi")], model="claude-next"))
    agent(monkeypatch, lambda session, conv: base.run_agent("", [], []))
    router.handle_inbound(PHONE, "hi")
    [turn] = rows(Turn)
    assert (turn.cost, turn.input_tokens) == (None, 1000)


def test_ai_failure_is_a_problem(fresh_db, monkeypatch):
    def broken(session, conv):
        raise AgentUnavailable("Claude API error: overloaded")

    agent(monkeypatch, broken)
    router.handle_inbound(PHONE, "2 loaves please")
    [turn], [problem] = rows(Turn), rows(Problem)
    assert turn.status == "failed"
    assert (problem.kind, problem.phone) == ("ai", PHONE)
    assert "overloaded" in problem.detail
    assert "2 loaves" not in problem.summary + problem.detail


def test_database_errors_do_not_leak_the_text(fresh_db):
    error = RuntimeError("(psycopg.Error) broke\n[parameters: ('2 loaves please',)]")
    assert activity.describe(error) == "RuntimeError: (psycopg.Error) broke"


def test_an_agent_with_nothing_to_say_is_a_problem(fresh_db, monkeypatch):
    agent(monkeypatch, lambda session, conv: AgentReply(""))
    router.handle_inbound(PHONE, "hello?")
    assert [t.status for t in rows(Turn)] == ["unanswered"]
    assert [p.kind for p in rows(Problem)] == ["unanswered"]


def test_an_automatic_order_text_counts_as_the_answer(fresh_db, monkeypatch):
    def respond(session, conv):
        conversations.send_text(session, PHONE, "Order confirmed", author="system")
        return AgentReply("")

    agent(monkeypatch, respond)
    router.handle_inbound(PHONE, "yes")
    assert [t.status for t in rows(Turn)] == ["answered"]
    assert rows(Problem) == []


def test_a_crash_before_any_reply_is_a_problem(fresh_db, monkeypatch):
    monkeypatch.setattr(router, "_handle_inbound", lambda *a: 1 / 0)
    web.process_inbound(PHONE, "hi")
    assert [t.status for t in rows(Turn)] == ["unanswered"]
    assert "ZeroDivisionError" in rows(Problem)[0].detail


def test_failing_to_keep_the_record_does_not_stop_the_reply(fresh_db, monkeypatch):
    def broken(*args):
        raise RuntimeError("no turns table")

    monkeypatch.setattr(activity, "start", broken)
    agent(monkeypatch, lambda session, conv: AgentReply("Hi!"))
    assert router.handle_inbound(PHONE, "hi").startswith("Hi!")


def test_a_text_lost_in_a_restart_is_found(mail):
    with db.session_scope() as session:
        activity.start(session, PHONE, "2 loaves please")
    watcher = monitor.Monitor()
    later(minutes=2)
    watcher.check()
    assert mail.sent == []
    later(minutes=2)
    watcher.check()
    watcher.check()
    assert rows(Turn)[0].status == "unanswered"
    [(to, subject, body)] = mail.sent
    assert to == "ops@example.com"
    assert PHONE in subject
    assert "2 loaves" not in subject + body


def test_a_text_that_does_not_arrive_is_reported(twilio, mail):
    with db.session_scope() as session:
        message = conversations.send_text(session, PHONE, "Order confirmed", author="system")
    twilio.state = SimpleNamespace(status="undelivered", error_code=30006, error_message=None)
    monitor.Monitor().check()
    [row] = rows(TextDelivery)
    assert (row.message_id, row.status, row.next_check_at) == (str(message.id), "undelivered", None)
    assert "landline" in mail.sent[0][2]


def test_delivered_and_unreported_texts_are_not_problems(twilio, mail):
    with db.session_scope() as session:
        conversations.send_text(session, PHONE, "One", author="system")
    twilio.state.status = "sent"
    watcher = monitor.Monitor()
    watcher.check()
    later(hours=25)
    watcher.check()
    assert rows(TextDelivery)[0].next_check_at is None
    assert rows(Problem) == []


def test_a_text_stuck_at_twilio_is_reported_once(twilio, mail):
    with db.session_scope() as session:
        conversations.send_text(session, PHONE, "One", author="system")
    twilio.state.status = "queued"
    watcher = monitor.Monitor()
    for _ in range(4):
        watcher.check()
        later(minutes=16)
    assert [p.count for p in rows(Problem)] == [1]


def test_a_refused_text_is_reported(mail):
    messaging.outcomes.append(SendOutcome(PHONE, "m1", error="this phone opted out"))
    monitor.Monitor().check()
    assert rows(TextDelivery)[0].status == "refused"
    assert "opted out" in mail.sent[0][2]


def test_repeats_are_counted_and_emails_are_grouped(mail):
    watcher = monitor.Monitor()
    for _ in range(3):
        activity.record_problem("ai", "Down for A", phone="+15550000002")
    watcher.check()
    activity.record_problem("ai", "Down for B", phone="+15550000003")
    activity.record_problem("ai", "Down for C", phone="+15550000004")
    watcher.check()
    assert len(mail.sent) == 1
    assert "(3 times)" in mail.sent[0][2]
    later(minutes=31)
    watcher.check()
    assert len(mail.sent) == 2
    assert "Down for B" in mail.sent[1][2] and "Down for C" in mail.sent[1][2]


def test_a_failed_alert_is_sent_later(mail, monkeypatch):
    monkeypatch.setattr(monitor, "EMAIL_RETRY_SECONDS", 0)
    mail.broken = True
    watcher = monitor.Monitor()
    activity.record_problem("ai", "Down")
    watcher.check()
    mail.broken = False
    watcher.check()
    assert "Down" in mail.sent[0][2]


def test_no_alert_email_without_resend(mail, monkeypatch):
    monkeypatch.setattr(monitor, "get_secrets", lambda: replace(get_secrets(), resend_email_enabled=False))
    activity.record_problem("ai", "Down")
    monitor.Monitor().check()
    assert mail.sent == []


def test_alerts_go_to_the_bakery_by_default(mail, monkeypatch):
    secrets = replace(get_secrets(), resend_email_enabled=True, alert_email="")
    monkeypatch.setattr(monitor, "get_secrets", lambda: secrets)
    activity.record_problem("ai", "Down")
    monitor.Monitor().check()
    assert mail.sent[0][0] == get_settings().baker_email


def test_a_failed_order_email_is_a_problem(mail):
    mail.broken = True
    with db.session_scope() as session:
        orders.send_email(session, "jenna@example.com", "New order", "...")
    assert [p.kind for p in rows(Problem)] == ["email"]


def test_healthz_fails_without_the_database(fresh_db, monkeypatch):
    def broken():
        raise RuntimeError("database is down")

    client = TestClient(web.create_app(get_secrets()))
    assert client.get("/healthz").status_code == 200
    monkeypatch.setattr(web, "session_scope", broken)
    assert client.get("/healthz").status_code == 503


def test_the_dashboard_shows_problems_turns_and_cost(fresh_db, monkeypatch):
    secrets = replace(
        get_secrets(), dashboard_enabled=True, app_password="a-long-test-password", database_url="sqlite://"
    )
    client = TestClient(web.create_app(secrets), headers={"X-Juniper-App": "1"})
    assert client.get("/api/activity").status_code == 401
    client.post("/api/login", json={"password": "a-long-test-password"})

    clock.set_now(local(2026, 12, 14, 0, 30))  # Monday in the bakery, still Monday 05:30 UTC
    agent(monkeypatch, lambda session, conv: AgentReply("Hi!"))
    router.handle_inbound(PHONE, "hi")
    with db.session_scope() as session:
        message_id = session.scalars(select(Turn)).one().message_ids[0]
        session.add(TextDelivery(message_id=message_id, phone=PHONE, sid="SM1", status="delivered"))
    activity.record_problem("ai", "Down", phone=secrets.baker_phone)

    data = client.get("/api/activity").json()
    assert data["problems"][0]["phone"] == "baker"
    assert data["turns"][0]["deliveries"] == [{"phone": PHONE, "status": "delivered", "error": None}]
    assert len(data["weeks"]) == 8
    assert data["weeks"][-1] == {"week": "2026-12-14", "texts": 1, "cost": 0.0, "unpriced": 0}


def test_a_server_error_is_a_problem(fresh_db, monkeypatch):
    app = web.create_app(get_secrets())

    @app.get("/broken")
    def broken():
        raise RuntimeError("oops")

    assert TestClient(app, raise_server_exceptions=False).get("/broken").status_code == 500
    assert "GET /broken" in rows(Problem)[0].summary
