"""The baker agent: lookups, status and payment updates, manual orders, customer messages, bake counts."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session

from juniper.agents.base import (
    HISTORY_NOTE,
    ITEMS_SCHEMA,
    PICKUP_TIME_SCHEMA,
    AgentReply,
    Tool,
    date_context,
    done_context,
    history_to_messages,
    parse_date,
    run_agent,
)
from juniper.agents.customer import _item_text, _menu, order_view, pickup_options
from juniper.config import get_settings
from juniper.models import Conversation, OrderStatus, PaymentStatus
from juniper.services import actions, availability, conversations, orders, rules
from juniper.services.rules import RuleError
from juniper.utils import clock, formatting
from juniper.utils.phone import normalize_phone

ACTOR = "baker agent"

SYSTEM_PROMPT = """You are Juniper, the back-office assistant for {business_name}. You are texting with the baker, \
who owns the business. She uses you to check orders, move orders through their statuses, record payments \
at pickup, enter orders by hand (walk-ups, markets, phone calls), message customers, see what to bake, \
and set when customers can pick up.

How you write: SMS. Short and scannable, plain text, no markdown, no emojis. Lists are fine as short lines. \
Answer what she asked and stop: no unrequested corrections, caveats or commentary.

Order statuses: CREATED (placed), IN_PROGRESS (being baked), COMPLETED (picked up), CANCELLED. \
Payment is tracked separately: unpaid or paid. Allowed moves: CREATED to IN_PROGRESS or CANCELLED; \
IN_PROGRESS to COMPLETED or CANCELLED.

Rules you must follow:
- Get every number, total, status and date from tools. Never compute prices yourself.
- Every change goes through a propose_ tool first. Read back the summary and ask her to confirm. \
Call confirm_pending_action only after she replies yes in a new message. If she says no, discard it.
- One proposal can be pending at a time. To do several changes, do them one after another.
- Orders are referred to by a reference like J-4F7Q2K. If she names a customer instead, look the order up \
with list_orders and ask if it is ambiguous.
- Messages to customers are sent from the Juniper number. Draft them in a friendly voice and confirm the text first.
- A manual order needs a payment method (how the customer pays or will pay). If she did not say, ask \
before proposing it. A pickup time is optional; record it when she gives one.
- Pickup availability (weekly hours, closed dates, order notice) is hers to change. Use get_availability \
to see it and the propose_ tools to change it, one day or date per proposal. Changes apply to the very \
next customer text. They never move existing orders: if a proposal says orders are booked on that day, \
include that in the read-back so she can decide whether to message those customers.
- If a tool fails unexpectedly, tell her plainly what failed.

{history_note}

