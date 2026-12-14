"""Order lifecycle through the service layer and the propose-then-confirm guard."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from juniper import actions, conversations, services
from juniper.config import get_secrets
from juniper.models import AuditLog, EmailOutbox, Message, OrderSource, OrderStatus, PaymentStatus
from juniper.rules import RuleError

PHONE = "+15551234567"
WED = date(2026, 12, 16)
MON = date(2026, 12, 14)


@pytest.fixture
def customer(session):
    c = services.get_or_create_customer(session, PHONE)
    services.update_customer_details(session, c, "customer agent", name="Ana Baker", email="ana@example.com")
    return c


def test_first_order_requires_name_and_email(session):
    c = services.get_or_create_customer(session, "+15559990000")
    with pytest.raises(RuleError, match="name and email"):
        services.create_order(session, c, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent")


def test_create_order_prices_notifies_and_audits(session, customer):
    order = services.create_order(
        session, customer, [{"item_key": "garlic_rosemary_cheese", "quantity": 2}], WED, actor="customer agent",
        notes="Slice one please", payment_method="venmo",
    )
    assert order.total == Decimal("30.00")
    assert order.pickup_window == "afternoon"
    assert order.status == OrderStatus.CREATED
    assert order.payment_status == PaymentStatus.unpaid
    assert order.ref.startswith("J-")

    emails = session.scalars(select(EmailOutbox)).all()
    assert len(emails) == 1 and emails[0].to_address == "ana@example.com"
    texts = session.scalars(select(Message)).all()
    phones = {m.conversation.phone for m in texts}
    assert PHONE in phones and get_secrets().baker_phone in phones
    actions_logged = [a.action for a in session.scalars(select(AuditLog)).all()]
    assert "order_created" in actions_logged


def test_customer_order_rejected_after_cutoff(session, customer):
    with pytest.raises(RuleError, match="closed"):
        services.create_order(session, customer, [{"item_key": "white_sandwich", "quantity": 1}], MON,
                              actor="customer agent")


def test_manual_order_may_skip_schedule(session):
    walkup = services.Customer(name="Market sale")
    session.add(walkup)
    saturday = date(2026, 12, 19)
    order = services.create_order(session, walkup, [{"item_key": "white_sandwich", "quantity": 3}], saturday,
                                  actor="baker", source=OrderSource.manual, enforce_schedule=False)
    assert order.pickup_window is None
    assert order.total == Decimal("30.00")


def test_full_lifecycle(session, customer):
    order = services.create_order(session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED,
                                  actor="customer agent")
    services.set_status(session, order, OrderStatus.IN_PROGRESS, actor="baker")
    with pytest.raises(RuleError):
        services.cancel_order(session, order, actor="customer agent", by_customer=True)
    services.set_status(session, order, OrderStatus.COMPLETED, actor="baker")
    services.mark_paid(session, order, actor="baker", method="cash")
    assert order.status == OrderStatus.COMPLETED
    assert order.payment_status == PaymentStatus.paid
    assert order.payment_method == "cash"
    with pytest.raises(RuleError):
        services.set_status(session, order, OrderStatus.CANCELLED, actor="baker")


def test_change_order_reprices(session, customer):
    order = services.create_order(session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED,
                                  actor="customer agent")
    services.change_order(session, order, actor="customer agent", by_customer=True,
                          items=[{"item_key": "chilli_oil_cheddar", "quantity": 2, "variant": "Mild"}],
                          pickup_date=date(2026, 12, 18))
    assert order.total == Decimal("30.00")
    assert order.pickup_window == "evening"


def test_confirm_requires_a_later_reply(session, customer):
    conv = conversations.get_or_create_conversation(session, PHONE)
    conversations.record_inbound(session, PHONE, "2 white loaves for Wednesday please")
    actions.propose(session, conv, "place_order",
                    {"items": [{"item_key": "white_sandwich", "quantity": 2}], "pickup_date": WED.isoformat()},
                    "New order")
    # Same turn: the model tries to confirm without the customer's yes.
    with pytest.raises(RuleError, match="not replied"):
        actions.confirm(session, conv, "customer agent")
    conversations.record_inbound(session, PHONE, "yes")
    result = actions.confirm(session, conv, "customer agent")
    assert result["status"] == "done"
    order = services.find_order(session, result["order_ref"])
    assert order.total == Decimal("20.00")
    assert conv.pending_action is None


def test_customer_cannot_touch_someone_elses_order(session, customer):
    order = services.create_order(session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED,
                                  actor="customer agent")
    other = "+15550009999"
    conv = conversations.get_or_create_conversation(session, other)
    conversations.record_inbound(session, other, "cancel it")
    actions.propose(session, conv, "cancel_order", {"order_ref": order.ref}, "Cancel")
    conversations.record_inbound(session, other, "yes")
    with pytest.raises(RuleError, match="No order"):
        actions.confirm(session, conv, "customer agent")
    assert order.status == OrderStatus.CREATED


def test_baker_number_routes_to_baker():
    from juniper.models import ConversationRole

    assert conversations.role_for_phone(get_secrets().baker_phone) == ConversationRole.baker
    assert conversations.role_for_phone("(555) 123-4567") == ConversationRole.customer


def test_bake_summary(session, customer):
    services.create_order(session, customer, [{"item_key": "chilli_oil_cheddar", "quantity": 2, "variant": "Hot"},
                                              {"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent")
    summary = services.bake_summary(session, MON, date(2026, 12, 20))
    assert summary[0]["total"] == 3
    assert summary[0]["loaves"]["Chilli Oil, Green Onion and Cheddar (Hot)"] == 2


def _baker_texts(session):
    from juniper.models import Conversation

    conv = session.scalar(select(Conversation).where(Conversation.phone == get_secrets().baker_phone))
    return [m.body for m in conv.messages] if conv else []


def test_baker_gets_text_for_customer_order(session, customer):
    order = services.create_order(session, customer, [{"item_key": "white_sandwich", "quantity": 2}], WED,
                                  actor="customer agent")
    texts = _baker_texts(session)
    assert len(texts) == 1
    assert texts[0].startswith(f"New order {order.ref} from Ana Baker (+15551234567)")
    assert "Total $20.00" in texts[0]


def test_baker_gets_text_for_manual_order(session):
    walkup = services.Customer(name="Market sale")
    session.add(walkup)
    order = services.create_order(session, walkup, [{"item_key": "white_sandwich", "quantity": 1}],
                                  date(2026, 12, 19), actor="baker", source=OrderSource.manual,
                                  enforce_schedule=False)
    texts = _baker_texts(session)
    assert len(texts) == 1 and texts[0].startswith(f"New manual order {order.ref} from Market sale")


def test_baker_not_texted_about_her_own_status_change(session, customer):
    order = services.create_order(session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED,
                                  actor="customer agent")
    services.cancel_order(session, order, actor="baker", by_customer=False)
    assert len(_baker_texts(session)) == 1  # only the new-order text


def test_confirmed_actions_are_remembered_for_later_turns(session, customer):
    order = services.create_order(session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED,
                                  actor="customer agent")
    baker = get_secrets().baker_phone
    conv = conversations.get_or_create_conversation(session, baker)
    conversations.record_inbound(session, baker, "move it to in progress")
    actions.propose(session, conv, "set_status", {"order_ref": order.ref, "status": "IN_PROGRESS"},
                    f"Move order {order.ref} to IN_PROGRESS.")
    assert actions.recent_done(session, conv) == []
    conversations.record_inbound(session, baker, "confirm")
    actions.confirm(session, conv, "baker agent")
    done = actions.recent_done(session, conv)
    assert len(done) == 1 and f"Move order {order.ref} to IN_PROGRESS." in done[0]
