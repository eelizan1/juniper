"""Connecting a customer with the baker, and giving the chat back to Juniper.

1. Offer: only when a customer asks to speak with the baker or a person, Juniper offers
   "Reply HANDOFF to speak with Jenna". Juniper never starts a handoff on its own.
2. Request: the customer replies HANDOFF. Code, not the model, catches the keyword. The baker gets
   "{customer} requested to speak with you. Accept handoff?" and the customer is told she was asked.
   Until she answers, Juniper keeps helping the customer as usual.
3. Accept or decline: she answers yes or no. On yes both sides get "You're now connected to ...".
   On no the customer is told she is not available and stays with Juniper.
4. Connected: Juniper stays quiet with that customer and forwards their texts to the baker. Her
   replies go out at once, signed with her name (no confirm step). With several chats open she starts
   a reply with the customer's name ("Ana: ..."); if she does not, the baker agent asks who it is for.
   She gets no text back when a reply goes out.
5. End: she texts "end handshake" and the customer is told Juniper is back. Code, not the model, catches
   the phrase. It is not just "end" because Twilio treats that word as an opt-out. A chat with no texts
   either way for 30 minutes also ends: on the customer's next text Juniper answers again and the baker
   is told.

Juniper's own errors never start a handoff: the customer gets an apology, the baker an alert.
"""

from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from juniper.config import get_settings
from juniper.models import Conversation, ConversationRole, Direction, Message
from juniper.services import conversations, orders
from juniper.services.rules import RuleError
from juniper.utils import clock
from juniper.utils.phone import normalize_phone

# A connected chat with no texts either way for this long goes back to Juniper.
IDLE_MINUTES = 30
# A HANDOFF request the baker has not answered in this long is dropped.
REQUEST_HOURS = 24
# How far back to look for the customer's words to show the baker with a request.
RECENT_WORDS = timedelta(hours=1)
RECENT_TEXTS = 3

# What the baker texts to end a chat. A bare "end" would opt her phone out of texts on Twilio.
END_PHRASE = "end handshake"
# "end handshake", "end handshake Ana", "end handshake with Ana" or "Ana: end handshake".
END_REQUEST = re.compile(
    r"^\s*(?:(?P<before>.+?)\s*:\s*)?end\s+(?:the\s+)?hand\s*-?\s*(?:shake|off)"
    r"(?:\s+(?:(?:with|for)\s+)?(?P<after>.+?))?[\s.!]*$",
    re.IGNORECASE,
)
BARE_END = re.compile(r"^\s*end[\s.!]*$", re.IGNORECASE)

KEYWORD = re.compile(r"^\s*hand\s*-?\s*off\s*[.!]*\s*$", re.IGNORECASE)

PERSON = re.compile(
    r"\b(baker|owner|manager|person|people|human|someone|somebody|representative|rep|speak|talk|call|hand\s*-?\s*off)\b",
    re.IGNORECASE,
)


def _baker() -> str:
    return get_settings().baker_label


def _baker_cap() -> str:
    label = _baker()
    return label[:1].upper() + label[1:]


def offer_text() -> str:
    """The line Juniper adds when a customer asks to speak with the baker."""
    return f"Reply HANDOFF to speak with {_baker()}."


def back_text() -> str:
    return f"{_baker_cap()} has left the chat. You're back with Juniper, so text me anytime about orders."


def asked_for_person(words: list[str]) -> bool:
    """The customer's recent texts mention the baker or wanting a person. Juniper offers a handoff only then."""
    name = get_settings().baker_name
    text = " ".join(words)
    return bool(PERSON.search(text) or (name and re.search(rf"\b{re.escape(name)}\b", text, re.IGNORECASE)))


def is_request(body: str | None) -> bool:
    return bool(body and KEYWORD.match(body))


def _who(session: Session, phone: str) -> str:
    customer = orders.get_customer_by_phone(session, phone)
    return f"{customer.name} ({phone})" if customer and customer.name else phone


def first_name(session: Session, phone: str) -> str:
    customer = orders.get_customer_by_phone(session, phone)
    return customer.name.split()[0] if customer and customer.name else phone


