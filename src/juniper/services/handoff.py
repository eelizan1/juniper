"""Handing a customer's chat to the baker and back.

1. Start: the customer asks for the baker (or says yes to the off-topic reply's offer). Juniper tells
   them the baker will text back and sends the baker their own words.
2. While open: Juniper stays quiet with that customer and forwards each of their texts to the baker.
   Whatever the baker writes back for them is sent at once, signed with her name (no confirm step).
   Several customers can be handed off at once. Each gets their own alert, and while more than one
   chat is open she starts a reply with the customer's name ("Ana: ..."); if she does not, the baker
   agent asks who it is for rather than guess.
3. End: the baker says she is done (the customer is told Juniper is back), or 24 hours pass after the
   handoff started or her last reply, and Juniper answers the customer's next text as usual.

Juniper's own errors never start a handoff: the customer gets an apology, the baker an alert, and
Juniper tries again on the next text.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from juniper.config import get_settings
from juniper.models import Conversation, ConversationRole, Direction, Message
from juniper.services import conversations, orders
from juniper.services.rules import RuleError
from juniper.utils import clock
from juniper.utils.phone import normalize_phone

HANDOFF_HOURS = 24
# How far back to look for the customer's words to forward when a handoff starts.
RECENT_WORDS = timedelta(hours=1)
RECENT_TEXTS = 3

BACK_WITH_JUNIPER = "You're back with Juniper. Text me anytime about orders."


def _who(session: Session, phone: str) -> str:
    customer = orders.get_customer_by_phone(session, phone)
    return f"{customer.name} ({phone})" if customer and customer.name else phone


def _first_name(session: Session, phone: str) -> str:
    customer = orders.get_customer_by_phone(session, phone)
    return customer.name.split()[0] if customer and customer.name else phone


def customer_words(session: Session, conv: Conversation) -> list[str]:
    """The customer's last few texts from the past hour (at least their latest one), oldest first."""
    rows = session.scalars(
        select(Message)
        .where(Message.conversation_id == conv.id, Message.direction == Direction.inbound)
        .order_by(Message.sent_at.desc())
        .limit(RECENT_TEXTS)
    ).all()
    if not rows:
        return []
    cutoff = rows[0].sent_at - RECENT_WORDS
    return [m.body for m in reversed(rows) if m.sent_at >= cutoff]


def start(session: Session, phone: str, *, actor: str, reason: str) -> None:
    """Hand the chat to the baker and send her the customer's own words."""
    phone = normalize_phone(phone)
    orders.set_handoff(session, phone, True, actor=actor, reason=reason)
    conv = conversations.get_or_create_conversation(session, phone)
    words = " / ".join(f'"{w}"' for w in customer_words(session, conv)) or "(no text)"
    others = [c for c in open_handoffs(session) if c.phone != phone]
    if others:
        # Several customers at once: each gets their own alert, and her reply needs to say who it is for.
        first = _first_name(session, phone)
        how = (
            f"You have {len(others) + 1} chats open, so start your reply with their name, "
            f'for example "{first}: ...". Say "done with {first}" when you\'re finished.'
        )
    else:
        how = "Reply here and I'll text them your words, signed with your name. Say done when you're finished."
    orders.alert_baker(session, f"{_who(session, phone)} wants to reach you. They said: {words}\n{how}")


def customer_reply_text() -> str:
    """What the customer is told when their chat is handed to the baker."""
    return f"Thanks! I've passed your message to {get_settings().baker_label}, who will text you back here soon."


def is_expired(conv: Conversation) -> bool:
    if not conv.handoff or conv.handoff_at is None:
        return False
    return clock.now() - conv.handoff_at >= timedelta(hours=HANDOFF_HOURS)


def forward(session: Session, conv: Conversation, body: str) -> bool:
    """Called for each customer text. Returns True when the baker has the chat and the text went to her.

    An expired handoff ends quietly here, so Juniper answers this text as usual.
    """
    if not conv.handoff:
        return False
    if conv.handoff_at is None:  # a handoff from before handoffs expired: start its clock now
        conv.handoff_at = clock.now()
    if is_expired(conv):
        orders.set_handoff(session, conv.phone, False, actor="system", reason=f"{HANDOFF_HOURS} hours passed")
        return False
    orders.alert_baker(session, f"{_who(session, conv.phone)}: {body}")
    return True


def open_handoffs(session: Session) -> list[Conversation]:
    rows = session.scalars(
        select(Conversation).where(Conversation.handoff.is_(True), Conversation.role == ConversationRole.customer)
    ).all()
    return [c for c in rows if not is_expired(c)]


def describe_open(session: Session) -> list[dict]:
    """Open handoffs for the baker agent: who, and their latest words."""
    out = []
    for conv in open_handoffs(session):
        words = customer_words(session, conv)
        out.append(
            {"customer": _who(session, conv.phone), "phone": conv.phone, "last_said": words[-1] if words else ""}
        )
    return out


def reply(session: Session, phone: str, body: str, *, actor: str) -> str:
    """Send the baker's words to a customer whose chat she has, signed. Returns the text sent."""
    phone = normalize_phone(phone)
    conv = conversations.get_conversation(session, phone)
    if conv is None or not conv.handoff or is_expired(conv):
        raise RuleError(f"{phone} is not handed off to the baker. Use propose_customer_message instead.")
    orders.message_customer(session, phone, body, actor=actor)
    conv.handoff_at = clock.now()
    session.flush()
    return orders.signed(get_settings(), body)


def end(session: Session, phone: str, *, actor: str) -> None:
    """Give the chat back to Juniper and tell the customer."""
    phone = normalize_phone(phone)
    conv = conversations.get_conversation(session, phone)
    if conv is None or not conv.handoff:
        return
    orders.set_handoff(session, phone, False, actor=actor)
    conversations.send_text(session, phone, BACK_WITH_JUNIPER, author="system")
