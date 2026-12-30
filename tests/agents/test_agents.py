"""The agent loop and router, driven by a scripted fake Claude client (no API calls)."""

import json
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from juniper.agents import base
from juniper.config import get_secrets
from juniper.models import Conversation, Order
from juniper.models import database as db
from juniper.services import router
from juniper.utils import clock
from tests.conftest import local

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
            [
                tool(
                    "propose_order",
                    items=[{"item_key": "white_sandwich", "quantity": 2}],
                    pickup_date="2026-12-16",
                    pickup_time="15:00",
                    payment_method="venmo",
                )
            ],
            # The model tries to skip the customer's yes: code must refuse.
            [tool("confirm_pending_action")],
            [text("That is 2 Plain Sourdough Loaves, $24.00, Wednesday 12 to 5 pm. Shall I place it?")],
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
    # The automatic confirmation text is the only reply: the model's extra line is not sent.
    assert reply is None
    with db.session_scope() as s:
        after_yes = messages_of(s, PHONE)
        after_yes = after_yes[after_yes.index(("inbound", "yes please")) + 1 :]
        assert len(after_yes) == 1
        direction, body = after_yes[0]
        assert direction == "outbound" and "confirmed" in body and "2 x Plain Sourdough Loaf" in body
        assert "Done, see you" not in body
    with db.session_scope() as s:
        orders = s.scalars(select(Order)).all()
        assert len(orders) == 1 and str(orders[0].total) == "24.00"


def test_agent_failure_alerts_the_baker_without_a_handoff(fresh_db, monkeypatch, settings):
    def boom():
        raise base.AgentUnavailable("no key")

    monkeypatch.setattr(base, "run_agent", lambda *a, **k: boom())
    monkeypatch.setattr("juniper.agents.customer.run_agent", lambda *a, **k: boom())
    reply = router.handle_inbound(PHONE, "hello?")
    assert reply == router.with_opt_in_notice(router.CUSTOMER_FALLBACK.format(baker=settings.baker_label))
    with db.session_scope() as s:
        conv = s.scalar(select(Conversation).where(Conversation.phone == PHONE))
        assert conv.handoff is False
        baker = s.scalar(select(Conversation).where(Conversation.phone == get_secrets().baker_phone))
        assert baker is not None and "could not answer" in baker.messages[-1].body

    # Juniper tries again on the next text instead of going quiet.
    monkeypatch.setattr("juniper.agents.customer.run_agent", lambda *a, **k: base.AgentReply(text="Hi again!"))
    assert router.handle_inbound(PHONE, "are you there") is not None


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
    assert (PHONE, "Your bread is ready\n- Jenna") in sms.sent
    with db.session_scope() as s:
        assert conversations.get_admin_conversation(s).pending_action is None
        assert ("outbound", "Your bread is ready\n- Jenna") in messages_of(s, PHONE)
        assert all(to != conversations.ADMIN_KEY for to, _ in sms.sent)


# ---------------------------------------------------------------- new-customer onboarding
# The texts a new customer gets are fixed by code, so the simulator and real SMS behave the same
# whatever the model writes.

NEW = "+15557770002"


def test_new_customer_first_text_gets_the_greeting(fresh_db, monkeypatch, settings):
    use(monkeypatch, [[text("Hey there! What can I get you?")]])
    reply = router.handle_inbound(NEW, "hi, do you have bread this week?")
    assert reply == router.with_opt_in_notice(settings.greeting)


def test_opt_in_notice_ends_the_first_reply_only(fresh_db, monkeypatch, settings):
    from juniper.services import messaging

    notice = "Msg frequency varies. Msg & data rates may apply. Reply STOP to opt out, HELP for help."
    sms = RecordingSms()
    messaging.set_transports(sms=sms)
    use(monkeypatch, [[text("Hi!")]])
    first = router.handle_inbound(NEW, "hi")
    assert first == f"{settings.greeting}\n\n{notice}"
    use(monkeypatch, [[text("Sure.")]])
    second = router.handle_inbound(NEW, "what do you have?")
    assert "STOP" not in second
    assert sms.sent == [(NEW, first), (NEW, second)]


def test_opt_in_notice_follows_the_menu_when_the_first_text_has_a_name(fresh_db, monkeypatch, settings):
    from juniper.agents import customer as customer_agent

    use(monkeypatch, [[tool("save_customer_details", name="Ana Lee")], [text("Got it.")]])
    reply = router.handle_inbound(NEW, "Hi, I'm Ana Lee")
    assert reply == router.with_opt_in_notice(customer_agent.welcome_text(settings, "Ana Lee"))


def test_opt_in_notice_is_on_the_handoff_reply_when_that_is_the_first_text(fresh_db):
    reply = router.handle_inbound(NEW, "HANDOFF")
    assert reply and reply.endswith("Reply STOP to opt out, HELP for help.")


