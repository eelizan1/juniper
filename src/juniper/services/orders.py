"""Order and customer operations. Every change runs the rules, writes the audit log,
and sends the notifications the spec calls for.

Actors used in the audit log: "customer agent", "baker agent", "baker", "system".
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from juniper.config import Settings, get_secrets, get_settings
from juniper.models import (
    AuditLog,
    Customer,
    EmailOutbox,
    LocationStatus,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    PaymentStatus,
)
from juniper.services import activity, conversations, messaging, rules
from juniper.services.rules import RuleError
from juniper.utils import clock, formatting
from juniper.utils.phone import normalize_phone

# ---------------------------------------------------------------- audit


def audit(session: Session, actor: str, action: str, order: Order | None = None, **details) -> None:
    session.add(AuditLog(actor=actor, action=action, order_id=order.id if order else None, details=_jsonable(details)))


def _jsonable(value):
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if hasattr(value, "value"):  # enums
        return value.value
    return value


# ---------------------------------------------------------------- customers


def get_customer_by_phone(session: Session, phone: str) -> Customer | None:
    return session.scalar(select(Customer).where(Customer.phone == normalize_phone(phone)))


def get_or_create_customer(session: Session, phone: str) -> Customer:
    customer = get_customer_by_phone(session, phone)
    if customer is None:
        customer = Customer(phone=normalize_phone(phone))
        session.add(customer)
        session.flush()
        audit(session, "system", "customer_created", phone=customer.phone)
    return customer


def update_customer_details(
    session: Session, customer: Customer, actor: str, name: str | None = None, email: str | None = None
) -> Customer:
    before = {"name": customer.name, "email": customer.email}
    if name is not None:
        name = " ".join(name.split())
        if len(name) < 2:
            raise RuleError("Please share a full name.")
        customer.name = name
    if email is not None:
        customer.email = rules.check_email(email)
    session.flush()
    audit(
        session,
        actor,
        "customer_updated",
        customer_id=customer.id,
        before=before,
        after={"name": customer.name, "email": customer.email},
    )
    return customer


# ---------------------------------------------------------------- queries


def find_order(session: Session, ref: str) -> Order:
    ref = (ref or "").strip().upper()
    if ref and not ref.startswith("J-"):
        ref = "J-" + ref
    order = session.scalar(
        select(Order).options(selectinload(Order.items), selectinload(Order.customer)).where(Order.ref == ref)
    )
    if order is None:
        raise RuleError(f"No order found with reference {ref}.")
    return order


def _day_start(day: date) -> datetime:
    """Midnight at the start of a day in the bakery's timezone."""
    return datetime.combine(day, time.min, tzinfo=get_settings().timezone)


def list_orders(
    session: Session,
    *,
    customer: Customer | None = None,
    statuses: list[OrderStatus] | None = None,
    pickup_from: date | None = None,
    pickup_to: date | None = None,
    created_from: date | None = None,
    created_to: date | None = None,
    payment_status: PaymentStatus | None = None,
    search: str | None = None,
    location_status: LocationStatus | None = None,
    limit: int = 200,
) -> list[Order]:
    """Orders matching every filter given. Date ranges are inclusive; created dates are days in the bakery's timezone.

    Sorted by pickup date, or by when they were placed if a created date is given.
    """
    q = select(Order).options(selectinload(Order.items), selectinload(Order.customer)).join(Order.customer)
    if customer is not None:
        q = q.where(Order.customer_id == customer.id)
    if statuses:
        q = q.where(Order.status.in_(statuses))
    if pickup_from:
        q = q.where(Order.pickup_date >= pickup_from)
    if pickup_to:
        q = q.where(Order.pickup_date <= pickup_to)
    if created_from:
        q = q.where(Order.created_at >= _day_start(created_from))
    if created_to:
        q = q.where(Order.created_at < _day_start(created_to + timedelta(days=1)))
    if payment_status:
        q = q.where(Order.payment_status == payment_status)
    if location_status:
        q = q.where(Order.location_status == location_status)
    if search:
        like = f"%{search.strip()}%"
        q = q.where(
            or_(
                Customer.name.ilike(like),
                Customer.phone.ilike(like),
                Customer.email.ilike(like),
                Order.ref.ilike(like),
                Order.notes.ilike(like),
                Order.location_request.ilike(like),
            )
        )
    by_created = created_from is not None or created_to is not None
    q = q.order_by(*([Order.created_at] if by_created else [Order.pickup_date, Order.created_at])).limit(limit)
    return list(session.scalars(q).unique().all())


