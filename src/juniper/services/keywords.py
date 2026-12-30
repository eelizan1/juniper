"""Texts that are about getting texts at all: STOP, START, HELP, and a bare "cancel".

Twilio answers STOP, START and HELP itself, and blocks texts to a number that opted out, so Juniper
never replies to those words. These lists must match the Messaging Service's Opt-Out Management page
(docs/twilio.md). "cancel" is not one of its words: customers use it for orders, so Juniper asks which
they mean. Only Twilio can record an opt-out, so Juniper always points to replying STOP.
"""

from __future__ import annotations

import re

from sqlalchemy.orm import Session

from juniper.config import get_settings
from juniper.models import Conversation, ConversationRole, Direction
from juniper.services import actions, conversations, orders

OPT_OUT = {"STOP", "STOPALL", "UNSUBSCRIBE", "END", "QUIT", "REVOKE", "OPTOUT"}
OPT_IN = {"START", "UNSTOP"}
HELP = {"HELP", "INFO"}

CANCEL_QUESTION = (
    "Do you want to cancel an order, or stop getting texts from us? "
    "Reply ORDER to cancel an order, or STOP to stop all texts."
)
HOW_TO_STOP = "To stop all texts from us, reply with just the word STOP."

BARE_CANCEL = re.compile(r"^\s*cancel[\s.!]*$", re.IGNORECASE)
# "stop texting me", "please stop sending me these messages"
STOP_TEXTS = re.compile(
    r"\bstop\s+(?:(?:sending|getting|receiving|me|all|the|these|your|any)\s+)*(?:text|message|msg)", re.IGNORECASE
)
# Shorter answers that are clear only right after CANCEL_QUESTION: "texts", "stop them please"
TEXTS_ANSWER = re.compile(r"\b(?:stop|texts?|texting|messages?|unsubscribe)\b", re.IGNORECASE)


def carrier_keyword(body: str) -> str | None:
    """The opt-out, opt-in or help keyword a whole message consists of, if any."""
    word = (body or "").strip().strip(".!").upper()
    return word if word in OPT_OUT | OPT_IN | HELP else None


def record(session: Session, phone: str, body: str, keyword: str) -> None:
    """Store a keyword text without answering it, and tell the baker when a customer opted out."""
    conv = conversations.get_or_create_conversation(session, phone)
    conversations.record_inbound(session, phone, body)
    if keyword in OPT_OUT and conv.role == ConversationRole.customer:
        customer = orders.get_or_create_customer(session, phone)
        orders.alert_baker(
            session,
            f"{customer.name or phone} ({phone}) texted {keyword} and has opted out of texts from this number.",
        )


def twilio_reply(keyword: str) -> str:
    """What Twilio texts back. Only the simulator sends it, where Twilio is not involved."""
    kind = "stop" if keyword in OPT_OUT else "start" if keyword in OPT_IN else "help"
    return get_settings().twilio_replies.get(kind, "")


def handle_customer_text(session: Session, conv: Conversation, body: str) -> str | None:
    """Answer a bare "cancel" or a request to stop texts in other words. None means it is for the agent."""
    if BARE_CANCEL.match(body):
        pending = conv.pending_action
        if pending and pending["kind"] == "cancel_order":
            return None  # already cancelling an order with the agent
        # Drop a waiting proposal, so a "yes" to this question can never place that order.
        actions.discard(session, conv)
        return CANCEL_QUESTION
    if STOP_TEXTS.search(body):
        return HOW_TO_STOP
    if _was_asked(session, conv) and TEXTS_ANSWER.search(body) and "order" not in body.lower():
        return HOW_TO_STOP
    return None


def _was_asked(session: Session, conv: Conversation) -> bool:
    sent = [m for m in conversations.recent_messages(session, conv, limit=5) if m.direction == Direction.outbound]
    return bool(sent) and sent[-1].body.startswith(CANCEL_QUESTION)