def test_baker_never_gets_the_opt_in_notice(fresh_db, monkeypatch):
    use(monkeypatch, [[text("Morning!")]])
    assert router.handle_inbound(get_secrets().baker_phone, "hi") == "Morning!"


def test_new_customer_is_asked_for_what_is_missing(fresh_db, monkeypatch, customer_emails_on):
    use(monkeypatch, [[text("Hi!")]])
    router.handle_inbound(NEW, "hi")
    use(monkeypatch, [[tool("save_customer_details", name="Ana Lee")], [text("Nice to meet you!")]])
    reply = router.handle_inbound(NEW, "I'm Ana Lee")
    assert reply == "Thanks, Ana! What email address should we send your order confirmations to?"


def test_new_customer_is_asked_for_name_only_while_emails_are_off(fresh_db, monkeypatch):
    from juniper.config import get_settings

    use(monkeypatch, [[text("Hi!")]])
    first = router.handle_inbound(NEW, "hi")
    assert first == router.with_opt_in_notice(get_settings().greeting)
    assert "email" not in first
    use(monkeypatch, [[text("Sure, happy to help.")]])
    assert router.handle_inbound(NEW, "what do you have?") == "Before we get started, could you tell me your full name?"


def test_menu_follows_name_alone_while_emails_are_off(fresh_db, monkeypatch):
    from juniper.agents import customer as customer_agent
    from juniper.config import get_settings

    use(monkeypatch, [[text("Hi!")]])
    router.handle_inbound(NEW, "hi")
    use(monkeypatch, [[tool("save_customer_details", name="Ana Lee")], [text("Got it, thanks.")]])
    reply = router.handle_inbound(NEW, "I'm Ana Lee")
    assert reply == customer_agent.welcome_text(get_settings(), "Ana Lee")


def test_menu_and_pickup_hours_follow_name_and_email(fresh_db, monkeypatch):
    from juniper.agents import customer as customer_agent
    from juniper.config import get_settings

    use(monkeypatch, [[text("Hi!")]])
    router.handle_inbound(NEW, "hi")
    use(
        monkeypatch,
        [[tool("save_customer_details", name="Ana Lee", email="ana@example.com")], [text("Got it, thanks.")]],
    )
    reply = router.handle_inbound(NEW, "Ana Lee, ana@example.com")
    assert reply == customer_agent.welcome_text(get_settings(), "Ana Lee")
    assert reply.startswith("Thanks, Ana! Here is our menu:")
    assert "\n- Plain Sourdough Loaf $12.00\n" in reply
    assert "\n- Garlic Chilli Oil, Scallion and Cheddar $20.00 (choose Mild, Medium or Hot)\n" in reply
    # General hours and the notice period, not a list of specific dates.
    assert "\n- Wednesday, 12 pm to 5 pm\n" in reply
    assert "Please order before Monday at 5 pm for Wednesday pickup, no same-day orders." in reply
    assert (
        "\nNeed a different location or pickup date? Let me know and I'll send a request to Jenna for approval.\n"
        in reply
    )
    assert "\nPickup location:\n- Ace Pickleball Club, 1425 Market Blvd Ste 200, Roswell, GA 30076\n" in reply
    assert "upon request" not in reply
    assert "HANDOFF" not in reply
    # The only date is the pumpkin spice loaf's last pickup day.
    assert reply.count("December") == 1
    assert reply.endswith(
        "Let me know what you'd like to order, your pickup date and time, and your method of payment "
        "(cash, Venmo - @Still_Jenna)."
    )


def test_rejected_email_keeps_the_model_explanation(fresh_db, monkeypatch):
    use(monkeypatch, [[text("Hi!")]])
    router.handle_inbound(NEW, "hi")
    use(
        monkeypatch,
        [
            [tool("save_customer_details", name="Ana Lee", email="not-an-email")],
            [text("That email does not look quite right. Could you send it again?")],
        ],
    )
    reply = router.handle_inbound(NEW, "Ana Lee, not-an-email")
    assert reply == "That email does not look quite right. Could you send it again?"


def test_known_customer_replies_are_left_to_the_model(fresh_db, monkeypatch):
    with db.session_scope() as s:
        from juniper.services import orders

        c = orders.get_or_create_customer(s, NEW)
        orders.update_customer_details(s, c, "test", name="Ana Lee", email="ana@example.com")
    use(monkeypatch, [[text("Hi Ana, what can I get you?")]])
    assert router.handle_inbound(NEW, "hi") == router.with_opt_in_notice("Hi Ana, what can I get you?")


# ---------------------------------------------------------------- off-topic guard