def loaves_booked_in_week(session: Session, day: date, exclude_order_id: uuid.UUID | None = None) -> int:
    start, end = rules.week_bounds(day)
    q = (
        select(func.coalesce(func.sum(OrderItem.quantity), 0))
        .join(Order, OrderItem.order_id == Order.id)
        .where(Order.pickup_date >= start, Order.pickup_date <= end, Order.status != OrderStatus.CANCELLED)
    )
    if exclude_order_id is not None:
        q = q.where(Order.id != exclude_order_id)
    return int(session.scalar(q) or 0)


# ---------------------------------------------------------------- quoting


@dataclass(frozen=True)
class Quote:
    priced: rules.PricedOrder
    pickup_date: date
    window_key: str | None
    window_label: str | None
    cutoff: datetime | None
    pickup_time: time | None = None
    special: bool = False  # outside the regular pickup days and hours

    def as_dict(self, settings: Settings) -> dict:
        return {
            "items": [
                {
                    "item": line.item_name,
                    "variant": line.variant,
                    "quantity": line.quantity,
                    "unit_price": formatting.format_money(line.unit_price),
                    "line_total": formatting.format_money(line.line_total),
                }
                for line in self.priced.lines
            ],
            "total": formatting.format_money(self.priced.total),
            "pickup": pickup_text(settings, self.pickup_date, self.window_label, self.pickup_time),
            "change_deadline": formatting.format_datetime(self.cutoff, settings) if self.cutoff else None,
            "needs_baker_approval_for_pickup": self.special,
        }


def quote_order(
    session: Session,
    items: list[dict],
    pickup_date: date,
    *,
    enforce_schedule: bool = True,
    exclude_order_id: uuid.UUID | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
    pickup_time: time | None = None,
    allow_special: bool = False,
) -> Quote:
    """Validate and price an order without saving anything. allow_special accepts a pickup outside the regular
    days and hours, as a request to the baker."""
    settings = settings or get_settings()
    now = now or clock.now()
    priced = rules.price_items(settings, items)
    window = rules.window_for_date(settings, pickup_date)
    cutoff = None
    special = rules.is_special_pickup(settings, pickup_date, pickup_time)
    if enforce_schedule:
        if special and allow_special:
            check = rules.check_special_pickup(settings, pickup_date, pickup_time, now)
        else:
            check = rules.check_pickup_date(settings, pickup_date, now)
        if not check.ok:
            options = ", ".join(formatting.format_date(d) for d in rules.next_pickup_dates(settings, now, 4))
            raise RuleError(f"{check.reason} Next open pickup dates: {options}.")
        rules.check_items_available(settings, priced.lines, pickup_date)
        cutoff = check.cutoff
        if pickup_time is not None and not allow_special:
            rules.check_pickup_time(settings, pickup_date, pickup_time)
    elif window is not None:
        cutoff = rules.order_cutoff(settings, pickup_date)
    rules.check_weekly_limit(settings, loaves_booked_in_week(session, pickup_date, exclude_order_id), priced.loaf_count)
    return Quote(
        priced,
        pickup_date,
        window.key if window else None,
        window.label if window else None,
        cutoff,
        pickup_time,
        special,
    )


def pickup_text(settings: Settings, day: date, window_label: str | None, pickup_time: time | None = None) -> str:
    if pickup_time is not None:
        return f"{formatting.format_date(day)} at {formatting.format_time(pickup_time)}"
    return f"{formatting.format_date(day)}, {window_label}" if window_label else formatting.format_date(day)


# ---------------------------------------------------------------- order changes


def _apply_quote(order: Order, quote: Quote) -> None:
    order.items.clear()
    for position, line in enumerate(quote.priced.lines):
        order.items.append(
            OrderItem(
                position=position,
                item_key=line.item_key,
                item_name=line.item_name,
                variant=line.variant,
                quantity=line.quantity,
                unit_price=line.unit_price,
                line_total=line.line_total,
            )
        )
    order.total = quote.priced.total
    order.pickup_date = quote.pickup_date
    order.pickup_window = quote.window_key
    order.pickup_time = quote.pickup_time


