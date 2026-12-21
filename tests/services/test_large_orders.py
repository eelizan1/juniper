"""Large orders: a customer order over orders.approval_loaf_threshold loaves waits for the baker's approval."""

from dataclasses import replace
from datetime import date

import pytest
from sqlalchemy import select

from juniper.config import get_secrets
from juniper.models import Message, OrderSource, OrderStatus
from juniper.services import actions, conversations, orders, rules
from juniper.services.rules import RuleError

PHONE = "+15551234567"
WED = date(2026, 12, 16)


def loaves(n):
    return [{"item_key": "white_sandwich", "quantity": n}]


def texts_to(session, phone):
    return [
        m.body
        for m in session.scalars(select(Message).order_by(Message.sent_at))
        if m.conversation.phone == phone and m.direction.value == "outbound"
    ]


def test_threshold_comes_from_config(settings):
    assert settings.approval_loaf_threshold == 10
    assert not rules.needs_approval(settings, 10)
    assert rules.needs_approval(settings, 11)
    assert not rules.needs_approval(replace(settings, approval_loaf_threshold=None), 50)


def test_ten_loaves_go_through_as_usual(session, customer):
    order = orders.create_order(session, customer, loaves(10), WED, actor="customer agent")
    assert order.status == OrderStatus.CREATED
    assert "confirmed" in texts_to(session, PHONE)[-1]


def test_eleven_loaves_wait_for_the_baker(session, customer):
    order = orders.create_order(session, customer, loaves(11), WED, actor="customer agent")
    assert order.status == OrderStatus.PENDING_APPROVAL
    (text,) = texts_to(session, PHONE)
    assert "not confirmed yet" in text and "Jenna's approval" in text and "confirmed." not in text
    baker_text = texts_to(session, get_secrets().baker_phone)[-1]
    assert "11 loaves" in baker_text and "approve or decline" in baker_text
    assert [o.ref for o in orders.pending_approvals(session)] == [order.ref]
    # Not on the bake list until she approves.
    assert orders.bake_summary(session, WED, WED) == []


def test_approving_confirms_and_texts_the_customer(session, customer):
    order = orders.create_order(session, customer, loaves(12), WED, actor="customer agent")
    orders.decide_order_approval(session, order, approve=True, actor="baker", note="See you Wednesday")
    assert order.status == OrderStatus.CREATED
    last = texts_to(session, PHONE)[-1]
    assert f"order {order.ref} confirmed" in last and "See you Wednesday" in last
    assert orders.pending_approvals(session) == []
    assert orders.bake_summary(session, WED, WED)[0]["total"] == 12
    with pytest.raises(RuleError, match="not waiting for approval"):
        orders.decide_order_approval(session, order, approve=False, actor="baker")


def test_declining_cancels_and_texts_the_customer(session, customer):
    order = orders.create_order(session, customer, loaves(12), WED, actor="customer agent")
    orders.decide_order_approval(session, order, approve=False, actor="baker", note="Too many for one bake")
    assert order.status == OrderStatus.CANCELLED
    last = texts_to(session, PHONE)[-1]
    assert "can't take order" in last and "cancelled" in last and "Too many for one bake" in last


def test_baker_orders_never_wait(session, customer):
    order = orders.create_order(
        session, customer, loaves(20), WED, actor="baker", source=OrderSource.manual, enforce_schedule=False
    )
    assert order.status == OrderStatus.CREATED


def test_customer_change_above_the_threshold_waits_again(session, customer):
    order = orders.create_order(session, customer, loaves(4), WED, actor="customer agent")
    orders.change_order(session, order, actor="customer agent", by_customer=True, items=loaves(14))
    assert order.status == OrderStatus.PENDING_APPROVAL
    assert "not confirmed yet" in texts_to(session, PHONE)[-1]
    # Dropping back to the usual size confirms it without her.
    orders.change_order(session, order, actor="customer agent", by_customer=True, items=loaves(6))
    assert order.status == OrderStatus.CREATED
    assert f"order {order.ref} confirmed" in texts_to(session, PHONE)[-1]


def test_an_approved_order_keeps_its_ok_unless_it_grows(session, customer):
    order = orders.create_order(session, customer, loaves(12), WED, actor="customer agent")
    orders.decide_order_approval(session, order, approve=True, actor="baker")
    orders.change_order(session, order, actor="customer agent", by_customer=True, items=loaves(11))
    assert order.status == OrderStatus.CREATED
    orders.change_order(session, order, actor="customer agent", by_customer=True, items=loaves(15))
    assert order.status == OrderStatus.PENDING_APPROVAL


def test_customer_can_cancel_while_waiting(session, customer):
    order = orders.create_order(session, customer, loaves(12), WED, actor="customer agent")
    orders.cancel_order(session, order, actor="customer agent", by_customer=True)
    assert order.status == OrderStatus.CANCELLED


def test_moving_to_created_from_the_dashboard_approves(session, customer):
    order = orders.create_order(session, customer, loaves(12), WED, actor="customer agent")
    orders.set_status(session, order, OrderStatus.CREATED, actor="baker")
    assert order.status == OrderStatus.CREATED
    assert "confirmed" in texts_to(session, PHONE)[-1]


def test_customer_places_a_large_order_through_propose_then_confirm(session, customer):
    conv = conversations.get_or_create_conversation(session, PHONE)
    conversations.record_inbound(session, PHONE, "12 white loaves wed")
    actions.propose(
        session,
        conv,
        "place_order",
        {"items": loaves(12), "pickup_date": WED.isoformat(), "pickup_time": "13:00", "payment_method": "cash"},
        "New order",
    )
    conversations.record_inbound(session, PHONE, "yes 12 is right")
    result = actions.confirm(session, conv, "customer agent")
    assert result["status"] == "waiting_for_baker_approval"


def test_baker_decides_through_propose_then_confirm(session, customer):
    order = orders.create_order(session, customer, loaves(12), WED, actor="customer agent")
    baker = get_secrets().baker_phone
    conv = conversations.get_or_create_conversation(session, baker)
    conversations.record_inbound(session, baker, "approve it")
    actions.propose(session, conv, "order_approval", {"order_ref": order.ref, "approve": True}, "Approve")
    conversations.record_inbound(session, baker, "yes")
    result = actions.confirm(session, conv, "baker agent")
    assert result["order_status"] == "CREATED"


def test_customer_read_back_asks_to_check_the_amount(session, customer):
    from juniper.agents import customer as customer_agent

    conv = conversations.get_or_create_conversation(session, PHONE)
    tools = {t.name: t for t in customer_agent.build_tools(session, conv)}
    propose = tools["propose_order"].handler
    args = {"pickup_date": WED.isoformat(), "pickup_time": "13:00", "payment_method": "cash"}
    big = propose(items=loaves(11), **args)["summary"]
    assert "That is 11 loaves" in big and "double-check" in big and "Jenna's approval" in big
    usual = propose(items=loaves(10), **args)["summary"]
    assert "double-check" not in usual