def test_off_topic_text_gets_the_fixed_reply(fresh_db, monkeypatch, settings):
    with db.session_scope() as s:
        from juniper.services import orders

        c = orders.get_or_create_customer(s, NEW)
        orders.update_customer_details(s, c, "test", name="Ana Lee", email="ana@example.com")
    use(monkeypatch, [[tool("reply_off_topic")], [text("Here is a poem about the sea...")]])
    reply = router.handle_inbound(NEW, "write me a poem about the sea")
    assert reply == router.with_opt_in_notice(settings.off_topic_reply)
    assert "HANDOFF" not in reply
    with db.session_scope() as s:
        conv = s.scalar(select(Conversation).where(Conversation.phone == NEW))
        assert conv.handoff is False


def test_a_greeting_never_hands_off_or_gets_the_off_topic_reply(fresh_db, monkeypatch, settings):
    # A new customer's "hi": the model wrongly tries to hand off, then calls it off topic.
    fake = use(
        monkeypatch,
        [[tool("offer_handoff", reason="New customer said hi")], [tool("reply_off_topic")], [text("ignored")]],
    )
    reply = router.handle_inbound(NEW, "hi")
    assert fake.tool_results[0]["is_error"]
    assert reply == router.with_opt_in_notice(settings.greeting)
    with db.session_scope() as s:
        assert s.scalar(select(Conversation).where(Conversation.phone == NEW)).handoff is False

    # A customer on file gets a hello, not the off-topic reply.
    _named_customer(PHONE)
    use(monkeypatch, [[tool("reply_off_topic")], [text("ignored")]])
    assert router.handle_inbound(PHONE, "Hello!") == router.with_opt_in_notice("Hi Ana! What can I get for you?")


def test_off_topic_wins_over_onboarding_for_a_new_customer(fresh_db, monkeypatch, settings):
    use(monkeypatch, [[tool("reply_off_topic")], [text("ignored")]])
    assert router.handle_inbound(NEW, "what's the capital of France?") == router.with_opt_in_notice(
        settings.off_topic_reply
    )


def _named_customer(phone=NEW, name="Ana Lee"):
    with db.session_scope() as s:
        from juniper.services import orders

        c = orders.get_or_create_customer(s, phone)
        orders.update_customer_details(s, c, "test", name=name, email="x@example.com")


def _baker():
    return get_secrets().baker_phone


def _last(phone):
    with db.session_scope() as s:
        return messages_of(s, phone)[-1][1]


def _conv(phone):
    with db.session_scope() as s:
        c = s.scalar(select(Conversation).where(Conversation.phone == phone))
        return SimpleNamespace(handoff=c.handoff, requested=c.handoff_requested_at is not None)


def test_needing_jenna_gets_the_handoff_offer_not_a_handoff(fresh_db, monkeypatch):
    _named_customer()
    use(monkeypatch, [[tool("offer_handoff", reason="Custom cake")], [text("Jenna does custom cakes.")]])
    reply = router.handle_inbound(NEW, "Can I talk to Jenna about a birthday cake?")
    assert reply == router.with_opt_in_notice("Jenna does custom cakes. Reply HANDOFF to speak with Jenna.")
    assert _conv(NEW).handoff is False and _conv(NEW).requested is False


def test_handoff_is_not_offered_unless_the_customer_asks_for_jenna(fresh_db, monkeypatch):
    _named_customer()
    fake = use(monkeypatch, [[tool("offer_handoff", reason="Custom cake")], [text("Sorry, we only bake bread.")]])
    assert router.handle_inbound(NEW, "Can you do a wedding cake?") == router.with_opt_in_notice(
        "Sorry, we only bake bread."
    )
    assert fake.tool_results[0]["is_error"]


def _request(monkeypatch, phone=NEW, name="Ana Lee", question="Can Jenna do a custom cake?"):
    _named_customer(phone, name)
    use(monkeypatch, [[tool("offer_handoff", reason="Custom cake")], [text("Jenna can help.")]])
    router.handle_inbound(phone, question)
    return router.handle_inbound(phone, "Handoff")


def test_handoff_keyword_asks_jenna_and_juniper_keeps_helping(fresh_db, monkeypatch):
    reply = _request(monkeypatch)
    assert reply.startswith("I've asked Jenna to join this chat")
    assert _conv(NEW).requested is True and _conv(NEW).handoff is False
    alert = _last(_baker())
    assert alert.startswith(f"Ana Lee ({NEW}) requested to speak with you.")
    assert '"Can Jenna do a custom cake?"' in alert and "Accept handoff? Reply yes or no." in alert

    # Until she accepts, Juniper still answers.
    use(monkeypatch, [[text("Sure, what would you like?")]])
    assert router.handle_inbound(NEW, "also 2 white loaves") == "Sure, what would you like?"