def snapshot(order: Order) -> dict:
    return {
        "ref": order.ref,
        "status": order.status.value,
        "payment_status": order.payment_status.value,
        "payment_method": order.payment_method,
        "pickup_date": order.pickup_date.isoformat(),
        "pickup_window": order.pickup_window,
        "pickup_time": order.pickup_time.strftime("%H:%M") if order.pickup_time else None,
        "total": str(order.total),
        "notes": order.notes,
        "location": order.location,
        "location_request": order.location_request,
        "location_status": order.location_status.value if order.location_status else None,
        "items": [
            {"item_key": i.item_key, "variant": i.variant, "quantity": i.quantity, "line_total": str(i.line_total)}
            for i in order.items
        ],
    }


def create_order(
    session: Session,
    customer: Customer,
    items: list[dict],
    pickup_date: date,
    *,
    actor: str,
    notes: str | None = None,
    payment_method: str | None = None,
    source: OrderSource = OrderSource.text,
    enforce_schedule: bool = True,
    pickup_time: time | None = None,
    location_request: str | None = None,
    special_pickup: bool = False,
) -> Order:
    """special_pickup: the customer asked for a day or time outside the regular ones, so the order waits for
    the baker's approval."""
    settings = get_settings()
    location_request = rules.check_location_request(location_request) if location_request else None
    if source == OrderSource.text and not customer.has_details:
        raise RuleError(f"We need the customer's {details_wanted(get_settings())} before the first order.")
    if notes and not settings.allow_customizations:
        notes = None
    quote = quote_order(
        session,
        items,
        pickup_date,
        enforce_schedule=enforce_schedule,
        pickup_time=pickup_time,
        allow_special=special_pickup,
    )
    # A customer's unusually large order, or one for another day, time or place, waits for the baker; orders she
    # enters herself never do.
    waits = source == OrderSource.text and (
        quote.special or bool(location_request) or rules.needs_approval(settings, quote.priced.loaf_count)
    )
    order = Order(
        customer=customer,
        notes=(notes or "").strip() or None,
        payment_method=rules.check_payment_method(settings, payment_method),
        source=source,
        status=OrderStatus.PENDING_APPROVAL if waits else OrderStatus.CREATED,
        payment_status=PaymentStatus.unpaid,
    )
    _apply_quote(order, quote)
    order.location = settings.pickup_location or None
    if location_request:
        order.location_request = location_request
        # The baker's own orders need no approval; a customer's request waits for her.
        if source == OrderSource.text:
            order.location_status = LocationStatus.pending
        else:
            order.location_status = LocationStatus.approved
            order.location = location_request
    session.add(order)
    session.flush()
    audit(session, actor, "order_created", order, after=snapshot(order))
    notify_order_event(session, order, "confirmed", actor)
    return order


def change_order(
    session: Session,
    order: Order,
    *,
    actor: str,
    by_customer: bool,
    items: list[dict] | None = None,
    pickup_date: date | None = None,
    notes: str | None = None,
    payment_method: str | None = None,
    pickup_time: time | None = None,
    location_request: str | None = None,
    special_pickup: bool = False,
) -> Order:
    """special_pickup: the customer asked for a day or time outside the regular ones (the baker approves it).
    location_request: None keeps the pickup place, "" goes back to the usual location, anything else
    asks for that place (a customer's request waits for the baker; the baker's own change applies at once)."""
    settings = get_settings()
    now = clock.now()
    if by_customer:
        rules.check_customer_can_modify(settings, order.status, order.pickup_date, now)
    elif order.status in (OrderStatus.COMPLETED, OrderStatus.CANCELLED):
        raise RuleError(f"Order {order.ref} is {order.status.value} and can no longer be changed.")
    before = snapshot(order)
    old_loaves = order.loaf_count
    old_pickup = (order.pickup_date, order.pickup_time)
    old_request = order.location_request if order.location_pending else None
    new_items = (
        items
        if items is not None
        else [{"item_key": i.item_key, "variant": i.variant, "quantity": i.quantity} for i in order.items]
    )
    new_date = pickup_date or order.pickup_date
    # Customers are held to the schedule and cutoff; the baker may book any day.
    new_time = pickup_time or order.pickup_time
    quote = quote_order(
        session,
        new_items,
        new_date,
        enforce_schedule=by_customer,
        exclude_order_id=order.id,
        pickup_time=new_time,
        # A special pickup the order already has needs no new request.
        allow_special=special_pickup or (new_date, new_time) == old_pickup,
    )
    _apply_quote(order, quote)
    if notes is not None:
        order.notes = notes.strip() or None
    if payment_method is not None:
        order.payment_method = rules.check_payment_method(settings, payment_method)
    if location_request is not None:
        _set_location_request(settings, order, location_request, by_customer=by_customer)
    action = "changed"
    if by_customer:
        action = _recheck_approval(settings, order, old_loaves, old_pickup, old_request, quote.special)
    else:
        order.pickup_before_request = None  # the baker's own change settles the pickup
    order.updated_at = now
    session.flush()
    audit(session, actor, "order_changed", order, before=before, after=snapshot(order))
    notify_order_event(session, order, action, actor)
    return order


