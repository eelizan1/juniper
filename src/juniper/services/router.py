"""Inbound message entry point. The simulator calls this today; a Twilio webhook will later.

The sender's phone number decides the role: the baker's registered number goes to the
baker agent, every other number is a customer (new numbers become new customers).
handle_admin is the baker's Admin assistant chat in the demo UI: the same baker agent with its own
conversation, whose replies are stored but never texted.
"""

from __future__ import annotations

import logging
from uuid import UUID

from juniper.agents import baker as baker_agent
from juniper.agents import customer as customer_agent
from juniper.agents.base import AgentUnavailable
from juniper.config import get_settings
from juniper.models import ConversationRole, Direction, Message
from juniper.models.database import session_scope
from juniper.services import activity, availability, conversations, handoff, keywords, orders
from juniper.utils.phone import normalize_phone

log = logging.getLogger("juniper.router")

BAKER_FALLBACK = "Sorry, something went wrong on my side ({error}). Nothing was changed by that last request."
CUSTOMER_FALLBACK = "Sorry, something went wrong on my side. I've let {baker} know. Please try again in a few minutes."


def with_opt_in_notice(text: str) -> str:
    """The text with the opt-out, help and rates notice from the carrier registration at the end."""
    return f"{text}\n\n{get_settings().sms_opt_in_notice}"


def handle_inbound(phone: str, body: str, turn_id: UUID | None = None) -> str | None:
    """Store an inbound text, run the right agent and send its reply. Returns the reply text.

    turn_id is the turns row the webhook already made for this text. Without one, it is made here.
    """
    phone = normalize_phone(phone)
    body = (body or "").strip()
    with activity.turn(phone, body, turn_id) as trace:
        trace.reply = _handle_inbound(phone, body, trace)
        return trace.reply


def _handle_inbound(phone: str, body: str, trace: activity.Trace) -> str | None:
    if not body:
        trace.note = "There were no words in it. It may have been a photo."
        return None

    # The Twilio webhook keeps these words away from here, so this is the simulator: show Twilio's reply.
    keyword = keywords.carrier_keyword(body)
    if keyword and conversations.role_for_phone(phone) == ConversationRole.customer:
        with session_scope() as session:
            keywords.record(session, phone, body, keyword)
            trace.note = "Twilio answers this word itself."
            reply = keywords.twilio_reply(keyword)
            if reply:
                conversations.send_text(session, phone, reply, author="system")
            return reply or None

    with session_scope() as session:
        conv = conversations.get_or_create_conversation(session, phone)
        inbound_id = conversations.record_inbound(session, phone, body).id
        role = conv.role
        # The reply to a customer's first text carries the notice, whichever path writes that reply.
        first_contact = role == ConversationRole.customer and conversations.inbound_count(session, conv) <= 1
        if role == ConversationRole.customer:
            orders.get_or_create_customer(session, phone)
            handled, reply = handoff.handle_customer_text(session, conv, body)
            if handled:  # forwarded to the baker, or a HANDOFF request: no agent turn
                if reply:
                    reply = with_opt_in_notice(reply) if first_contact else reply
                    conversations.send_text(session, phone, reply, author="system")
                else:
                    trace.note = "Passed on to the baker, who is in this chat."
                return reply
            if reply := keywords.handle_customer_text(session, conv, body):
                reply = with_opt_in_notice(reply) if first_contact else reply
                conversations.send_text(session, phone, reply, author="system")
                return reply
        elif reply := handoff.handle_baker_text(session, body, actor="baker"):
            conversations.send_text(session, phone, reply, author="system")
            return reply

    error: Exception | None = None
    try:
        with session_scope() as session:
            availability.refresh(session)  # pick up hour changes made since the last turn, from any process
            conv = conversations.get_or_create_conversation(session, phone)
            agent = baker_agent if role == ConversationRole.baker else customer_agent
            result = agent.respond(session, conv)
            if role == ConversationRole.baker and baker_agent.only_replied_to_customer(result):
                # Her words went to the customer, so no "Sent" text back. The tool call is kept on her own
                # message, so the agent knows on later turns that this one was delivered.
                session.get(Message, inbound_id).tools_used = result.tools_used
                trace.note = "Passed on to the customer."
                return None
            if not result.text:
                if trace.texted(phone):
                    trace.note = "The automatic order text was the answer."
                else:
                    trace.unanswered("The agent finished without writing a reply.")
                return None
            reply = with_opt_in_notice(result.text) if first_contact else result.text
            msg = conversations.send_text(session, phone, reply, author="agent")
            msg.tools_used = result.tools_used or None
            return reply
    except AgentUnavailable as exc:
        error = exc
    except Exception as exc:  # a bug or database problem: never leave the sender hanging
        log.exception("Agent turn failed")
        error = exc

    trace.failed(error)
    with session_scope() as session:
        if role == ConversationRole.baker:
            reply = BAKER_FALLBACK.format(error=error)
        else:
            # No handoff: the baker is told, and Juniper tries again on the customer's next text.
            reply = CUSTOMER_FALLBACK.format(baker=get_settings().baker_label)
            reply = with_opt_in_notice(reply) if first_contact else reply
            customer = orders.get_or_create_customer(session, phone)
            orders.alert_baker(
                session,
                f"Juniper could not answer {customer.name or phone} ({phone}). Their message: {body}\n"
                "Juniper will try again on their next text.",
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
    with activity.turn(conversations.ADMIN_KEY, body) as trace:
        trace.reply = _handle_admin(body, trace)
        return trace.reply


def _handle_admin(body: str, trace: activity.Trace) -> str | None:
    with session_scope() as session:
        conv = conversations.get_or_create_admin_conversation(session)
        conversations.add_message(session, conv, Direction.inbound, body)
        if reply := handoff.handle_baker_text(session, body, actor="baker"):
            conversations.add_message(session, conv, Direction.outbound, reply, author="system")
            return reply

    error: Exception | None = None
    try:
        with session_scope() as session:
            availability.refresh(session)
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

    trace.failed(error)
    with session_scope() as session:
        conv = conversations.get_or_create_admin_conversation(session)
        reply = BAKER_FALLBACK.format(error=error)
        conversations.add_message(session, conv, Direction.outbound, reply, author="system")
        return reply