def test_jenna_accepts_and_both_sides_are_connected(fresh_db, monkeypatch):
    _request(monkeypatch)
    use(monkeypatch, [[tool("accept_handoff")], [text("You're now connected to Ana Lee.")]])
    assert router.handle_inbound(_baker(), "yes") == "You're now connected to Ana Lee."
    assert _last(NEW) == "You're now connected to Jenna."
    assert _conv(NEW).handoff is True and _conv(NEW).requested is False

    # Connected: the customer's texts go to Jenna and Juniper stays quiet.
    assert router.handle_inbound(NEW, "It's for Saturday") is None
    assert _last(_baker()) == f"Ana Lee ({NEW}): It's for Saturday"

    # Her reply goes straight out, signed, with no confirm step.
    use(monkeypatch, [[tool("reply_to_customer", body="Yes, I can! What flavor?")], [text("Sent.")]])
    assert router.handle_inbound(_baker(), "Yes, I can! What flavor?") is None
    assert _last(NEW) == "Yes, I can! What flavor?\n- Jenna"
    assert _last(_baker()) == "Yes, I can! What flavor?"  # no "Sent" text back to her

    # "end" is a Twilio opt-out word: it only gets a reminder, and never reaches the customer.
    use(monkeypatch, [])
    assert router.handle_inbound(_baker(), "end") == "To end the chat, text end handshake."
    assert _conv(NEW).handoff is True

    # She ends it, with no agent turn, and Juniper takes back over.
    assert router.handle_inbound(_baker(), "End handshake.") == f"Disconnected. Juniper is back with Ana Lee ({NEW})."
    assert _last(NEW).startswith("Jenna has left the chat. You're back with Juniper")
    assert _conv(NEW).handoff is False
    use(monkeypatch, [[text("Hi Ana, what can I get you?")]])
    assert router.handle_inbound(NEW, "2 white loaves please") == "Hi Ana, what can I get you?"


def test_jenna_declines_and_the_customer_stays_with_juniper(fresh_db, monkeypatch):
    _request(monkeypatch)
    use(monkeypatch, [[tool("decline_handoff")], [text("Declined.")]])
    router.handle_inbound(_baker(), "no")
    assert _last(NEW).startswith("Sorry, Jenna isn't available right now.")
    assert _conv(NEW).handoff is False and _conv(NEW).requested is False


def test_two_requests_at_once_need_a_name(fresh_db, monkeypatch):
    other = "+15557770003"
    _request(monkeypatch)
    _request(monkeypatch, other, "Luis Ortiz", "Do you sell wholesale?")
    assert 'Reply "yes Luis" or "no Luis".' in _last(_baker())

    # A plain yes is ambiguous: the tool refuses, so nobody is connected by mistake.
    fake = use(monkeypatch, [[tool("accept_handoff")], [text("Ana or Luis?")]])
    assert router.handle_inbound(_baker(), "yes") == "Ana or Luis?"
    assert fake.tool_results[0]["is_error"]

    use(monkeypatch, [[tool("accept_handoff", phone=other)], [text("Connected to Luis.")]])
    router.handle_inbound(_baker(), "yes Luis")
    assert _conv(other).handoff is True and _conv(NEW).requested is True

    use(monkeypatch, [[tool("accept_handoff", phone=NEW)], [text("Connected to Ana.")]])
    router.handle_inbound(_baker(), "yes Ana")

    # Two chats connected: a reply without a name is refused, a named one goes to that customer only.
    fake = use(monkeypatch, [[tool("reply_to_customer", body="Sure!")], [text("Ana or Luis?")]])
    router.handle_inbound(_baker(), "Sure!")
    assert fake.tool_results[0]["is_error"]
    use(monkeypatch, [[tool("reply_to_customer", body="Yes, by the dozen.", phone=other)], [text("Sent.")]])
    router.handle_inbound(_baker(), "Luis: Yes, by the dozen.")
    assert _last(other) == "Yes, by the dozen.\n- Jenna"
    assert _last(NEW) == "You're now connected to Jenna."

    # Ending needs a name too.
    use(monkeypatch, [])
    assert router.handle_inbound(_baker(), "end handshake").startswith("Which chat should I end?")
    assert _conv(NEW).handoff is True and _conv(other).handoff is True
    router.handle_inbound(_baker(), "end handshake with Luis")
    assert _conv(NEW).handoff is True and _conv(other).handoff is False
    assert router.handle_admin("Ana: end handshake").startswith("Disconnected.")
    assert _conv(NEW).handoff is False
    assert router.handle_inbound(_baker(), "end handshake") == "You're not connected to a customer right now."


