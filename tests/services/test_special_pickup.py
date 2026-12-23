"""Special pickups: a customer's order outside the regular days and hours waits for the baker's approval."""

from datetime import date, time

import pytest
from sqlalchemy import select

from juniper.config import get_secrets
from juniper.models import EmailOutbox, Message, OrderSource, OrderStatus
from juniper.services import actions, conversations, orders, rules
from juniper.services.rules import RuleError
from juniper.utils import clock
from tests.conftest import PHONE, local

# Regular pickup is Wednesday 12 to 5 pm, ordered before Monday 5 pm. Now is Sunday, December 13.
WED, FRI = date(2026, 12, 16), date(2026, 12, 18)
TWO, SIX = time(14, 0), time(18, 0)
AGENT = "customer agent"


def loaves(n=1):
    return [{"item_key": "white_sandwich", "quantity": n}]


def texts_to(session, phone=PHONE):
    return [
        m.body
        for m in session.scalars(select(Message).order_by(Message.sent_at))
        if m.conversation.phone == phone and m.direction.value == "outbound"
    ]


def request(session, customer, day=FRI, at=TWO, n=1):
    return orders.create_order(
        session, customer, loaves(n), day, actor=AGENT, pickup_time=at, special_pickup=True, payment_method="cash"
    )


def move(session, order, day=FRI, at=TWO, **kw):
    return orders.change_order(
        session, order, actor=AGENT, by_customer=True, pickup_date=day, pickup_time=at, special_pickup=True, **kw
    )


def test_another_day_waits_for_the_baker(session, customer):
    order = request(session, customer)
    assert order.status == OrderStatus.PENDING_APPROVAL
    (text,) = texts_to(session)
    assert "Your request for a different pickup date was sent to Jenna for approval, so it is not confirmed yet" in text
    assert "loaves need" not in text
    baker = texts_to(session, get_secrets().baker_phone)[-1]
    assert "Friday, December 18 at 2 pm" in baker and "outside your regular hours (Wednesday, 12 pm to 5 pm)" in baker
    assert "approve or decline" in baker and "over the usual" not in baker
    email = session.scalars(select(EmailOutbox)).one()
    assert "needing your approval (special pickup day)" in email.subject
    assert [o.ref for o in orders.pending_approvals(session)] == [order.ref]


def test_another_time_on_a_regular_day_waits_too(session, customer, settings):
    order = request(session, customer, WED, SIX)
    assert order.status == OrderStatus.PENDING_APPROVAL
    assert orders.approval_reasons(settings, order) == ["special pickup time"]


def test_a_regular_pickup_never_waits(session, customer):
    assert request(session, customer, WED, TWO).status == OrderStatus.CREATED


def test_approving_confirms(session, customer):
    order = request(session, customer)
    orders.decide_order_approval(session, order, approve=True, actor="baker")
    assert order.status == OrderStatus.CREATED and order.pickup_date == FRI
    assert f"order {order.ref} confirmed" in texts_to(session)[-1]


def test_declining_a_new_order_cancels_it(session, customer):
    order = request(session, customer)
    orders.decide_order_approval(session, order, approve=False, actor="baker", note="Away on Friday")
    assert order.status == OrderStatus.CANCELLED
    assert "can't take order" in texts_to(session)[-1] and "Away on Friday" in texts_to(session)[-1]


def test_declining_a_move_keeps_the_confirmed_pickup(session, customer):
    order = orders.create_order(session, customer, loaves(), WED, actor=AGENT, pickup_time=TWO)
    move(session, order)
    assert order.status == OrderStatus.PENDING_APPROVAL
    orders.decide_order_approval(session, order, approve=False, actor="baker")
    assert order.status == OrderStatus.CREATED
    assert (order.pickup_date, order.pickup_time, order.pickup_window) == (WED, TWO, "afternoon")
    assert order.pickup_before_request is None
    last = texts_to(session)[-1]
    assert "can't do pickup on Friday, December 18 at 2 pm" in last
    assert "still confirmed for Wednesday, December 16 at 2 pm" in last


def test_a_declined_move_never_confirms_a_bigger_order(session, customer):
    order = orders.create_order(session, customer, loaves(), WED, actor=AGENT, pickup_time=TWO)
    move(session, order)
    orders.change_order(session, order, actor=AGENT, by_customer=True, items=loaves(14))
    orders.decide_order_approval(session, order, approve=False, actor="baker")
    assert order.status == OrderStatus.CANCELLED