def _recheck_approval(
    settings: Settings,
    order: Order,
    old_loaves: int,
    old_pickup: tuple[date, time | None],
    old_request: str | None,
    special: bool,
) -> str:
    """After a customer's change: more loaves than the baker already OK'd, over the threshold, or a new special
    day, time or place waits for her again; an order still waiting that has none of these no longer needs her.
    Returns the notification action: "confirmed" when that confirms it, otherwise "changed"."""
    loaves = order.loaf_count
    big = rules.needs_approval(settings, loaves)
    grew = big and loaves > old_loaves
    moved = special and (order.pickup_date, order.pickup_time) != old_pickup
    new_place = order.location_pending and order.location_request != old_request
    if not special and not order.location_pending:
        order.pickup_before_request = None
        if order.status == OrderStatus.PENDING_APPROVAL and not big:
            order.status = OrderStatus.CREATED
            return "confirmed"
    if grew:
        order.pickup_before_request = None  # she would be declining the bigger order too, so it can't go back
    if order.status == OrderStatus.CREATED and (grew or moved or new_place):
        order.status = OrderStatus.PENDING_APPROVAL
        if not grew:
            day, at = old_pickup
            order.pickup_before_request = {"date": day.isoformat(), "time": at.strftime("%H:%M") if at else None}
    return "changed"


def pending_approvals(session: Session) -> list[Order]:
    """Large customer orders and requests for another pickup day, time or place, waiting for the baker's approval."""
    return list_orders(session, statuses=[OrderStatus.PENDING_APPROVAL])


def approval_reasons(settings: Settings, order: Order) -> list[str]:
    """Why an order needs the baker's approval, for example ["11 loaves", "special pickup time"]."""
    reasons = []
    if rules.needs_approval(settings, order.loaf_count):
        reasons.append(f"{order.loaf_count} loaves")
    if rules.is_special_pickup(settings, order.pickup_date, order.pickup_time):
        regular_day = rules.window_for_date(settings, order.pickup_date) is not None
        reasons.append("special pickup time" if regular_day else "special pickup day")
    if order.location_pending:
        reasons.append(f"pickup at {order.location_request}")
    return reasons


def _approval_reason_line(settings: Settings, order: Order) -> str:
    """The customer's version, for example "Your request for a different pickup date and location was sent to
    Jenna for approval"."""
    asked = []
    if rules.is_special_pickup(settings, order.pickup_date, order.pickup_time):
        asked.append("time" if rules.window_for_date(settings, order.pickup_date) else "date")
    if order.location_pending:
        asked.append("location")
    big = rules.needs_approval(settings, order.loaf_count)
    if asked and not big:
        return (
            f"Your request for a different pickup {' and '.join(asked)} was sent to {settings.baker_label} for approval"
        )
    kinds = [f"orders over {settings.approval_loaf_threshold} loaves"] if big else []
    kinds += [f"a different pickup {' and '.join(asked)}"] if asked else []
    line = " and ".join(kinds) or "orders like this"
    return f"{line[:1].upper()}{line[1:]} need {settings.baker_label}'s approval"


def _restore_pickup(settings: Settings, order: Order) -> str:
    """Put a declined pickup change back to the confirmed day and time. Returns the pickup she declined."""
    window = settings.windows.get(order.pickup_window) if order.pickup_window else None
    declined = pickup_text(settings, order.pickup_date, window.label if window else None, order.pickup_time)
    if order.location_pending:
        declined += f" at {order.location_request}"
    before = order.pickup_before_request
    order.pickup_date = date.fromisoformat(before["date"])
    order.pickup_time = rules.parse_time(before["time"])
    window = rules.window_for_date(settings, order.pickup_date)
    order.pickup_window = window.key if window else None
    return declined