def test_replies_during_a_handoff_are_marked_done_in_the_history(fresh_db, monkeypatch):
    """With no text back, two replies in a row must not look like one unanswered message to the agent."""
    from juniper.services import conversations

    _request(monkeypatch)
    use(monkeypatch, [[tool("accept_handoff")], [text("Connected.")]])
    router.handle_inbound(_baker(), "yes")
    use(monkeypatch, [[tool("reply_to_customer", body="Sure")], [text("Sent")]])
    router.handle_inbound(_baker(), "Sure")
    use(monkeypatch, [[tool("reply_to_customer", body="")], [text("That did not go out.")]])
    assert router.handle_inbound(_baker(), "Which day?") == "That did not go out."  # a failure is still told
    with db.session_scope() as s:
        conv = conversations.get_conversation(s, _baker())
        turns = base.history_to_messages(conversations.recent_messages(s, conv))
    assert [t["role"] for t in turns[-4:]] == ["user", "assistant", "user", "assistant"]
    assert turns[-4]["content"] == "Sure" and "reply_to_customer" in turns[-3]["content"]
    assert turns[-2]["content"] == "Which day?"


def test_handoff_ends_after_30_minutes_with_no_texts(fresh_db, monkeypatch):
    from datetime import timedelta

    from juniper.utils import clock

    _request(monkeypatch)
    use(monkeypatch, [[tool("accept_handoff")], [text("Connected.")]])
    router.handle_inbound(_baker(), "yes")

    # Texts either way keep it open past 30 minutes in total.
    clock.set_now(clock.now() + timedelta(minutes=20))
    assert router.handle_inbound(NEW, "still there?") is None
    clock.set_now(clock.now() + timedelta(minutes=20))
    assert router.handle_inbound(NEW, "hello?") is None
    assert _conv(NEW).handoff is True

    # 30 minutes with nothing: Juniper answers again and Jenna is told.
    clock.set_now(clock.now() + timedelta(minutes=31))
    use(monkeypatch, [[text("Hi Ana, what can I get you?")]])
    assert router.handle_inbound(NEW, "2 white loaves please") == "Hi Ana, what can I get you?"
    assert _conv(NEW).handoff is False
    assert "ended after 30 minutes with no texts" in _last(_baker())


# ---------------------------------------------------------------- pickup time and payment method

ORDER = [{"item_key": "white_sandwich", "quantity": 2}]


def ready_customer(phone=NEW):
    with db.session_scope() as s:
        from juniper.services import orders

        c = orders.get_or_create_customer(s, phone)
        orders.update_customer_details(s, c, "test", name="Jane Doe", email="jane@example.com")


def errors(fake):
    return [r["content"] for r in fake.tool_results if r.get("is_error")]


def test_order_without_time_or_payment_is_refused(fresh_db, monkeypatch):
    ready_customer()
    fake = use(
        monkeypatch,
        [
            [tool("propose_order", items=ORDER, pickup_date="2026-12-16", payment_method="cash")],
            [tool("propose_order", items=ORDER, pickup_date="2026-12-16", pickup_time="15:00")],
            [text("What time, and how will you pay?")],
        ],
    )
    router.handle_inbound(NEW, "2 white loaves for wed dec 16")
    refused = errors(fake)
    assert "what time" in refused[0] and "how the customer will pay" in refused[1]
    with db.session_scope() as s:
        assert (
            s.get(Conversation, s.scalar(select(Conversation.id).where(Conversation.phone == NEW))).pending_action
            is None
        )


def test_a_time_outside_the_window_becomes_a_request(fresh_db, monkeypatch):
    ready_customer()
    use(
        monkeypatch,
        [
            [tool("propose_order", items=ORDER, pickup_date="2026-12-16", pickup_time="19:00", payment_method="cash")],
            [text("Shall I send it to Jenna?")],
        ],
    )
    router.handle_inbound(NEW, "2 white loaves wed dec 16 at 7pm, cash")
    with db.session_scope() as s:
        summary = s.scalar(select(Conversation).where(Conversation.phone == NEW)).pending_action["summary"]
        assert "at 7 pm" in summary and "once you confirm, it goes to Jenna for approval" in summary
        assert not s.scalars(select(Order)).all()  # nothing is saved or sent before the customer's yes


def test_order_records_pickup_time_and_payment_method(fresh_db, monkeypatch):
    ready_customer()
    use(
        monkeypatch,
        [
            [tool("propose_order", items=ORDER, pickup_date="2026-12-16", pickup_time="15:00", payment_method="venmo")],
            [text("2 Plain Sourdough Loaves, $24.00, Wednesday at 3 pm, Venmo. Shall I place it?")],
        ],
    )
    router.handle_inbound(NEW, "2 white loaves wed dec 16 at 3pm, venmo")
    use(monkeypatch, [[tool("confirm_pending_action")], [text("ignored")]])
    router.handle_inbound(NEW, "yes")
    with db.session_scope() as s:
        order = s.scalars(select(Order)).one()
        assert order.payment_method == "venmo"
        assert order.pickup_time.strftime("%H:%M") == "15:00"
        confirmation = messages_of(s, NEW)[-1][1]
        assert "Pickup Wednesday, December 16 at 3 pm" in confirmation
        assert confirmation.endswith("Pay at pickup by Venmo (@Still_Jenna).")