def customer_words(session: Session, conv: Conversation, *, skip_keyword: bool = False) -> list[str]:
    """The customer's last few texts from the past hour (at least their latest one), oldest first."""
    rows = session.scalars(
        select(Message)
        .where(Message.conversation_id == conv.id, Message.direction == Direction.inbound)
        .order_by(Message.sent_at.desc())
        .limit(RECENT_TEXTS + 1)
    ).all()
    if skip_keyword:
        rows = [m for m in rows if not is_request(m.body)]
    rows = rows[:RECENT_TEXTS]
    if not rows:
        return []
    cutoff = rows[0].sent_at - RECENT_WORDS
    return [m.body for m in reversed(rows) if m.sent_at >= cutoff]


# ---------------------------------------------------------------- state


def _within(at, limit: timedelta) -> bool:
    return at is not None and clock.now() - at < limit


def is_connected(conv: Conversation) -> bool:
    """Connected, and some text went either way in the last 30 minutes (handoff_at tracks the latest)."""
    return bool(conv.handoff) and (conv.handoff_at is None or _within(conv.handoff_at, timedelta(minutes=IDLE_MINUTES)))


def is_requested(conv: Conversation) -> bool:
    return not conv.handoff and _within(conv.handoff_requested_at, timedelta(hours=REQUEST_HOURS))


def _customer_convs(session: Session) -> list[Conversation]:
    return list(
        session.scalars(
            select(Conversation).where(
                Conversation.role == ConversationRole.customer,
                (Conversation.handoff.is_(True)) | (Conversation.handoff_requested_at.is_not(None)),
            )
        ).all()
    )


def open_handoffs(session: Session) -> list[Conversation]:
    return [c for c in _customer_convs(session) if is_connected(c)]


def pending_requests(session: Session) -> list[Conversation]:
    return [c for c in _customer_convs(session) if is_requested(c)]


def describe(session: Session) -> dict:
    """Connected chats and waiting requests, for the baker agent."""

    def row(conv):
        words = customer_words(session, conv, skip_keyword=True)
        return {"customer": _who(session, conv.phone), "phone": conv.phone, "last_said": words[-1] if words else ""}

    return {
        "connected": [row(c) for c in open_handoffs(session)],
        "waiting": [row(c) for c in pending_requests(session)],
    }


def _pick(convs: list[Conversation], phone: str | None, what: str) -> str:
    if phone:
        return normalize_phone(phone)
    if len(convs) == 1:
        return convs[0].phone
    if not convs:
        raise RuleError(f"There is no {what}.")
    raise RuleError(f"More than one {what}: ask her which customer she means.")


# ---------------------------------------------------------------- customer side


def handle_customer_text(session: Session, conv: Conversation, body: str) -> tuple[bool, str | None]:
    """Run the handoff part of a customer's text before any agent.

    Returns (handled, reply). handled means Juniper's agent must not answer this text; reply is what
    to text the customer, if anything.
    """
    if conv.handoff:
        if conv.handoff_at is None:  # connected before handoffs could expire: start the clock now
            conv.handoff_at = clock.now()
        if is_connected(conv):
            conv.handoff_at = clock.now()  # activity keeps the chat open
            orders.alert_baker(session, f"{_who(session, conv.phone)}: {body}")
            return True, None
        orders.set_handoff(session, conv.phone, False, actor="system", reason=f"idle {IDLE_MINUTES} minutes")
        orders.alert_baker(
            session,
            f"Your chat with {_who(session, conv.phone)} ended after {IDLE_MINUTES} minutes with no texts. "
            "Juniper is answering them again.",
        )
    if is_request(body):
        if is_requested(conv):
            return True, f"I've already asked {_baker()}. I'll let you know as soon as she accepts."
        request(session, conv)
        return True, (
            f"I've asked {_baker()} to join this chat. I'll let you know when you're connected. "
            "Until then I can still help with orders."
        )
    return False, None


def request(session: Session, conv: Conversation) -> None:
    conv.handoff_requested_at = clock.now()
    session.flush()
    orders.audit(session, "customer", "handoff_requested", phone=conv.phone)
    words = customer_words(session, conv, skip_keyword=True)
    said = f' They said: "{words[-1]}"' if words else ""
    waiting = pending_requests(session)
    if len(waiting) + len(open_handoffs(session)) > 1:
        name = first_name(session, conv.phone)
        how = f'Reply "yes {name}" or "no {name}".'
    else:
        how = "Reply yes or no."
    orders.alert_baker(
        session, f"{_who(session, conv.phone)} requested to speak with you.{said}\nAccept handoff? {how}"
    )