def decide_order_approval(
    session: Session, order: Order, *, approve: bool, actor: str, note: str | None = None
) -> Order:
    """The baker approves a waiting order, with any day, time and place asked for (it is confirmed and the
    customer gets the usual confirmation text), or declines it (it is cancelled and the customer is told).
    Declining a new pickup for an order that was already confirmed keeps it at its old pickup instead."""
    if not order.awaiting_approval:
        raise RuleError(f"Order {order.ref} is not waiting for approval.")
    settings = get_settings()
    before = order.status
    declined_pickup = None if approve or not order.pickup_before_request else _restore_pickup(settings, order)
    order.pickup_before_request = None
    if order.location_pending:
        order.location_status = LocationStatus.approved if approve else LocationStatus.declined
        if approve:
            order.location = order.location_request
    order.status = OrderStatus.CREATED if approve or declined_pickup else OrderStatus.CANCELLED
    order.updated_at = clock.now()
    session.flush()
    audit(
        session,
        actor,
        "order_approved" if approve else "order_declined",
        order,
        before={"status": before.value},
        after={"status": order.status.value},
        loaves=order.loaf_count,
        note=note,
    )
    note = (note or "").strip()
    if approve:
        notify_customer(session, order, "confirmed", note=note)
    elif declined_pickup:
        _text_pickup_declined(session, settings, order, declined_pickup, note)
    else:
        notify_customer(session, order, "declined", note=note)
    return order


def _text_pickup_declined(session: Session, settings: Settings, order: Order, declined: str, note: str) -> None:
    session.refresh(order, ["customer"])
    if order.customer and order.customer.phone:
        values = _template_values(settings, order, "changed")
        values.update(requested_pickup=declined, note_line=note)
        text = settings.templates.get("pickup_declined_text", PICKUP_DECLINED_TEXT).format(**values)
        conversations.send_text(session, order.customer.phone, " ".join(text.split()), author="system")


def _set_location_request(settings: Settings, order: Order, place: str, *, by_customer: bool) -> None:
    """A customer's new place waits for the baker (the order keeps its current location); the baker's applies now."""
    place = " ".join((place or "").split())
    if not place:
        order.location_request = None
        order.location_status = None
        order.location = settings.pickup_location or None
        return
    place = rules.check_location_request(place)
    if by_customer and place == order.location_request and order.location_status != LocationStatus.declined:
        return  # same request again: keep its current answer
    order.location_request = place
    if by_customer:
        order.location_status = LocationStatus.pending
    else:
        order.location_status = LocationStatus.approved
        order.location = place


def pending_location_requests(session: Session) -> list[Order]:
    """Confirmed orders whose customer asked for another pickup place and is waiting for the baker. Only orders
    from before these requests held the whole order (see pending_approvals) can be in this state."""
    return list_orders(
        session,
        statuses=[OrderStatus.CREATED, OrderStatus.IN_PROGRESS],
        location_status=LocationStatus.pending,
    )


def decide_location_request(
    session: Session, order: Order, *, approve: bool, actor: str, note: str | None = None
) -> Order:
    """The baker approves or declines a customer's request to pick up somewhere else, and the customer is texted."""
    settings = get_settings()
    if not order.location_pending:
        raise RuleError(f"Order {order.ref} has no pickup location request waiting for an answer.")
    if order.awaiting_approval:  # one answer covers the whole order
        return decide_order_approval(session, order, approve=approve, actor=actor, note=note)
    if order.status in (OrderStatus.COMPLETED, OrderStatus.CANCELLED):
        raise RuleError(f"Order {order.ref} is {order.status.value}.")
    order.location_status = LocationStatus.approved if approve else LocationStatus.declined
    if approve:
        order.location = order.location_request
    order.updated_at = clock.now()
    session.flush()
    audit(
        session,
        actor,
        "location_approved" if approve else "location_declined",
        order,
        location_request=order.location_request,
        note=note,
    )
    session.refresh(order, ["customer"])
    if order.customer and order.customer.phone:
        values = _template_values(settings, order, "changed")
        values["note_line"] = (note or "").strip()
        key = "location_approved_text" if approve else "location_declined_text"
        default = (
            "{business_name}: pickup for order {ref} is now at {requested_location}."
            if approve
            else "{business_name}: pickup for order {ref} stays at {location}."
        )
        text = settings.templates.get(key, default).format(**values)
        conversations.send_text(session, order.customer.phone, " ".join(text.split()), author="system")
    return order


