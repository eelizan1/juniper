"""Conversations and messages, one conversation per phone number."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from juniper.config import get_secrets
from juniper.models import Conversation, ConversationRole, Direction, Message
from juniper.services import messaging
from juniper.utils.phone import normalize_phone


def role_for_phone(phone: str) -> ConversationRole:
    """The router rule: the baker's registered number is the baker, everyone else is a customer."""
    return ConversationRole.baker if normalize_phone(phone) == get_secrets().baker_phone else ConversationRole.customer


def get_conversation(session: Session, phone: str) -> Conversation | None:
    return session.scalar(select(Conversation).where(Conversation.phone == normalize_phone(phone)))


def get_or_create_conversation(session: Session, phone: str) -> Conversation:
    phone = normalize_phone(phone)
    conv = get_conversation(session, phone)
    if conv is None:
        conv = Conversation(phone=phone, role=role_for_phone(phone))
        session.add(conv)
        session.flush()
    return conv


def record_inbound(session: Session, phone: str, body: str) -> Message:
    conv = get_or_create_conversation(session, phone)
    msg = Message(conversation_id=conv.id, direction=Direction.inbound, body=body)
    session.add(msg)
    session.flush()
    return msg


def send_text(session: Session, phone: str, body: str, author: str) -> Message:
    """Record an outbound text and hand it to the SMS transport."""
    conv = get_or_create_conversation(session, phone)
    msg = Message(conversation_id=conv.id, direction=Direction.outbound, body=body, author=author)
    session.add(msg)
    session.flush()
    messaging.sms().deliver(conv.phone, body)
    return msg


def inbound_count(session: Session, conv: Conversation) -> int:
    return session.scalar(
        select(func.count())
        .select_from(Message)
        .where(Message.conversation_id == conv.id, Message.direction == Direction.inbound)
    )


def recent_messages(session: Session, conv: Conversation, limit: int = 40) -> list[Message]:
    rows = session.scalars(
        select(Message).where(Message.conversation_id == conv.id).order_by(Message.sent_at.desc()).limit(limit)
    ).all()
    return list(reversed(rows))
