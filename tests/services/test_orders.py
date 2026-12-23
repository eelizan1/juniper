"""Orders through the service layer: creation, changes, lifecycle, notifications."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from juniper.config import get_secrets
from juniper.models import AuditLog, EmailOutbox, Message, OrderSource, OrderStatus, PaymentStatus
from juniper.services import orders
from juniper.services.rules import RuleError
from juniper.utils import clock
from tests.conftest import local

PHONE = "+15551234567"
WED = date(2026, 12, 16)
MON = date(2026, 12, 14)
BAKER_EMAIL = "junipersourdough@gmail.com"


def test_first_order_requires_name(session):
    c = orders.get_or_create_customer(session, "+15559990000")
    with pytest.raises(RuleError, match="full name before"):
        orders.create_order(session, c, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent")


def test_name_alone_is_enough_while_customer_emails_are_off(session):
    c = orders.get_or_create_customer(session, "+15559990000")
    orders.update_customer_details(session, c, "customer agent", name="Bo Diaz")
    order = orders.create_order(
        session, c, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent"
    )
    assert order.id is not None
    (email,) = session.scalars(select(EmailOutbox)).all()
    assert email.to_address == BAKER_EMAIL and "Email: none" in email.body


def test_first_order_requires_name_and_email_when_customer_emails_are_on(session, customer_emails_on):
    c = orders.get_or_create_customer(session, "+15559990000")
    orders.update_customer_details(session, c, "customer agent", name="Bo Diaz")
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
    assert order.total == Decimal("40.00")
    assert order.pickup_window == "afternoon"
    assert order.status == OrderStatus.CREATED
    assert order.payment_status == PaymentStatus.unpaid
    assert order.ref.startswith("J-")

    emails = session.scalars(select(EmailOutbox)).all()
    assert [e.to_address for e in emails] == [BAKER_EMAIL]  # customer emails are off in config.yaml
    texts = session.scalars(select(Message)).all()
    phones = {m.conversation.phone for m in texts}
    assert PHONE in phones and get_secrets().baker_phone in phones
    actions_logged = [a.action for a in session.scalars(select(AuditLog)).all()]
    assert "order_created" in actions_logged


@pytest.mark.usefixtures("five_day_week")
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
    assert order.total == Decimal("36.00")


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


@pytest.mark.usefixtures("five_day_week")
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
    assert order.total == Decimal("40.00")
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
    assert summary[0]["loaves"]["Garlic Chilli Oil, Scallion and Cheddar (Hot)"] == 2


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
    assert "Total $24.00" in texts[0]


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


def _emails(session):
    return session.scalars(select(EmailOutbox)).all()


def test_baker_gets_order_email_with_details(session, customer):
    order = orders.create_order(
        session,
        customer,
        [{"item_key": "chilli_oil_cheddar", "quantity": 2, "variant": "Hot"}],
        WED,
        actor="customer agent",
        notes="Slice one please",
    )
    (email,) = _emails(session)
    assert email.to_address == BAKER_EMAIL
    assert email.order_id == order.id
    assert email.subject == f"New order {order.ref}: Ana Baker, pickup Wednesday, December 16, 12 pm to 5 pm"
    assert "Customer: Ana Baker" in email.body
    assert "Phone: +15551234567" in email.body
    assert "Email: ana@example.com" in email.body
    assert "2 x Garlic Chilli Oil, Scallion and Cheddar (Hot)  $40.00" in email.body
    assert "Total: $40.00" in email.body
    assert "Notes: Slice one please" in email.body


def test_customer_gets_no_email_when_email_channel_is_off(session, customer, settings):
    assert "email" not in settings.confirmation_channels
    orders.create_order(session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent")
    assert "ana@example.com" not in {e.to_address for e in _emails(session)}


def test_customer_email_comes_back_when_channel_is_on(session, customer, settings, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(orders, "get_settings", lambda: replace(settings, confirmation_channels=("text", "email")))
    orders.create_order(session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent")
    assert sorted(e.to_address for e in _emails(session)) == ["ana@example.com", BAKER_EMAIL]


def test_baker_email_off_when_blank(session, customer, settings, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(orders, "get_settings", lambda: replace(settings, baker_email=""))
    orders.create_order(session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent")
    assert _emails(session) == []


def test_baker_emailed_when_customer_cancels_not_when_she_does(session, customer):
    first = orders.create_order(
        session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent"
    )
    orders.cancel_order(session, first, actor="customer agent", by_customer=True)
    subjects = [e.subject for e in _emails(session)]
    assert len(subjects) == 2
    assert any(s.startswith(f"Order cancelled {first.ref}: Ana Baker") for s in subjects)

    second = orders.create_order(
        session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent"
    )
    orders.cancel_order(session, second, actor="baker", by_customer=False)
    assert len(_emails(session)) == 3  # her own cancellation sends nothing more


def test_failed_email_keeps_the_order(session, customer):
    from juniper.services import messaging

    class Broken:
        def deliver(self, to_address, subject, body):
            raise RuntimeError("Resend is down")

    messaging.set_transports(email=Broken())
    order = orders.create_order(
        session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent"
    )
    assert order.id is not None
    (email,) = _emails(session)
    assert email.status == "failed"
    assert "email_failed" in [a.action for a in session.scalars(select(AuditLog)).all()]


@pytest.mark.usefixtures("five_day_week")
def test_orders_can_be_listed_by_the_local_day_they_were_created(session, customer):
    def place(*when):
        clock.set_now(local(*when))
        return orders.create_order(
            session, customer, [{"item_key": "white_sandwich", "quantity": 1}], date(2026, 12, 18), actor="baker"
        ).ref

    late = place(2026, 12, 13, 23, 30)  # already December 14 in UTC
    early = place(2026, 12, 14, 0, 0)
    last = place(2026, 12, 15, 12, 0)

    def created(start, end):
        return [o.ref for o in orders.list_orders(session, created_from=start, created_to=end)]

    assert created(date(2026, 12, 13), date(2026, 12, 13)) == [late]
    assert created(MON, MON) == [early]
    assert created(MON, None) == [early, last]
    assert created(None, MON) == [late, early]
    assert created(WED, None) == []


# ---------------------------------------------------------------- limited-time items


def test_limited_time_item_ends_after_its_last_pickup_day(session, customer):
    pumpkin = [{"item_key": "pumpkin_spice", "quantity": 1}]
    order = orders.create_order(session, customer, pumpkin, date(2026, 12, 30), actor="customer agent")
    assert order.total == Decimal("20.00")
    with pytest.raises(RuleError, match="last pickup day for it is Wednesday, December 30"):
        orders.create_order(session, customer, pumpkin, date(2027, 1, 6), actor="customer agent")
    with pytest.raises(RuleError, match="last pickup day"):
        orders.change_order(session, order, actor="customer agent", by_customer=True, pickup_date=date(2027, 1, 6))