def location_text(settings: Settings, order: Order) -> str:
    """Where this order is picked up."""
    return order.location or settings.pickup_location


def location_request_line(order: Order) -> str:
    """A sentence about a pickup place request still waiting for the baker, or an empty string."""
    if order.location_pending:
        return f"You asked to pick up at {order.location_request} instead. The baker will text you to confirm."
    return ""


def cancel_order(session: Session, order: Order, *, actor: str, by_customer: bool, reason: str | None = None) -> Order:
    settings = get_settings()
    if by_customer:
        rules.check_customer_can_modify(settings, order.status, order.pickup_date, clock.now())
    rules.check_transition(order.status, OrderStatus.CANCELLED)
    before = order.status
    order.status = OrderStatus.CANCELLED
    order.updated_at = clock.now()
    session.flush()
    audit(
        session,
        actor,
        "order_cancelled",
        order,
        before={"status": before.value},
        after={"status": "CANCELLED"},
        reason=reason,
    )
    notify_order_event(session, order, "cancelled", actor)
    return order


def set_status(
    session: Session, order: Order, new_status: OrderStatus, *, actor: str, reason: str | None = None
) -> Order:
    if new_status == OrderStatus.CANCELLED:
        return cancel_order(session, order, actor=actor, by_customer=False, reason=reason)
    if order.awaiting_approval and new_status == OrderStatus.CREATED:
        return decide_order_approval(session, order, approve=True, actor=actor, note=reason)
    rules.check_transition(order.status, new_status)
    before = order.status
    order.status = new_status
    order.updated_at = clock.now()
    session.flush()
    audit(session, actor, "status_changed", order, before={"status": before.value}, after={"status": new_status.value})
    return order


def mark_paid(session: Session, order: Order, *, actor: str, method: str | None = None) -> Order:
    settings = get_settings()
    if order.status == OrderStatus.CANCELLED:
        raise RuleError(f"Order {order.ref} is cancelled.")
    if order.payment_status == PaymentStatus.paid:
        raise RuleError(f"Order {order.ref} is already marked paid.")
    before = {"payment_status": order.payment_status.value, "payment_method": order.payment_method}
    order.payment_status = PaymentStatus.paid
    if method:
        order.payment_method = rules.check_payment_method(settings, method)
    order.updated_at = clock.now()
    session.flush()
    audit(
        session,
        actor,
        "marked_paid",
        order,
        before=before,
        after={"payment_status": "paid", "payment_method": order.payment_method},
    )
    return order


def mark_unpaid(session: Session, order: Order, *, actor: str) -> Order:
    before = order.payment_status.value
    order.payment_status = PaymentStatus.unpaid
    order.updated_at = clock.now()
    session.flush()
    audit(session, actor, "marked_unpaid", order, before={"payment_status": before}, after={"payment_status": "unpaid"})
    return order


def signed(settings: Settings, body: str) -> str:
    """A text from the baker, signed with her name so customers know it is her and not Juniper."""
    body = body.strip()
    name = settings.baker_name
    if not name or body.lower().rstrip(" .!").endswith(name.lower()):
        return body
    return f"{body}\n- {name}"


def message_customer(session: Session, phone: str, body: str, *, actor: str) -> None:
    """Text a customer as the baker, from the Juniper number, signed with her name."""
    body = body.strip()
    if not body:
        raise RuleError("The message is empty.")
    conversations.send_text(session, phone, signed(get_settings(), body), author="baker")
    audit(session, actor, "customer_messaged", phone=normalize_phone(phone), body=body)


def set_handoff(session: Session, phone: str, on: bool, *, actor: str, reason: str | None = None) -> None:
    """Turn the baker's takeover of a customer's chat on or off. See services/handoff.py for the flow."""
    conv = conversations.get_or_create_conversation(session, phone)
    conv.handoff = on
    conv.handoff_at = clock.now() if on else None
    conv.pending_action = None
    session.flush()
    audit(session, actor, "handoff_on" if on else "handoff_off", phone=conv.phone, reason=reason)


# ---------------------------------------------------------------- planning


