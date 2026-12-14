"""The propose-then-confirm guard on agent actions."""

from datetime import date
from decimal import Decimal

import pytest

from juniper.config import get_secrets
from juniper.models import OrderStatus
from juniper.services import actions, conversations, orders
from juniper.services.rules import RuleError

PHONE = "+15551234567"
WED = date(2026, 12, 16)
MON = date(2026, 12, 14)


def test_confirm_requires_a_later_reply(session, customer):
    conv = conversations.get_or_create_conversation(session, PHONE)
    conversations.record_inbound(session, PHONE, "2 white loaves for Wednesday please")
    actions.propose(
        session,
        conv,
        "place_order",
        {"items": [{"item_key": "white_sandwich", "quantity": 2}], "pickup_date": WED.isoformat()},
        "New order",
    )
    # Same turn: the model tries to confirm without the customer's yes.
    with pytest.raises(RuleError, match="not replied"):
        actions.confirm(session, conv, "customer agent")
    conversations.record_inbound(session, PHONE, "yes")
    result = actions.confirm(session, conv, "customer agent")
    assert result["status"] == "done"
    order = orders.find_order(session, result["order_ref"])
    assert order.total == Decimal("20.00")
    assert conv.pending_action is None


def test_customer_cannot_touch_someone_elses_order(session, customer):
    order = orders.create_order(
        session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent"
    )
    other = "+15550009999"
    conv = conversations.get_or_create_conversation(session, other)
    conversations.record_inbound(session, other, "cancel it")
    actions.propose(session, conv, "cancel_order", {"order_ref": order.ref}, "Cancel")
    conversations.record_inbound(session, other, "yes")
    with pytest.raises(RuleError, match="No order"):
        actions.confirm(session, conv, "customer agent")
    assert order.status == OrderStatus.CREATED


def test_confirmed_actions_are_remembered_for_later_turns(session, customer):
    order = orders.create_order(
        session, customer, [{"item_key": "white_sandwich", "quantity": 1}], WED, actor="customer agent"
    )
    baker = get_secrets().baker_phone
    conv = conversations.get_or_create_conversation(session, baker)
    conversations.record_inbound(session, baker, "move it to in progress")
    actions.propose(
        session,
        conv,
        "set_status",
        {"order_ref": order.ref, "status": "IN_PROGRESS"},
        f"Move order {order.ref} to IN_PROGRESS.",
    )
    assert actions.recent_done(session, conv) == []
    conversations.record_inbound(session, baker, "confirm")
    actions.confirm(session, conv, "baker agent")
    done = actions.recent_done(session, conv)
    assert len(done) == 1 and f"Move order {order.ref} to IN_PROGRESS." in done[0]