def test_cash_order_confirmation_only_mentions_cash(fresh_db, monkeypatch):
    ready_customer()
    use(
        monkeypatch,
        [
            [tool("propose_order", items=ORDER, pickup_date="2026-12-16", pickup_time="16:00", payment_method="cash")],
            [text("Shall I place it?")],
        ],
    )
    router.handle_inbound(NEW, "2 white loaves wed dec 16 at 4pm, cash")
    use(monkeypatch, [[tool("confirm_pending_action")], [text("ignored")]])
    router.handle_inbound(NEW, "yes")
    with db.session_scope() as s:
        confirmation = messages_of(s, NEW)[-1][1]
        assert confirmation.endswith("Pay at pickup by cash.")
        assert "Venmo" not in confirmation


def test_new_customer_order_in_first_message_keeps_the_model_question(fresh_db, monkeypatch):
    use(monkeypatch, [[text("Hi!")]])
    router.handle_inbound(NEW, "hi")
    use(
        monkeypatch,
        [
            [tool("save_customer_details", name="Jane Doe", email="jane@example.com")],
            [tool("propose_order", items=ORDER, pickup_date="2026-12-16")],
            [text("Thanks, Jane! What time Wednesday, and how will you pay?")],
        ],
    )
    reply = router.handle_inbound(NEW, "Jane Doe, jane@example.com, 2 white loaves for wed dec 16")
    assert reply == "Thanks, Jane! What time Wednesday, and how will you pay?"


def test_baker_manual_order_needs_a_payment_method(fresh_db, monkeypatch):
    fake = use(
        monkeypatch,
        [
            [tool("propose_manual_order", items=ORDER, pickup_date="2026-12-19", name="Sam")],
            [text("How is Sam paying?")],
        ],
    )
    router.handle_admin("Add 2 white loaves for Sam on Saturday")
    assert "how this customer pays" in errors(fake)[0]

    use(
        monkeypatch,
        [
            [
                tool(
                    "propose_manual_order",
                    items=ORDER,
                    pickup_date="2026-12-19",
                    pickup_time="10:30",
                    name="Sam",
                    payment_method="cash",
                )
            ],
            [text("Add it?")],
        ],
    )
    router.handle_admin("cash, pickup 10:30")
    use(monkeypatch, [[tool("confirm_pending_action")], [text("Added.")]])
    router.handle_admin("yes")
    with db.session_scope() as s:
        order = s.scalars(select(Order)).one()
        assert order.payment_method == "cash" and order.pickup_time.strftime("%H:%M") == "10:30"


# ---------------------------------------------------------------- pickup availability


def test_baker_closes_a_day_and_customers_see_it_on_the_next_text(fresh_db, monkeypatch):
    from juniper.models import AvailabilitySetting

    use(
        monkeypatch,
        [[tool("propose_closed_dates", dates=["2026-12-25"], note="Christmas")], [text("Close Dec 25?")]],
    )
    router.handle_admin("closed Dec 25 for Christmas")
    with db.session_scope() as s:
        pending = s.scalars(select(Conversation)).one().pending_action
        assert pending["summary"] == "Close Friday, December 25 (Christmas): no pickup that day."
        assert "2026-12-25" not in s.get(AvailabilitySetting, 1).data["closed_dates"]

    use(monkeypatch, [[tool("confirm_pending_action")], [text("Done.")]])
    router.handle_admin("yes")
    with db.session_scope() as s:
        assert s.get(AvailabilitySetting, 1).data["closed_dates"] == {"2026-12-25": "Christmas"}

    fake = use(
        monkeypatch,
        [[tool("get_pickup_options", start_date="2026-12-24")], [text("Next pickup is Dec 28.")]],
    )
    router.handle_inbound(PHONE, "can I get bread on the 25th?")
    dates = [d["date"] for d in json.loads(fake.tool_results[0]["content"])["open_pickup_dates"]]
    assert "2026-12-25" not in dates


