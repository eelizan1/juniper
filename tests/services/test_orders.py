"""Orders through the service layer: creation, changes, lifecycle, notifications."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from juniper.config import get_secrets
from juniper.models import AuditLog, EmailOutbox, Message, OrderSource, OrderStatus, PaymentStatus
from juniper.services import orders
from juniper.services.rules import RuleError

PHONE = "+15551234567"
WED = date(2026, 12, 16)
MON = date(2026, 12, 14)


def test_first_order_requires_name_and_email(session):
    c = orders.get_or_create_customer(session, "+15559990000")
    with pytest.raises(RuleError, match="name and email"):
        orders.create_order(session, c, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent")


def test_create_order_prices_notifies_and_audits(session, customer):
    order = orders.create_order(
        session,
        customer,
        [{"item_key": "garlic_rosemary_cheese", "quantity": 2}],
        WED,
        actor="customer agent",
        notes="Slice one please",
        payment_method="venmo",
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
        orders.create_order(
            session, customer, [{"item_key": "white_sandwich", "quantity": 1}], MON, actor="customer agent"
        )


def test_manual_order_may_skip_schedule(session):
    walkup = orders.Customer(name="Market sale")
    session.add(walkup)
    saturday = date(2026, 12, 19)
    order = orders.create_order(
        session,
        walkup,
        [{"item_key": "white_sandwich", "quantity": 3}],
        saturday,
        actor="baker",
        source=OrderSource.manual,
        enforce_schedule=False,
    )
    assert order.pickup_window is None
    assert order.total == Decimal("30.00")


def test_full_lifecycle(session, customer):
    order = orders.create_order(
        session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent"
    )
    orders.set_status(session, order, OrderStatus.IN_PROGRESS, actor="baker")
    with pytest.raises(RuleError):
        orders.cancel_order(session, order, actor="customer agent", by_customer=True)
    orders.set_status(session, order, OrderStatus.COMPLETED, actor="baker")
    orders.mark_paid(session, order, actor="baker", method="cash")
    assert order.status == OrderStatus.COMPLETED
    assert order.payment_status == PaymentStatus.paid
    assert order.payment_method == "cash"
    with pytest.raises(RuleError):
        orders.set_status(session, order, OrderStatus.CANCELLED, actor="baker")


def test_change_order_reprices(session, customer):
    order = orders.create_order(
        session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent"
    )
    orders.change_order(
        session,
        order,
        actor="customer agent",
        by_customer=True,
        items=[{"item_key": "chilli_oil_cheddar", "quantity": 2, "variant": "Mild"}],
        pickup_date=date(2026, 12, 18),
    )
    assert order.total == Decimal("30.00")
    assert order.pickup_window == "evening"


def test_bake_summary(session, customer):
    orders.create_order(
        session,
        customer,
        [
            {"item_key": "chilli_oil_cheddar", "quantity": 2, "variant": "Hot"},
            {"item_key": "white_sandwich", "quantity": 1},
        ],
        WED,
        actor="customer agent",
    )
    summary = orders.bake_summary(session, MON, date(2026, 12, 20))
    assert summary[0]["total"] == 3
    assert summary[0]["loaves"]["Chilli Oil, Green Onion and Cheddar (Hot)"] == 2


def _baker_texts(session):
    from juniper.models import Conversation

    conv = session.scalar(select(Conversation).where(Conversation.phone == get_secrets().baker_phone))
    return [m.body for m in conv.messages] if conv else []


def test_baker_gets_text_for_customer_order(session, customer):
    order = orders.create_order(
        session, customer, [{"item_key": "white_sandwich", "quantity": 2}], WED, actor="customer agent"
    )
    texts = _baker_texts(session)
    assert len(texts) == 1
    assert texts[0].startswith(f"New order {order.ref} from Ana Baker (+15551234567)")
    assert "Total $20.00" in texts[0]


def test_baker_gets_text_for_manual_order(session):
    walkup = orders.Customer(name="Market sale")
    session.add(walkup)
    order = orders.create_order(
        session,
        walkup,
        [{"item_key": "white_sandwich", "quantity": 1}],
        date(2026, 12, 19),
        actor="baker",
        source=OrderSource.manual,
        enforce_schedule=False,
    )
    texts = _baker_texts(session)
    assert len(texts) == 1 and texts[0].startswith(f"New manual order {order.ref} from Market sale")


def test_baker_not_texted_about_her_own_status_change(session, customer):
    order = orders.create_order(
        session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent"
    )
    orders.cancel_order(session, order, actor="baker", by_customer=False)
    assert len(_baker_texts(session)) == 1  # only the new-order text