{date_context}
{done_context}
{pending_line}"""


def build_tools(session: Session, conv: Conversation) -> list[Tool]:
    settings = get_settings()

    def baker_view(order) -> dict:
        view = order_view(settings, order)
        c = order.customer
        view.update(
            {
                "customer": c.name if c else None,
                "phone": c.phone if c else None,
                "email": c.email if c else None,
                "source": order.source.value,
                "loaves": order.loaf_count,
            }
        )
        return view

    def get_menu() -> dict:
        return _menu(settings)

    def get_pickup_options(start_date: str | None = None) -> dict:
        return pickup_options(settings, start_date)

    def list_orders(
        status: list[str] | None = None,
        pickup_from: str | None = None,
        pickup_to: str | None = None,
        payment_status: str | None = None,
        search: str | None = None,
    ) -> dict:
        found = orders.list_orders(
            session,
            statuses=[OrderStatus(s) for s in status] if status else None,
            pickup_from=parse_date(pickup_from) if pickup_from else None,
            pickup_to=parse_date(pickup_to) if pickup_to else None,
            payment_status=PaymentStatus(payment_status) if payment_status else None,
            search=search,
        )
        total = sum((o.total for o in found if o.status != OrderStatus.CANCELLED), start=0)
        return {
            "count": len(found),
            "total_value": formatting.format_money(total),
            "orders": [baker_view(o) for o in found],
        }

    def get_order(order_ref: str) -> dict:
        return baker_view(orders.find_order(session, order_ref))

    def bake_summary(start_date: str | None = None, end_date: str | None = None) -> dict:
        today = rules.local_today(settings, clock.now())
        start = parse_date(start_date) if start_date else today
        end = parse_date(end_date) if end_date else start + timedelta(days=6)
        return {"from": start.isoformat(), "to": end.isoformat(), "days": orders.bake_summary(session, start, end)}

    def propose_status_change(order_ref: str, status: str, reason: str | None = None) -> dict:
        order = orders.find_order(session, order_ref)
        new = OrderStatus(status)
        rules.check_transition(order.status, new)
        who = order.customer.name if order.customer else "walk-up"
        summary = (
            f"Move order {order.ref} ({who}, {orders.describe_items(order)}) from {order.status.value} to {new.value}."
        )
        if new == OrderStatus.CANCELLED:
            summary += " The customer will get a cancellation text and email."
        return actions.propose(
            session, conv, "set_status", {"order_ref": order.ref, "status": new.value, "reason": reason}, summary
        )

    def propose_mark_paid(order_ref: str, method: str | None = None) -> dict:
        order = orders.find_order(session, order_ref)
        if order.payment_status == PaymentStatus.paid:
            raise RuleError(f"Order {order.ref} is already paid.")
        if order.status == OrderStatus.CANCELLED:
            raise RuleError(f"Order {order.ref} is cancelled.")
        rules.check_payment_method(settings, method)
        summary = (
            f"Mark order {order.ref} paid ({formatting.format_money(order.total)}"
            + (f" by {method}" if method else "")
            + ")."
        )
        return actions.propose(session, conv, "mark_paid", {"order_ref": order.ref, "method": method}, summary)

    def propose_manual_order(
        items: list[dict],
        pickup_date: str,
        pickup_time: str | None = None,
        name: str | None = None,
        phone: str | None = None,
        email: str | None = None,
        notes: str | None = None,
        payment_method: str | None = None,
        paid: bool = False,
        completed: bool = False,
    ) -> dict:
        day = parse_date(pickup_date)
        at = rules.parse_time(pickup_time)
        if not payment_method:
            raise RuleError(f"Ask the baker how this customer pays ({', '.join(settings.payment_methods)}) first.")
        rules.check_payment_method(settings, payment_method)
        if email:
            rules.check_email(email)
        quote = orders.quote_order(session, items, day, enforce_schedule=False, pickup_time=at)
        q = quote.as_dict(settings)
        who = name or phone or "walk-up customer"
        summary = f"Manual order for {who}: {_item_text(quote)}. Total {q['total']}. Pickup {q['pickup']}."
        summary += f" Paid by {payment_method}." if paid else f" Paying by {payment_method}."
        if completed:
            summary += " Marked completed (already handed over)."
        payload = {
            "items": items,
            "pickup_date": day.isoformat(),
            "pickup_time": at.strftime("%H:%M") if at else None,
            "name": name or (None if phone else "Walk-up customer"),
            "phone": normalize_phone(phone) if phone else None,
            "email": email,
            "notes": notes,
            "payment_method": payment_method,
            "paid": paid,
            "completed": completed,
        }
        return actions.propose(session, conv, "manual_order", payload, summary)

    def propose_order_change(
        order_ref: str,
        items: list[dict] | None = None,
        pickup_date: str | None = None,
        pickup_time: str | None = None,
        notes: str | None = None,
        payment_method: str | None = None,
    ) -> dict:
        order = orders.find_order(session, order_ref)
        if order.status in (OrderStatus.COMPLETED, OrderStatus.CANCELLED):
            raise RuleError(f"Order {order.ref} is {order.status.value}.")
        new_items = (
            items
            if items is not None
            else [{"item_key": i.item_key, "variant": i.variant, "quantity": i.quantity} for i in order.items]
        )
        day = parse_date(pickup_date) if pickup_date else order.pickup_date
        new_time = rules.parse_time(pickup_time) or order.pickup_time
        quote = orders.quote_order(
            session, new_items, day, enforce_schedule=False, exclude_order_id=order.id, pickup_time=new_time
        )
        q = quote.as_dict(settings)
        summary = f"Change order {order.ref} to: {_item_text(quote)}. New total {q['total']}. Pickup {q['pickup']}."
        if payment_method:
            summary += f" Paying by {payment_method}."
        payload = {
            "order_ref": order.ref,
            "items": items,
            "pickup_date": pickup_date,
            "pickup_time": pickup_time,
            "notes": notes,
            "payment_method": payment_method,
        }
        return actions.propose(session, conv, "change_order", payload, summary)

    def propose_customer_message(body: str, order_ref: str | None = None, phone: str | None = None) -> dict:
        if order_ref:
            order = orders.find_order(session, order_ref)
            phone = order.customer.phone if order.customer else None
        if not phone:
            raise RuleError("Give an order reference or a phone number for the customer.")
        phone = normalize_phone(phone)
        customer = orders.get_customer_by_phone(session, phone)
        who = customer.name if customer and customer.name else phone
        summary = f'Text {who} ({phone}): "{body.strip()}"'
        return actions.propose(session, conv, "message_customer", {"phone": phone, "body": body.strip()}, summary)

    def set_customer_handoff(phone: str, on: bool) -> dict:
        phone = normalize_phone(phone)
        if conversations.get_conversation(session, phone) is None:
            raise RuleError(f"No conversation with {phone}.")
        orders.set_handoff(session, phone, on, actor=ACTOR)
        return {
            "phone": phone,
            "handoff": on,
            "meaning": "Juniper stays quiet in that chat" if on else "Juniper answers that customer again",
        }

    def get_availability() -> dict:
        return availability.describe(availability.load(session), clock.now(), settings)

    def _booked_note(found) -> str:
        if not found:
            return ""
        refs = ", ".join(f"{o.ref} ({formatting.format_date(o.pickup_date)})" for o in found[:5])
        more = f" and {len(found) - 5} more" if len(found) > 5 else ""
        return f" Already booked then, and not moved by this: {refs}{more}."

    def propose_weekly_hours(day: str, closed: bool = False, start: str | None = None, end: str | None = None) -> dict:
        weekday = availability.parse_weekday(day)
        name = availability.DAY_NAMES[weekday]
        current = availability.load(session)
        today = rules.local_today(settings, clock.now())
        if closed:
            payload = {"edit": "close_weekday", "weekday": weekday}
            availability.close_weekday(current, weekday)
            summary = f"Stop pickup on {name}s."
        else:
            if not start or not end:
                raise RuleError("Give the start and end time (24-hour HH:MM), or closed=true.")
            updated = availability.set_day_hours(current, weekday, start, end)
            payload = {"edit": "day_hours", "weekday": weekday, "start": start, "end": end}
            summary = f"Set {name} pickup hours to {updated.windows[updated.schedule[weekday]].label}."
        summary += _booked_note(availability.open_orders_on(session, today, weekday=weekday))
        return actions.propose(session, conv, "availability", payload, summary)

    def propose_closed_date(date: str, note: str | None = None, reopen: bool = False) -> dict:
        day = parse_date(date)
        current = availability.load(session)
        today = rules.local_today(settings, clock.now())
        label = formatting.format_date(day)
        if reopen:
            availability.reopen_date(current, day)
            payload = {"edit": "reopen_date", "date": day.isoformat()}
            summary = f"Reopen {label} for pickup."
        else:
            if day < today:
                raise RuleError(f"{label} is in the past.")
            payload = {"edit": "close_date", "date": day.isoformat(), "note": (note or "").strip()}
            summary = (
                f"Close {label}" + (f" ({note.strip()})" if note and note.strip() else "") + ": no pickup that day."
            )
            summary += _booked_note(availability.open_orders_on(session, today, day=day))
        return actions.propose(session, conv, "availability", payload, summary)

    def propose_order_notice(hours: int) -> dict:
        availability.set_notice(availability.load(session), hours)
        summary = f"Change the order notice from {settings.order_cutoff_hours} to {int(hours)} hours before the pickup window starts."
        return actions.propose(session, conv, "availability", {"edit": "notice", "hours": int(hours)}, summary)

    def confirm_pending_action() -> dict:
        return actions.confirm(session, conv, ACTOR)

    def discard_pending_action() -> dict:
        return actions.discard(session, conv)

    status_enum = [s.value for s in OrderStatus]
    methods = list(settings.payment_methods)
    return [
        Tool(
            "list_orders",
            "Search orders. All filters optional. Dates are pickup dates, YYYY-MM-DD.",
            {
                "status": {"type": "array", "items": {"type": "string", "enum": status_enum}},
                "pickup_from": {"type": "string"},
                "pickup_to": {"type": "string"},
                "payment_status": {"type": "string", "enum": ["unpaid", "paid"]},
                "search": {"type": "string", "description": "Name, phone, email, reference or notes text"},
            },
            list_orders,
        ),
        Tool("get_order", "One order by reference.", {"order_ref": {"type": "string"}}, get_order, ["order_ref"]),
        Tool(
            "bake_summary",
            "Loaves to bake per pickup day for open orders. Defaults to the next 7 days.",
            {"start_date": {"type": "string"}, "end_date": {"type": "string"}},
            bake_summary,
        ),
        Tool("get_menu", "Menu with keys, prices and variants.", {}, get_menu),
        Tool(
            "get_pickup_options",
            "Next open pickup dates for customer orders.",
            {"start_date": {"type": "string"}},
            get_pickup_options,
        ),
        Tool(
            "propose_status_change",
            "Propose moving an order to a new status (including CANCELLED).",
            {
                "order_ref": {"type": "string"},
                "status": {"type": "string", "enum": status_enum},
                "reason": {"type": "string"},
            },
            propose_status_change,
            ["order_ref", "status"],
        ),
        Tool(
            "propose_mark_paid",
            "Propose marking an order paid at pickup.",
            {"order_ref": {"type": "string"}, "method": {"type": "string", "enum": methods}},
            propose_mark_paid,
            ["order_ref"],
        ),
        Tool(
            "propose_manual_order",
            "Propose an order the baker enters by hand. Any date is allowed. "
            "Set paid and completed for a sale already handed over.",
            {
                "items": ITEMS_SCHEMA,
                "pickup_date": {"type": "string", "description": "YYYY-MM-DD"},
                "pickup_time": PICKUP_TIME_SCHEMA,
                "name": {"type": "string"},
                "phone": {"type": "string"},
                "email": {"type": "string"},
                "notes": {"type": "string"},
                "payment_method": {
                    "type": "string",
                    "enum": methods,
                    "description": "How the customer pays or will pay. Required: ask the baker if unknown.",
                },
                "paid": {"type": "boolean"},
                "completed": {"type": "boolean"},
            },
            propose_manual_order,
            ["items", "pickup_date"],
        ),
        Tool(
            "propose_order_change",
            "Propose changing an order. Omitted fields stay the same; items replaces the list. "
            "The baker is not held to the customer cutoff.",
            {
                "order_ref": {"type": "string"},
                "items": ITEMS_SCHEMA,
                "pickup_date": {"type": "string"},
                "pickup_time": PICKUP_TIME_SCHEMA,
                "notes": {"type": "string"},
                "payment_method": {"type": "string", "enum": methods},
            },
            propose_order_change,
            ["order_ref"],
        ),
        Tool(
            "propose_customer_message",
            "Propose a text to a customer, by order reference or phone.",
            {"body": {"type": "string"}, "order_ref": {"type": "string"}, "phone": {"type": "string"}},
            propose_customer_message,
            ["body"],
        ),
        Tool(
            "set_customer_handoff",
            "Turn human takeover on or off for a customer's chat.",
            {"phone": {"type": "string"}, "on": {"type": "boolean"}},
            set_customer_handoff,
            ["phone", "on"],
        ),
        Tool(
            "get_availability",
            "Current pickup hours for each weekday, upcoming closed dates and the order notice period.",
            {},
            get_availability,
        ),
        Tool(
            "propose_weekly_hours",
            "Propose new regular pickup hours for one weekday, or closed=true to stop pickup on that weekday.",
            {
                "day": {"type": "string", "enum": [d.lower() for d in availability.DAY_NAMES]},
                "closed": {"type": "boolean"},
                "start": {"type": "string", "description": "24-hour HH:MM, for example 12:00"},
                "end": {"type": "string", "description": "24-hour HH:MM, for example 17:00"},
            },
            propose_weekly_hours,
            ["day"],
        ),
        Tool(
            "propose_closed_date",
            "Propose closing one date (holiday, time off), or reopen=true to undo a closed date.",
            {
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "note": {"type": "string", "description": "Optional reason customers see, for example Christmas"},
                "reopen": {"type": "boolean"},
            },
            propose_closed_date,
            ["date"],
        ),
        Tool(
            "propose_order_notice",
            "Propose how many hours before the pickup window starts customers must order, change or cancel.",
            {"hours": {"type": "integer", "minimum": 0, "maximum": availability.MAX_NOTICE_HOURS}},
            propose_order_notice,
            ["hours"],
        ),
        Tool(
            "confirm_pending_action",
            "Carry out the proposed change. Only after she said yes in a new message.",
            {},
            confirm_pending_action,
        ),
        Tool("discard_pending_action", "Drop the proposed change.", {}, discard_pending_action),
    ]


def respond(session: Session, conv: Conversation) -> AgentReply:
    settings = get_settings()
    pending = conv.pending_action
    system = SYSTEM_PROMPT.format(
        business_name=settings.business_name,
        date_context=date_context(settings),
        history_note=HISTORY_NOTE,
        done_context=done_context(actions.recent_done(session, conv)),
        pending_line=f"Waiting for her yes on: {pending['summary']}" if pending else "",
    )
    history = history_to_messages(conversations.recent_messages(session, conv))
    return run_agent(system, history, build_tools(session, conv))
