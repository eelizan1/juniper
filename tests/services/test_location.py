"""Pickup location: the usual place, and customer requests for another place that the baker decides on."""

from datetime import date, time

import pytest
from sqlalchemy import select

from juniper.config import get_secrets
from juniper.models import LocationStatus, Message, Order, OrderSource, OrderStatus
from juniper.services import actions, conversations, orders
from juniper.services.rules import RuleError

PHONE = "+15551234567"
WED = date(2026, 12, 16)
ACE = "Ace Pickleball Club, 1425 Market Blvd Ste 200, Roswell, GA 30076"
PARK = "Roswell Area Park, 10495 Woodstock Rd"
LOAF = [{"item_key": "white_sandwich", "quantity": 1}]


def texts_to(session, phone):
    return [
        m.body
        for m in session.scalars(select(Message).order_by(Message.sent_at))
        if m.conversation.phone == phone and m.direction.value == "outbound"
    ]


def test_config_has_the_usual_location(settings):
    assert settings.pickup_location_name == "Ace Pickleball Club"
    assert settings.pickup_location == ACE


def test_confirmation_names_the_usual_location(session, customer):
    orders.create_order(session, customer, LOAF, WED, actor="customer agent")
    (text,) = texts_to(session, PHONE)
    assert f"at {ACE}." in text
    assert "asked to pick up" not in text
    assert session.scalars(select(Order)).one().location == ACE  # stored on the order


def test_customer_request_waits_for_the_baker(session, customer):
    order = orders.create_order(session, customer, LOAF, WED, actor="customer agent", location_request=PARK)
    assert order.status == OrderStatus.PENDING_APPROVAL
    assert order.location_status == LocationStatus.pending
    assert order.location == ACE  # unchanged until the baker approves
    (text,) = texts_to(session, PHONE)
    assert f"at {PARK}." in text and ACE not in text
    assert "Your request for a different pickup location was sent to Jenna for approval" in text
    assert "not confirmed yet" in text
    baker_text = texts_to(session, get_secrets().baker_phone)[-1]
    assert f"Special request: pickup at {PARK}" in baker_text and baker_text.count("approve or decline") == 1
    assert [o.ref for o in orders.pending_approvals(session)] == [order.ref]
    assert orders.pending_location_requests(session) == []


def test_approving_confirms_the_order_at_the_new_place(session, customer, settings):
    order = orders.create_order(session, customer, LOAF, WED, actor="customer agent", location_request=PARK)
    orders.decide_order_approval(session, order, approve=True, actor="baker", note="I'll be in the lot")
    assert order.status == OrderStatus.CREATED and order.location_status == LocationStatus.approved
    assert orders.location_text(settings, order) == PARK
    last = texts_to(session, PHONE)[-1]
    assert f"order {order.ref} confirmed" in last and f"at {PARK}" in last and "I'll be in the lot" in last


def test_declining_a_new_order_cancels_it(session, customer):
    order = orders.create_order(session, customer, LOAF, WED, actor="customer agent", location_request=PARK)
    orders.decide_order_approval(session, order, approve=False, actor="baker")
    assert order.status == OrderStatus.CANCELLED and order.location_status == LocationStatus.declined
    assert "cancelled" in texts_to(session, PHONE)[-1]


def test_declining_a_new_place_keeps_a_confirmed_order(session, customer):
    order = orders.create_order(session, customer, LOAF, WED, actor="customer agent")
    orders.change_order(session, order, actor="customer agent", by_customer=True, location_request=PARK)
    assert order.status == OrderStatus.PENDING_APPROVAL
    orders.decide_order_approval(session, order, approve=False, actor="baker")
    assert order.status == OrderStatus.CREATED and order.location == ACE and order.pickup_date == WED
    last = texts_to(session, PHONE)[-1]
    assert f"can't do pickup on Wednesday, December 16, 12 pm to 5 pm at {PARK}" in last
    assert f"still confirmed for Wednesday, December 16, 12 pm to 5 pm at {ACE}" in last


