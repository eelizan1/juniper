"""Database schema. Written for Postgres; runs on SQLite for the demo.

Menu items live in config.yaml, not here. Pickup hours start in config.yaml and are then kept in
the availability table so the baker can change them. Orders copy the item
name and price at order time so history stays correct when the menu changes.
"""

from __future__ import annotations

import enum
import secrets
import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    Time,
    TypeDecorator,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from juniper.utils import clock

JsonType = JSON().with_variant(JSONB(), "postgresql")


class UTCDateTime(TypeDecorator):
    """Timezone-aware timestamps that come back aware on SQLite as well."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC) if value is not None else None

    def process_result_value(self, value, dialect):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value


class OrderStatus(str, enum.Enum):
    # A customer's order over orders.approval_loaf_threshold loaves, or for a pickup outside the regular days
    # and hours, waiting for the baker's OK.
    PENDING_APPROVAL = "PENDING_APPROVAL"
    CREATED = "CREATED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


class PaymentStatus(str, enum.Enum):
    unpaid = "unpaid"
    paid = "paid"


class LocationStatus(str, enum.Enum):
    """A customer's request to pick up somewhere other than the usual location."""

    pending = "pending"
    approved = "approved"
    declined = "declined"


class OrderSource(str, enum.Enum):
    text = "text"
    manual = "manual"


class ConversationRole(str, enum.Enum):
    customer = "customer"
    baker = "baker"


class Direction(str, enum.Enum):
    inbound = "inbound"
    outbound = "outbound"


def _enum(cls):
    # Stored as plain strings: easy to migrate and portable across databases.
    return Enum(cls, native_enum=False, length=20, values_callable=lambda e: [m.value for m in e])


def _now() -> datetime:
    return clock.now()