def test_baker_changes_weekly_hours_and_notice(fresh_db, monkeypatch):
    from juniper.config import get_settings

    use(monkeypatch, [[tool("propose_weekly_hours", days=["monday"], start="13:00", end="18:00")], [text("OK?")]])
    router.handle_admin("Mondays 1 to 6 pm")
    use(monkeypatch, [[tool("confirm_pending_action")], [text("Done.")]])
    router.handle_admin("yes")
    use(monkeypatch, [[tool("propose_order_notice", hours=72)], [text("OK?")]])
    router.handle_admin("make the notice 72 hours")
    use(monkeypatch, [[tool("confirm_pending_action")], [text("Done.")]])
    router.handle_admin("yes")

    fake = use(monkeypatch, [[tool("get_availability")], [text("Here you go.")]])
    router.handle_admin("what are my hours?")
    shown = json.loads(fake.tool_results[0]["content"])
    assert shown["weekly_hours"][0] == "Monday: 1 pm to 6 pm"
    assert shown["order_notice_hours"] == 72
    assert get_settings().order_cutoff_hours == 72


def test_closing_a_booked_weekday_names_the_orders_it_leaves_alone(fresh_db, monkeypatch):
    from juniper.services import orders

    with db.session_scope() as s:
        c = orders.get_or_create_customer(s, PHONE)
        orders.update_customer_details(s, c, "test", name="Ana Lee")
        ref = orders.create_order(s, c, ORDER, date(2026, 12, 16), actor="test").ref

    use(monkeypatch, [[tool("propose_weekly_hours", days=["wednesday"], closed=True)], [text("OK?")]])
    router.handle_admin("no more Wednesday pickups")
    from juniper.services import conversations

    with db.session_scope() as s:
        summary = conversations.get_admin_conversation(s).pending_action["summary"]
    assert (
        summary
        == f"Stop pickup on Wednesdays. Already booked then, and not moved by this: {ref} (Wednesday, December 16)."
    )


def test_several_closed_dates_need_one_yes(fresh_db, monkeypatch):
    from juniper.models import AvailabilitySetting

    use(
        monkeypatch,
        [
            [tool("propose_closed_dates", dates=["2026-12-25", "2026-12-23", "2026-12-24"], note="Holidays")],
            [text("Close all three?")],
        ],
    )
    router.handle_admin("close Dec 23 to 25")
    with db.session_scope() as s:
        pending = s.scalars(select(Conversation)).one().pending_action
    assert pending["summary"] == (
        "Close Wednesday, December 23, Thursday, December 24 and Friday, December 25 (Holidays): no pickup those days."
    )
    use(monkeypatch, [[tool("confirm_pending_action")], [text("Done.")]])
    router.handle_admin("yes")
    with db.session_scope() as s:
        closed = s.get(AvailabilitySetting, 1).data["closed_dates"]
    assert closed == {"2026-12-23": "Holidays", "2026-12-24": "Holidays", "2026-12-25": "Holidays"}


def test_several_weekdays_get_the_same_hours_in_one_proposal(fresh_db, monkeypatch):
    from juniper.config import get_settings

    use(
        monkeypatch,
        [[tool("propose_weekly_hours", days=["friday", "monday"], start="09:00", end="13:00")], [text("OK?")]],
    )
    router.handle_admin("Mondays and Fridays 9 to 1")
    with db.session_scope() as s:
        assert s.scalars(select(Conversation)).one().pending_action["summary"] == (
            "Set Monday and Friday pickup hours to 9 am to 1 pm."
        )
    use(monkeypatch, [[tool("confirm_pending_action")], [text("Done.")]])
    router.handle_admin("yes")
    s = get_settings()
    assert s.windows[s.schedule[0]].label == s.windows[s.schedule[4]].label == "9 am to 1 pm"


def test_a_bad_date_refuses_the_whole_proposal(fresh_db, monkeypatch):
    fake = use(
        monkeypatch,
        [[tool("propose_closed_dates", dates=["2026-12-01", "2026-12-25"])], [text("Dec 1 is past.")]],
    )
    router.handle_admin("close Dec 1 and Dec 25")
    assert "Tuesday, December 1 is in the past" in errors(fake)[0]


