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
from juniper.services import actions, availability, conversations, handoff, orders, rules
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

Order statuses: PENDING_APPROVAL (a large customer order or special pickup request waiting for her OK), CREATED (placed), IN_PROGRESS (being baked), COMPLETED (picked up), CANCELLED. \
Payment is tracked separately: unpaid or paid. Allowed moves: PENDING_APPROVAL to CREATED or CANCELLED; CREATED to IN_PROGRESS or CANCELLED; \
IN_PROGRESS to COMPLETED or CANCELLED.

Rules you must follow:
- Get every number, total, status and date from tools. Never compute prices yourself.
- Every change goes through a propose_ tool first. Read back the summary and ask her to confirm. \
Call confirm_pending_action only after she replies yes in a new message. If she says no, discard it.
- One proposal can be pending at a time. To do several changes, do them one after another, except \
availability changes, which take several days or dates in one proposal.
- Orders are referred to by a reference like J-4F7Q2K. If she names a customer instead, look the order up \
with list_orders and ask if it is ambiguous.
- When an order was placed (made, created, came in) is its created date, not its pickup date. For \
"orders made today" or on any earlier day or range, call list_orders with created_from and created_to (the \
same day in both for a single day) and no status filter unless she asks for one.
- Messages to customers are sent from the Juniper number, signed with her name. Draft them in a friendly \
voice and confirm the text first (propose_customer_message), except replies in a handoff (below).
- Handoffs: a customer who replies HANDOFF asks to speak with her, and the app texts her \
"... requested to speak with you. Accept handoff?". When she answers yes, call accept_handoff; no, \
call decline_handoff. Use the waiting request she names ("yes Ana"); with only one waiting, a plain yes or \
no is for it. If she also has a proposal waiting for a yes, ask which she means. After accept, reply with \
the tool's text.
- While connected, Juniper stays quiet with that customer and forwards their texts to her. When she \
writes something meant for a connected customer, send it at once with reply_to_customer: her exact \
words, no read-back, no confirm. With more than one chat connected she starts a reply with the \
customer's name ("Ana: ..."): send it to that customer and leave the name prefix out. If it is not clear \
who it is for, ask her (list the chats by name) and send nothing yet. A question or task for you \
(orders, hours, counts) is not a reply.
- When she says end, done or disconnect for a customer, call end_handoff and reply with the tool's text; \
the customer is told Juniper is back. A chat with no texts either way for 30 minutes ends on its own. \
She can also join a customer's chat herself with connect_customer.
- A manual order needs a payment method (how the customer pays or will pay). If she did not say, ask \
before proposing it. A pickup time is optional; record it when she gives one.
- Pickup availability (weekly hours, closed dates, order notice) is hers to change. Use get_availability \
to see it and the propose_ tools to change it. Put every day or date she asked for in one proposal, \
so she confirms once (hours that differ by day need one proposal per set of hours). The order notice is \
in hours before the pickup window starts: if she gives a deadline as a day and time ("Monday 5 pm for \
Wednesday"), work out the hours. Changes apply to the very \
next customer text. They never move existing orders: if a proposal says orders are booked on that day, \
include that in the read-back so she can decide whether to message those customers.
- Pickup is usually at {pickup_location}. A customer order for another place, or for a day or time outside the \
regular pickup hours, waits for her approval the same way as a large order, with the same tools \
(list_order_approvals, propose_order_approval). One answer covers the whole order: the date, time and place. She \
can also set an order's pickup place herself with pickup_location. Older confirmed orders may still have a \
separate location request (list_location_requests, propose_location_decision).
- Large orders: {large_order_rule}
- When she says approve or decline without saying what, and both an order and a pickup location request are waiting, ask which she means.
- If a tool fails unexpectedly, tell her plainly what failed.

{history_note}