# ---------------------------------------------------------------- baker side


def handle_baker_text(session: Session, body: str, *, actor: str) -> str | None:
    """End a chat when the baker texts "end handshake". Returns the text for her, or None when her text
    is for the baker agent."""
    chats = open_handoffs(session)
    match = END_REQUEST.match(body)
    if not match:
        if chats and BARE_END.match(body):
            return f"To end the chat, text {END_PHRASE}."
        return None
    if not chats:
        return "You're not connected to a customer right now."
    name = (match["before"] or match["after"] or "").strip().lower()
    if name and name not in ("please", "now", "thanks"):
        found = [c for c in chats if name in _who(session, c.phone).lower()]
    else:
        found = chats
    if len(found) != 1:
        names = "; ".join(_who(session, c.phone) for c in chats)
        return f"Which chat should I end? Connected: {names}. Text {END_PHRASE} and the customer's name."
    return end(session, found[0].phone, actor=actor)


def accept(session: Session, phone: str | None, *, actor: str) -> str:
    """Connect the baker with a waiting customer. Returns the text for the baker."""
    phone = _pick(pending_requests(session), phone, "handoff request waiting")
    conv = conversations.get_conversation(session, phone)
    if conv is None or not is_requested(conv):
        raise RuleError(f"{phone} has not asked for a handoff.")
    conv.handoff_requested_at = None
    orders.set_handoff(session, phone, True, actor=actor, reason="baker accepted")
    conversations.send_text(session, phone, f"You're now connected to {_baker()}.", author="system")
    return (
        f"You're now connected to {_who(session, phone)}. Your texts go to them, signed with your name. "
        f"Text {END_PHRASE} when you're done."
    )


def decline(session: Session, phone: str | None, *, actor: str) -> str:
    phone = _pick(pending_requests(session), phone, "handoff request waiting")
    conv = conversations.get_conversation(session, phone)
    if conv is None or not is_requested(conv):
        raise RuleError(f"{phone} has not asked for a handoff.")
    conv.handoff_requested_at = None
    session.flush()
    orders.audit(session, actor, "handoff_declined", phone=phone)
    conversations.send_text(
        session,
        phone,
        f"Sorry, {_baker()} isn't available right now. I can still help with orders, "
        "or reply HANDOFF to try again later.",
        author="system",
    )
    return f"Declined. {_who(session, phone)} stays with Juniper."


def connect(session: Session, phone: str, *, actor: str) -> str:
    """The baker joins a customer's chat herself, without a request."""
    phone = normalize_phone(phone)
    conv = conversations.get_conversation(session, phone)
    if conv is None:
        raise RuleError(f"No conversation with {phone}.")
    conv.handoff_requested_at = None
    orders.set_handoff(session, phone, True, actor=actor)
    conversations.send_text(session, phone, f"You're now connected to {_baker()}.", author="system")
    return f"You're now connected to {_who(session, phone)}. Text {END_PHRASE} when you're done."


def reply(session: Session, phone: str | None, body: str, *, actor: str) -> str:
    """Send the baker's words to a connected customer, signed. Returns the text sent."""
    phone = _pick(open_handoffs(session), phone, "connected chat")
    conv = conversations.get_conversation(session, phone)
    if conv is None or not is_connected(conv):
        raise RuleError(f"{phone} is not connected to the baker. Use propose_customer_message instead.")
    orders.message_customer(session, phone, body, actor=actor)
    conv.handoff_at = clock.now()
    session.flush()
    return orders.signed(get_settings(), body)


def end(session: Session, phone: str | None, *, actor: str) -> str:
    """Give the chat back to Juniper and tell the customer. Returns the text for the baker."""
    phone = _pick(open_handoffs(session), phone, "connected chat")
    conv = conversations.get_conversation(session, phone)
    if conv is None or not conv.handoff:
        raise RuleError(f"{phone} is not connected to the baker.")
    orders.set_handoff(session, phone, False, actor=actor)
    conversations.send_text(session, phone, back_text(), author="system")
    return f"Disconnected. Juniper is back with {_who(session, phone)}."