def test_one_answer_covers_date_and_place(session, customer):
    friday = date(2026, 12, 18)
    order = orders.create_order(
        session,
        customer,
        LOAF,
        friday,
        actor="customer agent",
        pickup_time=time(14),
        location_request=PARK,
        special_pickup=True,
    )
    assert "different pickup date and location was sent to Jenna" in texts_to(session, PHONE)[-1]
    # Answering through the location question settles the whole order too.
    orders.decide_location_request(session, order, approve=True, actor="baker")
    assert (order.status, order.location, order.pickup_date) == (OrderStatus.CREATED, PARK, friday)
    assert orders.pending_approvals(session) == []


def _older_confirmed_order_with_a_request(session, customer):
    """As saved before a location request held the whole order."""
    order = orders.create_order(session, customer, LOAF, WED, actor="customer agent", location_request=PARK)
    order.status = OrderStatus.CREATED
    session.flush()
    assert [o.ref for o in orders.pending_location_requests(session)] == [order.ref]
    return order


def test_older_request_approved(session, customer, settings):
    order = _older_confirmed_order_with_a_request(session, customer)
    orders.decide_location_request(session, order, approve=True, actor="baker", note="I'll be in the lot")
    assert orders.location_text(settings, order) == PARK
    last = texts_to(session, PHONE)[-1]
    assert f"approved pickup at {PARK} for order {order.ref}" in last and "I'll be in the lot" in last
    with pytest.raises(RuleError, match="no pickup location request"):
        orders.decide_location_request(session, order, approve=False, actor="baker")


def test_older_request_declined_keeps_the_usual_location(session, customer):
    order = _older_confirmed_order_with_a_request(session, customer)
    orders.decide_location_request(session, order, approve=False, actor="baker")
    assert order.status == OrderStatus.CREATED and order.location == ACE
    assert f"Pickup stays at {ACE}" in texts_to(session, PHONE)[-1]


def test_customer_can_request_on_an_existing_order_and_drop_it(session, customer, settings):
    order = orders.create_order(session, customer, LOAF, WED, actor="customer agent")
    orders.change_order(session, order, actor="customer agent", by_customer=True, location_request=PARK)
    assert order.location_pending
    orders.change_order(session, order, actor="customer agent", by_customer=True, location_request="")
    assert order.location_request is None and order.location_status is None and order.location == ACE
    assert order.status == OrderStatus.CREATED  # nothing left to approve
    assert orders.location_text(settings, order) == ACE


def test_a_new_request_after_approval_needs_approval_again(session, customer):
    order = orders.create_order(session, customer, LOAF, WED, actor="customer agent", location_request=PARK)
    orders.decide_location_request(session, order, approve=True, actor="baker")
    orders.change_order(session, order, actor="customer agent", by_customer=True, location_request=PARK)
    assert order.location_status == LocationStatus.approved  # same place again: answer stands
    orders.change_order(session, order, actor="customer agent", by_customer=True, location_request="Main St Library")
    assert order.location_pending


def test_baker_sets_a_place_without_approval(session, customer, settings):
    walkup = orders.Customer(name="Market sale")
    session.add(walkup)
    order = orders.create_order(
        session,
        walkup,
        LOAF,
        date(2026, 12, 19),
        actor="baker",
        source=OrderSource.manual,
        enforce_schedule=False,
        location_request="Farmers market",
    )
    assert orders.location_text(settings, order) == "Farmers market"
    mine = orders.create_order(session, customer, LOAF, WED, actor="customer agent")
    orders.change_order(session, mine, actor="baker", by_customer=False, location_request=PARK)
    assert mine.location_status == LocationStatus.approved


def test_location_request_must_be_a_real_place(session, customer):
    with pytest.raises(RuleError, match="address or place"):
        orders.create_order(session, customer, LOAF, WED, actor="customer agent", location_request=" x ")


def test_baker_decides_through_propose_then_confirm(session, customer):
    order = orders.create_order(session, customer, LOAF, WED, actor="customer agent", location_request=PARK)
    baker = get_secrets().baker_phone
    conv = conversations.get_or_create_conversation(session, baker)
    conversations.record_inbound(session, baker, "approve the park pickup")
    actions.propose(session, conv, "location_decision", {"order_ref": order.ref, "approve": True}, "Approve")
    conversations.record_inbound(session, baker, "yes")
    result = actions.confirm(session, conv, "baker agent")
    assert result["location_status"] == "approved"
    assert order.location == PARK