{date_context}
{recent_dates}
{done_context}
{handoff_line}
{pending_line}"""


def _recent_dates(settings) -> str:
    """The past two weeks, so the model can map 'last Friday' or 'earlier this week' to created dates."""
    today = rules.local_today(settings, clock.now())
    days = [today - timedelta(days=n) for n in range(1, 15)]
    return "Recent dates (weeks start on Monday): " + ", ".join(f"{d:%a} {d.isoformat()}" for d in days) + "."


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
                "created": formatting.format_datetime(order.created_at, settings),
            }
        )
        return view

    def get_menu() -> dict:
        return _menu(settings, settings.active_menu(rules.local_today(settings, clock.now())))

    def get_pickup_options(start_date: str | None = None) -> dict:
        return pickup_options(settings, start_date)

    def list_orders(
        status: list[str] | None = None,
        pickup_from: str | None = None,
        pickup_to: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        payment_status: str | None = None,
        search: str | None = None,
    ) -> dict:
        found = orders.list_orders(
            session,
            statuses=[OrderStatus(s) for s in status] if status else None,
            pickup_from=parse_date(pickup_from) if pickup_from else None,
            pickup_to=parse_date(pickup_to) if pickup_to else None,
            created_from=parse_date(created_from) if created_from else None,
            created_to=parse_date(created_to) if created_to else None,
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
        pickup_location: str | None = None,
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
        place = rules.check_location_request(pickup_location) if pickup_location else None
        if place:
            summary += f" Pickup at {place}."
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
            "location_request": place,
        }
        return actions.propose(session, conv, "manual_order", payload, summary)

    def propose_order_change(
        order_ref: str,
        items: list[dict] | None = None,
        pickup_date: str | None = None,
        pickup_time: str | None = None,
        notes: str | None = None,
        payment_method: str | None = None,
        pickup_location: str | None = None,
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
        if pickup_location is not None:
            pickup_location = " ".join(pickup_location.split())
            if pickup_location:
                pickup_location = rules.check_location_request(pickup_location)
            summary += f" Pickup at {pickup_location or settings.pickup_location}."
        payload = {
            "order_ref": order.ref,
            "items": items,
            "pickup_date": pickup_date,
            "pickup_time": pickup_time,
            "notes": notes,
            "payment_method": payment_method,
            "location_request": pickup_location,
        }
        return actions.propose(session, conv, "change_order", payload, summary)

    def list_location_requests() -> dict:
        found = orders.pending_location_requests(session)
        return {
            "usual_location": settings.pickup_location,
            "count": len(found),
            "requests": [baker_view(o) for o in found],
        }

    def propose_location_decision(order_ref: str, approve: bool, note: str | None = None) -> dict:
        order = orders.find_order(session, order_ref)
        if not order.location_pending:
            raise RuleError(f"Order {order.ref} has no pickup location request waiting for an answer.")
        if order.awaiting_approval:  # one answer covers the whole order
            return propose_order_approval(order_ref, approve, note)
        who = order.customer.name if order.customer and order.customer.name else "the customer"
        if approve:
            summary = f"Approve pickup at {order.location_request} for order {order.ref} ({who})."
        else:
            summary = (
                f"Decline pickup at {order.location_request} for order {order.ref} ({who}); "
                f"pickup stays at {settings.pickup_location}."
            )
        if note:
            summary += f' Adding: "{note.strip()}"'
        summary += " The customer gets a text with the answer."
        payload = {"order_ref": order.ref, "approve": bool(approve), "note": (note or "").strip() or None}
        return actions.propose(session, conv, "location_decision", payload, summary)

    def list_order_approvals() -> dict:
        found = orders.pending_approvals(session)
        return {
            "approval_threshold": settings.approval_loaf_threshold,
            "count": len(found),
            "orders": [baker_view(o) for o in found],
        }

    def propose_order_approval(order_ref: str, approve: bool, note: str | None = None) -> dict:
        order = orders.find_order(session, order_ref)
        if not order.awaiting_approval:
            raise RuleError(f"Order {order.ref} is not waiting for approval.")
        who = order.customer.name if order.customer and order.customer.name else "the customer"
        where = order.location_request if order.location_pending else orders.location_text(settings, order)
        what = (
            f"order {order.ref} ({who}, {order.loaf_count} loaves: {orders.describe_items(order)}, "
            f"pickup {baker_view(order)['pickup']} at {where})"
        )
        if approve:
            summary = f"Approve {what}. It is confirmed and the customer gets the confirmation text."
        elif order.pickup_before_request:
            summary = f"Decline {what}. It goes back to its earlier pickup and the customer is told."
        else:
            summary = f"Decline {what}. It is cancelled and the customer is told."
        if note:
            summary += f' Adding: "{note.strip()}"'
        payload = {"order_ref": order.ref, "approve": bool(approve), "note": (note or "").strip() or None}
        return actions.propose(session, conv, "order_approval", payload, summary)

    def propose_customer_message(body: str, order_ref: str | None = None, phone: str | None = None) -> dict:
        if order_ref:
            order = orders.find_order(session, order_ref)
            phone = order.customer.phone if order.customer else None
        if not phone:
            raise RuleError("Give an order reference or a phone number for the customer.")
        phone = normalize_phone(phone)
        customer = orders.get_customer_by_phone(session, phone)
        who = customer.name if customer and customer.name else phone
        summary = f'Text {who} ({phone}): "{orders.signed(settings, body)}"'
        return actions.propose(session, conv, "message_customer", {"phone": phone, "body": body.strip()}, summary)

    def reply_to_customer(body: str, phone: str | None = None) -> dict:
        sent = handoff.reply(session, phone, body, actor=ACTOR)
        return {"sent": sent}

    def accept_handoff(phone: str | None = None) -> dict:
        return {"tell_her": handoff.accept(session, phone, actor=ACTOR)}

    def decline_handoff(phone: str | None = None) -> dict:
        return {"tell_her": handoff.decline(session, phone, actor=ACTOR)}

    def connect_customer(phone: str) -> dict:
        return {"tell_her": handoff.connect(session, phone, actor=ACTOR)}

    def end_handoff(phone: str | None = None) -> dict:
        return {"tell_her": handoff.end(session, phone, actor=ACTOR)}

    def get_availability() -> dict:
        return availability.describe(availability.load(session), clock.now(), settings)

    def _booked_note(found) -> str:
        if not found:
            return ""
        refs = ", ".join(f"{o.ref} ({formatting.format_date(o.pickup_date)})" for o in found[:5])
        more = f" and {len(found) - 5} more" if len(found) > 5 else ""
        return f" Already booked then, and not moved by this: {refs}{more}."

    def _and(values: list[str]) -> str:
        return values[0] if len(values) == 1 else ", ".join(values[:-1]) + " and " + values[-1]

    def _check_edits(edits: list[dict]) -> None:
        """Apply the edits to the current values without saving, so a bad one is refused now."""
        av = availability.load(session)
        for edit in edits:
            av = actions.apply_availability_edit(av, edit)

    def propose_weekly_hours(
        days: list[str], closed: bool = False, start: str | None = None, end: str | None = None
    ) -> dict:
        weekdays = sorted({availability.parse_weekday(d) for d in days or []})
        if not weekdays:
            raise RuleError("Name at least one day of the week.")
        names = [availability.DAY_NAMES[w] for w in weekdays]
        if closed:
            edits = [{"edit": "close_weekday", "weekday": w} for w in weekdays]
            summary = f"Stop pickup on {_and([n + 's' for n in names])}."
        else:
            if not start or not end:
                raise RuleError("Give the start and end time (24-hour HH:MM), or closed=true.")
            edits = [{"edit": "day_hours", "weekday": w, "start": start, "end": end} for w in weekdays]
            label = availability.window_label(rules.parse_time(start), rules.parse_time(end))
            summary = f"Set {_and(names)} pickup hours to {label}."
        _check_edits(edits)
        today = rules.local_today(settings, clock.now())
        booked = [o for w in weekdays for o in availability.open_orders_on(session, today, weekday=w)]
        summary += _booked_note(sorted(booked, key=lambda o: o.pickup_date))
        return actions.propose(session, conv, "availability", {"edits": edits}, summary)

    def propose_closed_dates(dates: list[str], note: str | None = None, reopen: bool = False) -> dict:
        days = sorted({parse_date(d) for d in dates or []})
        if not days:
            raise RuleError("Give at least one date.")
        today = rules.local_today(settings, clock.now())
        labels = [formatting.format_date(d) for d in days]
        if reopen:
            edits = [{"edit": "reopen_date", "date": d.isoformat()} for d in days]
            summary = f"Reopen {_and(labels)} for pickup."
        else:
            past = [formatting.format_date(d) for d in days if d < today]
            if past:
                raise RuleError(f"{_and(past)} {'is' if len(past) == 1 else 'are'} in the past.")
            note = (note or "").strip()
            edits = [{"edit": "close_date", "date": d.isoformat(), "note": note} for d in days]
            that = "that day" if len(days) == 1 else "those days"
            summary = f"Close {_and(labels)}" + (f" ({note})" if note else "") + f": no pickup {that}."
            booked = [o for d in days for o in availability.open_orders_on(session, today, day=d)]
            summary += _booked_note(booked)
        _check_edits(edits)
        return actions.propose(session, conv, "availability", {"edits": edits}, summary)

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
            "Search orders. All filters optional. Dates are YYYY-MM-DD and ranges include both ends. "
            "pickup_from and pickup_to filter by pickup date; created_from and created_to by the day the order "
            "was placed. Each order comes with when it was created.",
            {
                "status": {"type": "array", "items": {"type": "string", "enum": status_enum}},
                "pickup_from": {"type": "string"},
                "pickup_to": {"type": "string"},
                "created_from": {"type": "string", "description": "Placed on or after this day"},
                "created_to": {"type": "string", "description": "Placed on or before this day"},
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
                "pickup_location": {
                    "type": "string",
                    "description": "Only if she names a pickup place other than the usual one. "
                    "Applies without approval; an empty string goes back to the usual location.",
                },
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
                "pickup_location": {
                    "type": "string",
                    "description": "Only if she names a pickup place other than the usual one. "
                    "Applies without approval; an empty string goes back to the usual location.",
                },
            },
            propose_order_change,
            ["order_ref"],
        ),
        Tool(
            "list_location_requests",
            "Older, already confirmed orders with a separate pickup location request waiting for her approval. New "
            "requests are in list_order_approvals.",
            {},
            list_location_requests,
        ),
        Tool(
            "propose_location_decision",
            "Propose approving or declining a customer's pickup location request. The customer is texted the answer.",
            {
                "order_ref": {"type": "string"},
                "approve": {"type": "boolean"},
                "note": {"type": "string", "description": "Optional words for the customer, for example a reason"},
            },
            propose_location_decision,
            ["order_ref", "approve"],
        ),
        Tool(
            "list_order_approvals",
            "Customer orders waiting for her approval before they are confirmed: over the usual loaf count, or a "
            "different pickup day, time or place.",
            {},
            list_order_approvals,
        ),
        Tool(
            "propose_order_approval",
            "Propose approving (confirms it) or declining a large order or special pickup waiting for her "
            "approval. Declining cancels it, or puts a changed pickup back to the earlier one. "
            "The customer is texted the answer.",
            {
                "order_ref": {"type": "string"},
                "approve": {"type": "boolean"},
                "note": {"type": "string", "description": "Optional words for the customer, for example a reason"},
            },
            propose_order_approval,
            ["order_ref", "approve"],
        ),
        Tool(
            "propose_customer_message",
            "Propose a text to a customer, by order reference or phone.",
            {"body": {"type": "string"}, "order_ref": {"type": "string"}, "phone": {"type": "string"}},
            propose_customer_message,
            ["body"],
        ),
        Tool(
            "reply_to_customer",
            "Send her words to a connected customer, right away and signed. "
            "phone may be left out when only one chat is connected.",
            {"body": {"type": "string"}, "phone": {"type": "string"}},
            reply_to_customer,
            ["body"],
        ),
        Tool(
            "accept_handoff",
            "She said yes to a customer's HANDOFF request: connect them. phone may be left out when only one "
            "request is waiting.",
            {"phone": {"type": "string"}},
            accept_handoff,
        ),
        Tool(
            "decline_handoff",
            "She said no to a customer's HANDOFF request: the customer stays with Juniper and is told. phone "
            "may be left out when only one request is waiting.",
            {"phone": {"type": "string"}},
            decline_handoff,
        ),
        Tool(
            "connect_customer",
            "She wants to join a customer's chat herself, without a request.",
            {"phone": {"type": "string"}},
            connect_customer,
            ["phone"],
        ),
        Tool(
            "end_handoff",
            "She is done with a connected customer: give the chat back to Juniper and tell the customer. "
            "phone may be left out when only one chat is connected.",
            {"phone": {"type": "string"}},
            end_handoff,
        ),
        Tool(
            "get_availability",
            "Current pickup hours for each weekday, upcoming closed dates and the order notice period.",
            {},
            get_availability,
        ),
        Tool(
            "propose_weekly_hours",
            "Propose new regular pickup hours for one or more weekdays (all get the same hours), "
            "or closed=true to stop pickup on them. One proposal for all the days she named.",
            {
                "days": {
                    "type": "array",
                    "items": {"type": "string", "enum": [d.lower() for d in availability.DAY_NAMES]},
                },
                "closed": {"type": "boolean"},
                "start": {"type": "string", "description": "24-hour HH:MM, for example 12:00"},
                "end": {"type": "string", "description": "24-hour HH:MM, for example 17:00"},
            },
            propose_weekly_hours,
            ["days"],
        ),
        Tool(
            "propose_closed_dates",
            "Propose closing one or more dates (holiday, time off), or reopen=true to undo closed dates. "
            "One proposal for all the dates she named; list every date of a range.",
            {
                "dates": {"type": "array", "items": {"type": "string", "description": "YYYY-MM-DD"}},
                "note": {"type": "string", "description": "Optional reason customers see, for example Christmas"},
                "reopen": {"type": "boolean"},
            },
            propose_closed_dates,
            ["dates"],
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


def large_order_rule(settings) -> str:
    limit = settings.approval_loaf_threshold
    if not limit:
        return "no approval step."
    return (
        f"a customer order of more than {limit} loaves waits for her approval (status PENDING_APPROVAL) after "
        "the customer confirmed the amount, and she gets a text about it. She approves or declines with "
        "list_order_approvals, then propose_order_approval. If she answers without naming the order and only "
        "one is waiting, use that one; otherwise ask which. Approving confirms it; declining cancels it. The "
        "customer is texted either way. Orders she enters herself never need approval."
    )


def _handoff_line(session: Session) -> str:
    state = handoff.describe(session)

    def lines(rows):
        return "\n".join(f'- {h["customer"]}, last said: "{h["last_said"]}"' for h in rows) or "- none"

    return (
        f"Handoff requests waiting for her yes or no:\n{lines(state['waiting'])}\n"
        f"Connected chats (her replies go to these customers):\n{lines(state['connected'])}"
    )


def respond(session: Session, conv: Conversation) -> AgentReply:
    settings = get_settings()
    pending = conv.pending_action
    system = SYSTEM_PROMPT.format(
        business_name=settings.business_name,
        date_context=date_context(settings),
        recent_dates=_recent_dates(settings),
        history_note=HISTORY_NOTE,
        pickup_location=settings.pickup_location or "the usual pickup spot",
        large_order_rule=large_order_rule(settings),
        done_context=done_context(actions.recent_done(session, conv)),
        handoff_line=_handoff_line(session),
        pending_line=f"Waiting for her yes on: {pending['summary']}" if pending else "",
    )
    history = history_to_messages(conversations.recent_messages(session, conv))
    return run_agent(system, history, build_tools(session, conv))
