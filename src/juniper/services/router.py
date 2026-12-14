"""Inbound message entry point. The simulator calls this today; a Twilio webhook will later.

The sender's phone number decides the role: the baker's registered number goes to the
baker agent, every other number is a customer (new numbers become new customers).
"""

from __future__ import annotations

import logging

from juniper.agents import baker as baker_agent
from juniper.agents import customer as customer_agent
from juniper.agents.base import AgentUnavailable
from juniper.models import ConversationRole
from juniper.models.database import session_scope
from juniper.services import conversations, orders
from juniper.utils.phone import normalize_phone

log = logging.getLogger("juniper.router")

CUSTOMER_FALLBACK = "Thanks for your message! I've passed it to the baker and she'll text you back soon."


def handle_inbound(phone: str, body: str) -> str | None:
    """Store an inbound text, run the right agent and send its reply. Returns the reply text."""
    phone = normalize_phone(phone)
    body = (body or "").strip()
    if not body:
        return None

    with session_scope() as session:
        conv = conversations.get_or_create_conversation(session, phone)
        conversations.record_inbound(session, phone, body)
        role = conv.role
        if role == ConversationRole.customer:
            customer = orders.get_or_create_customer(session, phone)
            if conv.handoff:
                who = customer.name or phone
                orders.alert_baker(session, f"Text from {who} ({phone}): {body}")
                return None

    error: Exception | None = None
    try:
        with session_scope() as session:
            conv = conversations.get_or_create_conversation(session, phone)
            agent = baker_agent if role == ConversationRole.baker else customer_agent
            result = agent.respond(session, conv)
            if result.text:
                msg = conversations.send_text(session, phone, result.text, author="agent")
                msg.tools_used = result.tools_used or None
            return result.text or None
    except AgentUnavailable as exc:
        error = exc
    except Exception as exc:  # a bug or database problem: never leave the sender hanging
        log.exception("Agent turn failed")
        error = exc

    with session_scope() as session:
        if role == ConversationRole.baker:
            reply = f"Sorry, something went wrong on my side ({error}). Nothing was changed by that last request."
        else:
            reply = CUSTOMER_FALLBACK
            orders.set_handoff(session, phone, True, actor="system", reason=str(error))
            customer = orders.get_or_create_customer(session, phone)
            orders.alert_baker(
                session, f"Handoff: Juniper could not answer {customer.name or phone} ({phone}). Their message: {body}"
            )
        conversations.send_text(session, phone, reply, author="system")
        return reply