def bake_summary(session: Session, start: date, end: date) -> list[dict]:
    """Loaves to bake per pickup day, by item and variant (open orders only)."""
    orders = list_orders(
        session, statuses=[OrderStatus.CREATED, OrderStatus.IN_PROGRESS], pickup_from=start, pickup_to=end
    )
    days: dict[date, dict[str, int]] = {}
    for order in orders:
        bucket = days.setdefault(order.pickup_date, {})
        for item in order.items:
            label = item.item_name + (f" ({item.variant})" if item.variant else "")
            bucket[label] = bucket.get(label, 0) + item.quantity
    return [
        {
            "pickup_date": d.isoformat(),
            "day": formatting.format_date(d),
            "loaves": counts,
            "total": sum(counts.values()),
        }
        for d, counts in sorted(days.items())
    ]


# ---------------------------------------------------------------- notifications


def details_wanted(settings: Settings) -> str:
    """What a new customer is asked for before their first order."""
    return "full name and email" if settings.customer_email_required else "full name"


def describe_items(order: Order) -> str:
    return ", ".join(f"{i.quantity} x {i.item_name}" + (f" ({i.variant})" if i.variant else "") for i in order.items)


def _template_values(settings: Settings, order: Order, action: str) -> dict:
    customer = order.customer
    window = settings.windows.get(order.pickup_window) if order.pickup_window else None
    return {
        "business_name": settings.business_name,
        "ref": order.ref,
        "action": action,
        "name": (customer.name or "there").split()[0] if customer else "there",
        "items": describe_items(order),
        "item_lines": "\n".join(
            f"- {i.quantity} x {i.item_name}"
            + (f" ({i.variant})" if i.variant else "")
            + f"  {formatting.format_money(i.line_total)}"
            for i in order.items
        ),
        "total": formatting.format_money(order.total),
        "pickup": pickup_text(settings, order.pickup_date, window.label if window else None, order.pickup_time),
        "payment_line": settings.payment_line(order.payment_method),
        "location_line": settings.pickup_location_note,
        "location": location_text(settings, order),
        "location_request_line": location_request_line(order),
        "requested_location": order.location_request or "",
        "default_location": settings.pickup_location,
        "note_line": "",
        "notes": order.notes or "",
        "approval_threshold": settings.approval_loaf_threshold or "",
        "approval_reason": _approval_reason_line(settings, order),
        "baker": settings.baker_label,
    }


PICKUP_DECLINED_TEXT = (
    "{business_name}: sorry, {baker} can't do pickup on {requested_pickup} for order {ref}. "
    "Your order is still confirmed for {pickup} at {location}. {note_line}"
)
AWAITING_APPROVAL_TEXT = (
    "{business_name}: we got order {ref}. {items}. Total {total}. Pickup {pickup} at {location}. "
    "{approval_reason}, so it is not confirmed yet. "
    "We will text you as soon as she answers."
)
DECLINED_TEXT = (
    "{business_name}: sorry, {baker} can't take order {ref} for {pickup}, so it has been cancelled. {note_line}"
)


def notify_customer(session: Session, order: Order, action: str, note: str = "") -> None:
    """Text (and optionally email) the customer about an order event.

    action: confirmed, changed or cancelled, or declined (the baker turned down an order that needed approval). While the
    order waits for the baker's approval, a confirmed or changed order gets the "not confirmed yet" text.
    """
    settings = get_settings()
    session.refresh(order, ["customer"])
    values = _template_values(settings, order, "cancelled" if action == "declined" else action)
    values["note_line"] = note
    customer = order.customer
    t = settings.templates

    if action == "declined":
        text = t.get("order_declined_text", DECLINED_TEXT).format(**values)
        body = t.get("cancellation_email_body", text).format(**values)
    elif action == "cancelled":
        text = t.get("cancellation_text", "{business_name}: order {ref} cancelled.").format(**values)
        body = t.get("cancellation_email_body", text).format(**values)
    elif order.awaiting_approval:
        if order.location_pending:
            values["location"] = order.location_request  # the place they asked for, not the usual one
        text = t.get("order_awaiting_approval_text", AWAITING_APPROVAL_TEXT).format(**values)
        body = text
        values["action"] = "received"
    else:
        text = t.get("confirmation_text", "{business_name}: order {ref} {action}.").format(**values)
        if note:
            text += " " + note
        body = t.get("confirmation_email_body", text).format(**values)
    subject = t.get("confirmation_email_subject", "{business_name} order {ref} {action}").format(**values)

    # Text the customer (orders with a real phone only; walk-ups may have none).
    if customer and customer.phone and "text" in settings.confirmation_channels:
        conversations.send_text(session, customer.phone, " ".join(text.split()), author="system")
    if customer and customer.email and "email" in settings.confirmation_channels:
        send_email(session, customer.email, subject, body, order)


