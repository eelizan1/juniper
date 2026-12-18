"""Inbound message entry point. The simulator calls this today; a Twilio webhook will later.

The sender's phone number decides the role: the baker's registered number goes to the
baker agent, every other number is a customer (new numbers become new customers).
handle_admin is the baker's Admin assistant chat in the demo UI: the same baker agent with its own
conversation, whose replies are stored but never texted.
"""

from __future__ import annotations

import logging

from juniper.agents import baker as baker_agent
from juniper.agents import customer as customer_agent
from juniper.agents.base import AgentUnavailable
from juniper.config import get_settings
from juniper.models import ConversationRole, Direction
from juniper.models.database import session_scope
from juniper.services import conversations, orders
from juniper.utils.phone import normalize_phone

log = logging.getLogger("juniper.router")

BAKER_FALLBACK = "Sorry, something went wrong on my side ({error}). Nothing was changed by that last request."
CUSTOMER_FALLBACK = "Thanks for your message! I've passed it to the baker and she'll text you back soon."


def with_opt_in_notice(text: str) -> str:
    """The first reply to a new customer number ends with the SMS disclosure from the carrier registration."""
    return f"{text}\n\n{get_settings().sms_opt_in_notice}"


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
        # Decided before anything is sent: no outbound message yet means this is our first reply.
        first_reply = role == ConversationRole.customer and conversations.outbound_count(session, conv) == 0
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
            if not result.text:
                return None
            reply = with_opt_in_notice(result.text) if first_reply else result.text
            msg = conversations.send_text(session, phone, reply, author="agent")
            msg.tools_used = result.tools_used or None
            return reply
    except AgentUnavailable as exc:
        error = exc
    except Exception as exc:  # a bug or database problem: never leave the sender hanging
        log.exception("Agent turn failed")
        error = exc

    with session_scope() as session:
        if role == ConversationRole.baker:
            reply = BAKER_FALLBACK.format(error=error)
        else:
            reply = with_opt_in_notice(CUSTOMER_FALLBACK) if first_reply else CUSTOMER_FALLBACK
            orders.set_handoff(session, phone, True, actor="system", reason=str(error))
            customer = orders.get_or_create_customer(session, phone)
            orders.alert_baker(
                session, f"Handoff: Juniper could not answer {customer.name or phone} ({phone}). Their message: {body}"
            )
        conversations.send_text(session, phone, reply, author="system")
        return reply


def handle_admin(body: str) -> str | None:
    """Store a message from the Admin assistant tab, run the baker agent on that chat and store its reply.

    Same agent, tools and confirm rule as the baker's texts, but its own history and pending change,
    and nothing is sent by SMS. Alerts for the baker still go to her phone thread.
    """
    body = (body or "").strip()
    if not body:
        return None

    with session_scope() as session:
        conv = conversations.get_or_create_admin_conversation(session)
        conversations.add_message(session, conv, Direction.inbound, body)

    error: Exception | None = None
    try:
        with session_scope() as session:
            conv = conversations.get_or_create_admin_conversation(session)
            result = baker_agent.respond(session, conv)
            if result.text:
                msg = conversations.add_message(session, conv, Direction.outbound, result.text, author="agent")
                msg.tools_used = result.tools_used or None
            return result.text or None
    except AgentUnavailable as exc:
        error = exc
    except Exception as exc:  # a bug or database problem: still answer in the chat
        log.exception("Admin assistant turn failed")
        error = exc

    with session_scope() as session:
        conv = conversations.get_or_create_admin_conversation(session)
        reply = BAKER_FALLBACK.format(error=error)
        conversations.add_message(session, conv, Direction.outbound, reply, author="system")
        return reply