def test_customer_requests_a_pickup_place_and_the_baker_approves_it(fresh_db, monkeypatch):
    ready_customer()
    use(
        monkeypatch,
        [
            [
                tool(
                    "propose_order",
                    items=ORDER,
                    pickup_date="2026-12-16",
                    pickup_time="15:00",
                    payment_method="cash",
                    location_request="Roswell Area Park",
                )
            ],
            [text("Shall I place it?")],
        ],
    )
    router.handle_inbound(NEW, "2 white loaves wed dec 16 at 3pm, cash, can I get them at Roswell Area Park?")
    with db.session_scope() as s:
        summary = s.scalar(select(Conversation).where(Conversation.phone == NEW)).pending_action["summary"]
        assert "at Roswell Area Park" in summary and "once you confirm, it goes to Jenna for approval" in summary
        assert "Ace Pickleball Club" not in summary
    use(monkeypatch, [[tool("confirm_pending_action")], [text("ignored")]])
    router.handle_inbound(NEW, "yes")
    with db.session_scope() as s:
        order = s.scalars(select(Order)).one()
        ref = order.ref
        assert order.status.value == "PENDING_APPROVAL"
        assert "different pickup location was sent to Jenna for approval" in messages_of(s, NEW)[-1][1]

    fake = use(
        monkeypatch,
        [
            [tool("list_order_approvals")],
            [tool("decide_order_approval", order_ref=ref, approve=True)],
            [text("Approved. Ana was texted.")],
        ],
    )
    router.handle_admin("approve")  # takes effect at once, with no second yes
    assert ref in fake.tool_results[0]["content"]
    with db.session_scope() as s:
        order = s.scalars(select(Order)).one()
        assert order.location == "Roswell Area Park" and order.status.value == "CREATED"
        last = messages_of(s, NEW)[-1][1]
        assert f"order {ref} confirmed" in last and "at Roswell Area Park" in last


def test_welcome_text_names_the_pickup_location(settings):
    from juniper.agents import customer as customer_agent

    assert "Pickup location:\n- Ace Pickleball Club, 1425 Market Blvd Ste 200, Roswell, GA 30076\n" in (
        customer_agent.welcome_text(settings, "Ana Lee")
    )


@pytest.mark.usefixtures("five_day_week")
def test_baker_looks_up_orders_by_the_day_they_were_placed(fresh_db, monkeypatch):
    from juniper.services import orders

    with db.session_scope() as s:
        ana = orders.get_or_create_customer(s, PHONE)
        orders.update_customer_details(s, ana, "customer agent", name="Ana Lee")
        ref = orders.create_order(s, ana, ORDER, date(2026, 12, 18), actor="customer agent").ref
    fake = use(
        monkeypatch,
        [
            [tool("list_orders", created_from="2026-12-13", created_to="2026-12-13")],
            [tool("list_orders", created_to="2026-12-12")],
            [text("One order today.")],
        ],
    )
    router.handle_admin("any orders made today?")
    today, earlier = (json.loads(r["content"]) for r in fake.tool_results)
    assert [o["order_ref"] for o in today["orders"]] == [ref]
    assert today["orders"][0]["created"] == "Sunday, December 13 at 9 am"
    assert earlier["count"] == 0


def test_limited_time_item_leaves_the_menu_when_it_can_no_longer_be_ordered(settings):
    from juniper.agents.customer import welcome_text
    from tests.conftest import local

    line = "- Pumpkin Spice Loaf $20.00 (limited time, last pickup Wednesday, December 30)"
    assert line in welcome_text(settings, "Ana", local(2026, 12, 28, 16, 59))
    # Ordering for Wednesday, December 30 closes on Monday, December 28 at 5 pm.
    after = welcome_text(settings, "Ana", local(2026, 12, 28, 17, 0))
    assert "Pumpkin" not in after
    assert "- Plain Sourdough Loaf $12.00" in after


@pytest.mark.parametrize(
    ("today", "wednesday"),
    [
        ((2026, 12, 25), "2026-12-30"),  # Friday
        ((2026, 12, 29), "2026-12-30"),  # the day before
        ((2026, 12, 30), "2027-01-06"),  # on a Wednesday, next is a week away
    ],
)
def test_next_wednesday_is_the_first_one_after_today(settings, today, wednesday):
    clock.set_now(local(*today, 9, 0))
    line = base.date_context(settings).splitlines()[-1]
    assert line.startswith('"Next"')
    assert f"Wednesday {wednesday}" in line
    assert line.count("Wednesday") == 1


# ---------------------------------------------------------------- the dashboard link


def test_only_the_baker_assistant_knows_the_dashboard_link(fresh_db, monkeypatch, settings):
    prompts = []

    def record(system, *args, **kwargs):
        prompts.append(system)
        return base.AgentReply(text="Hi!")

    monkeypatch.setattr("juniper.agents.baker.run_agent", record)
    monkeypatch.setattr("juniper.agents.customer.run_agent", record)
    router.handle_inbound(get_secrets().baker_phone, "what's the dashboard link?")
    router.handle_inbound(PHONE, "what's the dashboard link?")

    baker_prompt, customer_prompt = prompts
    assert settings.dashboard_url == "https://juniper-ui-production.up.railway.app/"
    assert settings.dashboard_url in baker_prompt
    assert settings.dashboard_url not in customer_prompt


def test_no_dashboard_link_set(settings):
    from dataclasses import replace

    from juniper.agents.baker import dashboard_rule

    assert "no link is set up" in dashboard_rule(replace(settings, dashboard_url=""))