def notify_order_event(session: Session, order: Order, action: str, actor: str) -> None:
    """Text (and optionally email) the customer, and text and email the baker, about an order event."""
    settings = get_settings()
    notify_customer(session, order, action)
    values = _template_values(settings, order, action)

    # Text and email the baker. New orders always notify her, including ones she entered by hand,
    # so every order shows up on her phone. Changes and cancellations she made herself do not.
    if action == "confirmed" or actor not in ("baker", "baker agent"):
        conversations.send_text(
            session, get_secrets().baker_phone, baker_order_text(order, action, values), author="system"
        )
        if settings.baker_email:
            subject, body = baker_order_email(settings, order, action, values)
            send_email(session, settings.baker_email, subject, body, order)


def baker_order_text(order: Order, action: str, values: dict) -> str:
    customer = order.customer
    who = (customer.name if customer and customer.name else None) or (customer.phone if customer else None) or "walk-up"
    contact = f" ({customer.phone})" if customer and customer.phone and customer.name else ""
    if action == "confirmed":
        kind = "New manual order" if order.source == OrderSource.manual else "New order"
        text = f"{kind} {order.ref} from {who}{contact}: {values['items']}. Pickup {values['pickup']}. Total {values['total']}."
    else:
        text = f"Order {order.ref} {action} by {who}{contact}: {values['items']}. Pickup {values['pickup']}. Total {values['total']}."
    if order.awaiting_approval:
        settings = get_settings()
        if rules.needs_approval(settings, order.loaf_count):
            text += (
                f" That is {order.loaf_count} loaves, over the usual {values['approval_threshold']}, and the customer"
                " confirmed the amount."
            )
        if rules.is_special_pickup(settings, order.pickup_date, order.pickup_time):
            hours = "; ".join(rules.availability_lines(settings))
            text += f" Special request: this pickup is outside your regular hours ({hours})."
        if order.location_pending:
            text += f" Special request: pickup at {order.location_request} (instead of {values['default_location']})."
        text += " It is not confirmed until you approve: text me approve or decline."
    if order.location_pending and not order.awaiting_approval:
        text += (
            f" Location request: {order.location_request} (instead of {values['default_location']})."
            " Text me approve or decline."
        )
    elif order.location and order.location != values["default_location"]:
        text += f" Pickup at {order.location}."
    if order.notes:
        text += f" Notes: {order.notes}"
    return text


def baker_order_email(settings: Settings, order: Order, action: str, values: dict) -> tuple[str, str]:
    """Subject and body of the order email for the baker."""
    customer = order.customer
    if action == "confirmed":
        kind = "New manual order" if order.source == OrderSource.manual else "New order"
    else:
        kind = f"Order {action}"
    if order.awaiting_approval:
        kind += f" needing your approval ({', '.join(approval_reasons(settings, order)) or 'see order'})"
    email_values = {
        **values,
        "order_kind": kind,
        "customer_name": (customer.name if customer else None) or "walk-up",
        "customer_phone": (customer.phone if customer else None) or "none",
        "customer_email": (customer.email if customer else None) or "none",
        "notes_or_none": order.notes or "none",
        "location_request_line": (
            f"(customer asked to pick up at {order.location_request} instead: waiting for your OK)"
            if order.location_pending
            else ""
        ),
    }
    t = settings.templates
    subject = t.get("baker_email_subject", "{order_kind} {ref}: {customer_name}").format(**email_values)
    body = t.get(
        "baker_email_body", "{order_kind} {ref} from {customer_name}: {items}. Pickup {pickup}. Total {total}."
    ).format(**email_values)
    return " ".join(subject.split()), body


def send_email(session: Session, to: str, subject: str, body: str, order: Order | None = None) -> None:
    row = EmailOutbox(to_address=to, subject=subject, body=body, order_id=order.id if order else None)
    session.add(row)
    try:
        messaging.email().deliver(to, subject, body)
    except Exception as exc:  # keep the order even if email fails
        row.status = "failed"
        audit(session, "system", "email_failed", order, to=to, error=str(exc))
        about = f"The email about order {order.ref}" if order else "An email"
        activity.add_problem(session, "email", f"{about} could not be sent.", detail=activity.describe(exc))


def alert_baker(session: Session, text: str) -> None:
    conversations.send_text(session, get_secrets().baker_phone, text, author="system")
