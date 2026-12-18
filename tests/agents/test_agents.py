"""The agent loop and router, driven by a scripted fake Claude client (no API calls)."""

from types import SimpleNamespace

from sqlalchemy import select

from juniper.agents import base
from juniper.config import get_secrets
from juniper.models import Conversation, Order
from juniper.models import database as db
from juniper.services import router

PHONE = "+15557770001"


def text(t):
    return SimpleNamespace(type="text", text=t)


def tool(tool_name, **inp):
    return SimpleNamespace(type="tool_use", id=f"tu_{tool_name}", name=tool_name, input=inp)


class FakeClient:
    """Replays scripted responses and records the tool results it was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.tool_results = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        last = kwargs["messages"][-1]
        if isinstance(last["content"], list):
            self.tool_results.extend(last["content"])
        content = self.script.pop(0)
        stop = "tool_use" if any(b.type == "tool_use" for b in content) else "end_turn"
        return SimpleNamespace(content=content, stop_reason=stop)


def use(monkeypatch, script):
    fake = FakeClient(script)
    monkeypatch.setattr(base, "client", lambda: fake)
    return fake


def test_order_needs_a_second_message_to_confirm(fresh_db, monkeypatch):
    fake = use(
        monkeypatch,
        [
            [tool("save_customer_details", name="Ana Lee", email="ana@example.com")],
            [tool("propose_order", items=[{"item_key": "white_sandwich", "quantity": 2}], pickup_date="2026-12-16")],
            # The model tries to skip the customer's yes: code must refuse.
            [tool("confirm_pending_action")],
            [text("That is 2 White Sandwich Loaves, $20.00, Wednesday 12 to 5 pm. Shall I place it?")],
            [tool("confirm_pending_action")],
            [text("Done, see you Wednesday!")],
        ],
    )
    reply = router.handle_inbound(PHONE, "Hi, Ana Lee, ana@example.com. 2 white loaves for Wednesday?")
    assert "Shall I place it" in reply
    refused = [r for r in fake.tool_results if r.get("is_error")]
    assert refused and "not replied" in refused[0]["content"]
    with db.session_scope() as s:
        assert s.scalars(select(Order)).all() == []

    with db.session_scope() as s:
        from juniper.models import Message

        last = s.scalars(select(Message).where(Message.author == "agent")).all()[-1]
        assert any(t.startswith("propose_order(") for t in last.tools_used)

    reply = router.handle_inbound(PHONE, "yes please")
    assert reply == "Done, see you Wednesday!"
    with db.session_scope() as s:
        orders = s.scalars(select(Order)).all()
        assert len(orders) == 1 and str(orders[0].total) == "20.00"


def test_agent_failure_hands_off_to_baker(fresh_db, monkeypatch):
    def boom():
        raise base.AgentUnavailable("no key")

    monkeypatch.setattr(base, "run_agent", lambda *a, **k: boom())
    monkeypatch.setattr("juniper.agents.customer.run_agent", lambda *a, **k: boom())
    reply = router.handle_inbound(PHONE, "hello?")
    assert reply == router.with_opt_in_notice(router.CUSTOMER_FALLBACK)
    with db.session_scope() as s:
        conv = s.scalar(select(Conversation).where(Conversation.phone == PHONE))
        assert conv.handoff is True
        baker = s.scalar(select(Conversation).where(Conversation.phone == get_secrets().baker_phone))
        assert baker is not None and "Handoff" in baker.messages[-1].body

    # While handed off, texts go to the baker and Juniper stays quiet.
    assert router.handle_inbound(PHONE, "are you there") is None


class RecordingSms:
    def __init__(self):
        self.sent = []

    def deliver(self, to_phone, body):
        self.sent.append((to_phone, body))


def messages_of(session, phone):
    from juniper.models import Message

    conv = session.scalar(select(Conversation).where(Conversation.phone == phone))
    if conv is None:
        return []
    return [
        (m.direction.value, m.body) for m in session.scalars(select(Message).where(Message.conversation_id == conv.id))
    ]


def test_admin_assistant_has_its_own_chat_and_sends_no_sms(fresh_db, monkeypatch):
    from juniper.services import conversations, messaging

    sms = RecordingSms()
    messaging.set_transports(sms=sms)
    use(monkeypatch, [[tool("list_orders")], [text("No pickups today.")]])

    reply = router.handle_admin("What pickups do I have today?")

    assert reply == "No pickups today."
    assert sms.sent == []
    with db.session_scope() as s:
        admin = conversations.get_admin_conversation(s)
        assert admin is not None and admin.role.value == "baker"
        assert messages_of(s, conversations.ADMIN_KEY) == [
            ("inbound", "What pickups do I have today?"),
            ("outbound", "No pickups today."),
        ]
        assert messages_of(s, get_secrets().baker_phone) == []


def test_admin_assistant_failure_is_answered_in_the_chat_only(fresh_db, monkeypatch):
    from juniper.services import conversations, messaging

    sms = RecordingSms()
    messaging.set_transports(sms=sms)

    def boom(*a, **k):
        raise base.AgentUnavailable("no key")

    monkeypatch.setattr("juniper.agents.baker.run_agent", boom)
    reply = router.handle_admin("hello?")

    assert reply == router.BAKER_FALLBACK.format(error="no key")
    assert sms.sent == []
    with db.session_scope() as s:
        assert messages_of(s, conversations.ADMIN_KEY)[-1] == ("outbound", reply)
        assert messages_of(s, get_secrets().baker_phone) == []


def test_admin_pending_change_is_confirmed_in_the_admin_chat_only(fresh_db, monkeypatch):
    from juniper.services import conversations, messaging

    sms = RecordingSms()
    messaging.set_transports(sms=sms)
    baker_phone = get_secrets().baker_phone

    use(
        monkeypatch,
        [[tool("propose_customer_message", body="Your bread is ready", phone=PHONE)], [text("Send it?")]],
    )
    router.handle_admin("Text +15557770001 that the bread is ready")

    # A yes texted from her phone is a different chat: there is nothing pending there.
    fake = use(monkeypatch, [[tool("confirm_pending_action")], [text("Nothing to confirm.")]])
    router.handle_inbound(baker_phone, "yes")
    refused = [r for r in fake.tool_results if r.get("is_error")]
    assert refused and "nothing waiting" in refused[0]["content"]
    assert all(to != PHONE for to, _ in sms.sent)

    use(monkeypatch, [[tool("confirm_pending_action")], [text("Sent.")]])
    assert router.handle_admin("yes") == "Sent."
    assert (PHONE, "Your bread is ready") in sms.sent
    with db.session_scope() as s:
        assert conversations.get_admin_conversation(s).pending_action is None
        assert ("outbound", "Your bread is ready") in messages_of(s, PHONE)
        assert all(to != conversations.ADMIN_KEY for to, _ in sms.sent)


NOTICE = "Msg frequency varies. Msg & data rates may apply. Reply STOP to opt out, HELP for help."


def test_first_customer_reply_ends_with_opt_in_notice_and_later_ones_do_not(fresh_db, monkeypatch):
    from juniper.services import messaging

    sms = RecordingSms()
    messaging.set_transports(sms=sms)
    use(monkeypatch, [[text("Hi! What's your name and email?")], [text("Thanks Ana!")]])

    first = router.handle_inbound(PHONE, "hello")
    assert first == f"Hi! What's your name and email?\n\n{NOTICE}"
    second = router.handle_inbound(PHONE, "Ana Lee, ana@example.com")
    assert second == "Thanks Ana!"
    assert sms.sent == [(PHONE, first), (PHONE, second)]
    with db.session_scope() as s:
        assert [b for d, b in messages_of(s, PHONE) if d == "outbound"] == [first, second]


def test_baker_replies_never_get_opt_in_notice(fresh_db, monkeypatch):
    use(monkeypatch, [[text("Morning!")], [text("Still here.")]])
    baker_phone = get_secrets().baker_phone
    assert router.handle_inbound(baker_phone, "hi") == "Morning!"
    assert router.handle_inbound(baker_phone, "hi again") == "Still here."


def test_fallback_first_reply_gets_opt_in_notice(fresh_db, monkeypatch):
    from juniper.services import messaging

    sms = RecordingSms()
    messaging.set_transports(sms=sms)

    def boom(*a, **k):
        raise base.AgentUnavailable("no key")

    monkeypatch.setattr("juniper.agents.customer.run_agent", boom)
    reply = router.handle_inbound(PHONE, "hello?")
    assert reply == f"{router.CUSTOMER_FALLBACK}\n\n{NOTICE}"
    assert (PHONE, reply) in sms.sent