def test_moving_back_to_a_regular_pickup_confirms(session, customer):
    order = request(session, customer)
    orders.change_order(session, order, actor=AGENT, by_customer=True, pickup_date=WED)
    assert order.status == OrderStatus.CREATED


def test_other_changes_keep_an_approved_special_pickup(session, customer):
    order = request(session, customer)
    orders.decide_order_approval(session, order, approve=True, actor="baker")
    orders.change_order(session, order, actor=AGENT, by_customer=True, items=loaves(2))
    assert order.status == OrderStatus.CREATED and order.pickup_date == FRI


def test_an_approved_special_pickup_has_a_change_deadline(session, customer, settings):
    order = request(session, customer)
    orders.decide_order_approval(session, order, approve=True, actor="baker")
    clock.set_now(local(2026, 12, 17, 9))
    with pytest.raises(RuleError, match="deadline"):
        orders.cancel_order(session, order, actor=AGENT, by_customer=True)


def test_what_cannot_be_requested(session, customer, settings):
    with pytest.raises(RuleError, match="not a pickup day"):  # not asked for as a special request
        orders.create_order(session, customer, loaves(), FRI, actor=AGENT, pickup_time=TWO)
    with pytest.raises(RuleError, match="what time"):
        request(session, customer, at=None)
    with pytest.raises(RuleError, match="too soon"):
        request(session, customer, day=date(2026, 12, 13))
    # A special time does not get around a regular day's order deadline.
    assert not rules.check_special_pickup(settings, WED, SIX, local(2026, 12, 14, 17)).ok


def test_the_baker_enters_any_day_without_approval(session, customer):
    order = orders.create_order(
        session, customer, loaves(), FRI, actor="baker", source=OrderSource.manual, enforce_schedule=False
    )
    assert order.status == OrderStatus.CREATED


def test_customer_and_baker_through_propose_then_confirm(session, customer):
    from juniper.agents import baker as baker_agent
    from juniper.agents import customer as customer_agent

    conv = conversations.get_or_create_conversation(session, PHONE)
    conversations.record_inbound(session, PHONE, "can I pick up Friday Dec 18 at 2?")
    tools = {t.name: t for t in customer_agent.build_tools(session, conv)}
    check = tools["check_pickup_date"].handler(date=FRI.isoformat())
    assert check["by_request"] is True and "open_pickup_dates" not in check  # nothing to recite
    summary = tools["propose_order"].handler(
        items=loaves(), pickup_date=FRI.isoformat(), pickup_time="14:00", payment_method="cash"
    )["summary"]
    assert "once you confirm, it goes to Jenna for approval" in summary
    conversations.record_inbound(session, PHONE, "yes")
    result = actions.confirm(session, conv, AGENT)
    assert result["status"] == "waiting_for_baker_approval"

    phone = get_secrets().baker_phone
    baker_conv = conversations.get_or_create_conversation(session, phone)
    conversations.record_inbound(session, phone, "approve it")
    baker_tools = {t.name: t for t in baker_agent.build_tools(session, baker_conv)}
    assert baker_tools["list_order_approvals"].handler()["count"] == 1
    done = baker_tools["decide_order_approval"].handler(order_ref=result["order_ref"], approve=True)
    assert done["order_status"] == "CREATED" and baker_conv.pending_action is None
    assert "confirmed" in texts_to(session)[-1]
    assert actions.recent_done(session, baker_conv)[-1].endswith(f"Approved {result['order_ref']} (Ana Baker).")


def test_a_bare_answer_with_two_waiting_asks_which(session, customer):
    from juniper.agents import baker as baker_agent

    first, second = request(session, customer), request(session, customer, WED, SIX)
    phone = get_secrets().baker_phone
    conv = conversations.get_or_create_conversation(session, phone)
    decide = {t.name: t for t in baker_agent.build_tools(session, conv)}["decide_order_approval"].handler
    conversations.record_inbound(session, phone, "Approve!")
    with pytest.raises(RuleError, match="Ask her which one"):
        decide(order_ref=first.ref, approve=True)
    assert first.status == second.status == OrderStatus.PENDING_APPROVAL
    clock.set_now(local(2026, 12, 13, 9, 1))
    conversations.record_inbound(session, phone, "decline the Friday one")
    decide(order_ref=first.ref, approve=False)
    assert (first.status, second.status) == (OrderStatus.CANCELLED, OrderStatus.PENDING_APPROVAL)