def new_ref() -> str:
    """Short, human-friendly order reference such as J-4F7Q2K."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "J-" + "".join(secrets.choice(alphabet) for _ in range(6))


class Base(DeclarativeBase):
    pass


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(String(32), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)

    orders: Mapped[list[Order]] = relationship(back_populates="customer")

    @property
    def has_details(self) -> bool:
        """Name on file, plus an email when customers get confirmations by email."""
        from juniper.config import get_settings

        return bool(self.name and (self.email or not get_settings().customer_email_required))


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    ref: Mapped[str] = mapped_column(String(16), unique=True, index=True, default=new_ref)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id"), index=True)
    pickup_date: Mapped[date] = mapped_column(Date, index=True)
    # Null only for manual orders on a day outside the pickup schedule (for example a market).
    pickup_window: Mapped[str | None] = mapped_column(String(20))
    # The time the customer said they would come, inside the window. Null on older orders.
    pickup_time: Mapped[time | None] = mapped_column(Time)
    notes: Mapped[str | None] = mapped_column(Text)
    # Where the order is picked up: the usual place (config.yaml business.pickup_location) unless the baker
    # set or approved another one. Null only on rows from before this column, which are filled in on startup.
    location: Mapped[str | None] = mapped_column(Text)
    # A pickup place the customer asked for instead, and the baker's answer. location changes to it only
    # once the baker approves.
    location_request: Mapped[str | None] = mapped_column(Text)
    location_status: Mapped[LocationStatus | None] = mapped_column(_enum(LocationStatus))
    # The confirmed pickup ({"date", "time"}) of an order whose customer asked to move it to a special day or
    # time. The order goes back to it if the baker declines. Null otherwise.
    pickup_before_request: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    status: Mapped[OrderStatus] = mapped_column(_enum(OrderStatus), default=OrderStatus.CREATED, index=True)
    payment_status: Mapped[PaymentStatus] = mapped_column(_enum(PaymentStatus), default=PaymentStatus.unpaid)
    payment_method: Mapped[str | None] = mapped_column(String(20))
    total: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0"))
    source: Mapped[OrderSource] = mapped_column(_enum(OrderSource), default=OrderSource.text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, onupdate=_now)

    customer: Mapped[Customer] = relationship(back_populates="orders")
    items: Mapped[list[OrderItem]] = relationship(
        back_populates="order", cascade="all, delete-orphan", order_by="OrderItem.position"
    )

    @property
    def loaf_count(self) -> int:
        return sum(i.quantity for i in self.items)

    @property
    def awaiting_approval(self) -> bool:
        return self.status == OrderStatus.PENDING_APPROVAL

    @property
    def location_pending(self) -> bool:
        return self.location_status == LocationStatus.pending and bool(self.location_request)


class OrderItem(Base):
    __tablename__ = "order_items"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    item_key: Mapped[str] = mapped_column(String(64))
    item_name: Mapped[str] = mapped_column(Text)
    variant: Mapped[str | None] = mapped_column(String(64))
    quantity: Mapped[int] = mapped_column(Integer)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    line_total: Mapped[Decimal] = mapped_column(Numeric(10, 2))

    order: Mapped[Order] = relationship(back_populates="items")


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    phone: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    role: Mapped[ConversationRole] = mapped_column(_enum(ConversationRole))
    # True while the baker has a customer's chat: Juniper forwards their texts to her and stays quiet.
    handoff: Mapped[bool] = mapped_column(Boolean, default=False)
    # The latest text either way in a connected chat. It ends after 30 minutes with none.
    handoff_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # When the customer replied HANDOFF and is waiting for the baker to accept. Cleared on her answer.
    handoff_requested_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # An action the agent proposed and is waiting for a yes on. Code only runs it after
    # the person has replied in a later message (see juniper/actions.py).
    pending_action: Mapped[dict | None] = mapped_column(JsonType)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)

    messages: Mapped[list[Message]] = relationship(back_populates="conversation", order_by="Message.sent_at")


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    direction: Mapped[Direction] = mapped_column(_enum(Direction))
    body: Mapped[str] = mapped_column(Text)
    # Who wrote an outbound message: agent, baker, or system (notifications).
    author: Mapped[str | None] = mapped_column(String(20))
    # Tools the agent used to write this reply, so later turns know what was looked up.
    tools_used: Mapped[list | None] = mapped_column(JsonType)
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime, default=clock.tick, index=True)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class InboundSms(Base):
    """Provider message ids already accepted, so a retried webhook is not answered twice."""

    __tablename__ = "inbound_sms"

    message_sid: Mapped[str] = mapped_column(String(64), primary_key=True)
    from_phone: Mapped[str] = mapped_column(String(32))
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class Turn(Base):
    """One incoming text and what Juniper did with it, kept even when the server stops halfway."""

    __tablename__ = "turns"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    phone: Mapped[str] = mapped_column(String(32), index=True)
    body: Mapped[str] = mapped_column(Text)
    # received (still working), answered, no_reply (none was needed), failed (the sender got an apology), unanswered.
    status: Mapped[str] = mapped_column(String(20), default="received", index=True)
    reply: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)  # why there was no reply, or what went wrong
    steps: Mapped[list | None] = mapped_column(JsonType)  # calls to the model and tools, in order
    message_ids: Mapped[list | None] = mapped_column(JsonType)  # every text sent on the way, to anyone
    model: Mapped[str | None] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[Decimal | None] = mapped_column(Numeric(10, 6))  # US dollars; null when a price is not known
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class TextDelivery(Base):
    """One text handed to Twilio and what became of it. A long text is several of these."""

    __tablename__ = "text_deliveries"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    message_id: Mapped[str | None] = mapped_column(String(36), index=True)  # the messages row
    phone: Mapped[str] = mapped_column(String(32))
    sid: Mapped[str | None] = mapped_column(String(64))  # null when Twilio did not take it
    status: Mapped[str] = mapped_column(String(20))  # Twilio's word for it, or refused
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    next_check_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)  # null: nothing left to ask


class Problem(Base):
    """Something that went wrong and a person should know about. Repeats within the hour are counted on one row."""

    __tablename__ = "problems"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(20), index=True)
    phone: Mapped[str | None] = mapped_column(String(32))
    summary: Mapped[str] = mapped_column(Text)
    detail: Mapped[str | None] = mapped_column(Text)
    count: Mapped[int] = mapped_column(Integer, default=1)
    first_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    last_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, index=True)
    emailed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class AvailabilitySetting(Base):
    """The live pickup hours, closed dates and order notice: one row, seeded from config.yaml.

    Kept in the database, not a file, so a change the baker makes survives a redeploy.
    See juniper.services.availability for the shape of data.
    """

    __tablename__ = "availability"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    data: Mapped[dict] = mapped_column(JsonType)
    updated_by: Mapped[str | None] = mapped_column(String(32))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, onupdate=_now)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    actor: Mapped[str] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("orders.id"), index=True)
    details: Mapped[dict | None] = mapped_column(JsonType)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, index=True)


class EmailOutbox(Base):
    """Every email Juniper sends. The demo email sender only writes here."""

    __tablename__ = "email_outbox"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    to_address: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    order_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("orders.id"))
    status: Mapped[str] = mapped_column(String(20), default="sent")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
