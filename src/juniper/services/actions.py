"""Propose-then-confirm for every change an agent makes.

An agent never changes data in one step. It proposes an action; code validates it,
stores it on the conversation and returns a summary for the agent to read back. The
action only runs when the agent calls confirm in a LATER turn, that is after the person
has sent another message (their yes). Code checks that, so a model cannot skip the
confirmation, and the rules run again at confirm time in case a cutoff passed meanwhile.

The exception is run_now: the baker's approve or decline is already her answer to a question.
"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from juniper.config import get_settings
from juniper.models import AuditLog, Conversation, OrderSource, OrderStatus
from juniper.services import availability, conversations, orders, rules
from juniper.services.rules import RuleError
from juniper.utils import clock
from juniper.utils.formatting import format_datetime


def propose(session: Session, conv: Conversation, kind: str, payload: dict, summary: str) -> dict:
    conv.pending_action = {
        "kind": kind,
        "payload": payload,
        "summary": summary,
        "proposed_at_inbound": conversations.inbound_count(session, conv),
        "proposed_at": clock.now().isoformat(),
    }
    session.flush()
    return {
        "status": "awaiting_confirmation",
        "summary": summary,
        "instructions": "Read this summary back and ask the person to confirm. "
        "Call confirm_pending_action only after they reply yes.",
    }


def discard(session: Session, conv: Conversation) -> dict:
    had = conv.pending_action is not None
    conv.pending_action = None
    session.flush()
    return {"status": "discarded" if had else "nothing_pending"}


def confirm(session: Session, conv: Conversation, actor: str) -> dict:
    pending = conv.pending_action
    if not pending:
        raise RuleError("There is nothing waiting for confirmation. Propose the action first.")
    if conversations.inbound_count(session, conv) <= pending["proposed_at_inbound"]:
        raise RuleError("The person has not replied to the summary yet. Ask them to confirm and wait for their answer.")
    conv.pending_action = None
    session.flush()
    return run_now(session, conv, pending["kind"], pending["payload"], pending["summary"], actor)


def run_now(session: Session, conv: Conversation, kind: str, payload: dict, summary: str, actor: str) -> dict:
    """Carry out an action and log it for this chat."""
    result = _execute(session, conv, kind, payload, actor)
    # Remember what was done in this chat. Stored texts hold only the agent's words, not its
    # tool calls, so later turns read this log to know the action really ran.
    orders.audit(session, actor, "agent_action_done", phone=conv.phone, summary=summary, result=result)
    return result


def recent_done(session: Session, conv: Conversation, limit: int = 8) -> list[str]:
    """Actions confirmed in this chat over the last week, oldest first, as readable lines."""
    since = clock.now() - timedelta(days=7)
    rows = session.scalars(
        select(AuditLog)
        .where(AuditLog.action == "agent_action_done", AuditLog.created_at >= since)
        .order_by(AuditLog.created_at.desc())
        .limit(200)
    ).all()
    mine = [r for r in rows if (r.details or {}).get("phone") == conv.phone][:limit]
    settings = get_settings()
    return [f"{format_datetime(r.created_at, settings)}: {r.details.get('summary')}" for r in reversed(mine)]


def _execute(session: Session, conv: Conversation, kind: str, p: dict, actor: str) -> dict:
    by_customer = actor == "customer agent"

    if kind == "place_order":
        customer = orders.get_or_create_customer(session, conv.phone)
        order = orders.create_order(
            session,
            customer,
            p["items"],
            date.fromisoformat(p["pickup_date"]),
            actor=actor,
            notes=p.get("notes"),
            payment_method=p.get("payment_method"),
            source=OrderSource.text,
            pickup_time=rules.parse_time(p.get("pickup_time")),
            location_request=p.get("location_request"),
            special_pickup=bool(p.get("special_pickup")),
        )
        if order.awaiting_approval:
            return {
                "status": "waiting_for_baker_approval",
                "order_ref": order.ref,
                "note": "The order is saved but not confirmed: it waits for the baker's approval "
                "(large order, or another pickup day, time or place). The customer was texted that automatically and will get a text with her answer.",
            }
        return {
            "status": "done",
            "order_ref": order.ref,
            "note": confirmation_note(),
        }

    if kind == "manual_order":
        phone = p.get("phone")
        if phone:
            customer = orders.get_or_create_customer(session, phone)
        else:  # walk-up or market sale with no phone number
            customer = orders.Customer(name=p.get("name") or "Walk-up customer")
            session.add(customer)
            session.flush()
        if (p.get("name") and p.get("name") != customer.name) or p.get("email"):
            orders.update_customer_details(session, customer, actor, name=p.get("name"), email=p.get("email"))
        order = orders.create_order(
            session,
            customer,
            p["items"],
            date.fromisoformat(p["pickup_date"]),
            actor=actor,
            notes=p.get("notes"),
            payment_method=p.get("payment_method"),
            source=OrderSource.manual,
            enforce_schedule=False,
            pickup_time=rules.parse_time(p.get("pickup_time")),
            location_request=p.get("location_request"),
        )
        if p.get("paid"):
            orders.mark_paid(session, order, actor=actor, method=p.get("payment_method"))
        if p.get("completed"):
            orders.set_status(session, order, OrderStatus.IN_PROGRESS, actor=actor)
            orders.set_status(session, order, OrderStatus.COMPLETED, actor=actor)
        return {"status": "done", "order_ref": order.ref}

    order = orders.find_order(session, p["order_ref"]) if "order_ref" in p else None
    if order is not None and by_customer:
        _check_owner(session, conv, order)

    if kind == "change_order":
        orders.change_order(
            session,
            order,
            actor=actor,
            by_customer=by_customer,
            items=p.get("items"),
            pickup_date=date.fromisoformat(p["pickup_date"]) if p.get("pickup_date") else None,
            notes=p.get("notes"),
            payment_method=p.get("payment_method"),
            pickup_time=rules.parse_time(p.get("pickup_time")),
            location_request=p.get("location_request"),
            special_pickup=bool(p.get("special_pickup")),
        )
        result = {"status": "done", "order_ref": order.ref, "new_total": str(order.total)}
        if order.awaiting_approval:
            result["order_status"] = order.status.value
            result["note"] = "The order now waits for the baker's approval; the customer was texted that."
        return result

    if kind == "cancel_order":
        orders.cancel_order(session, order, actor=actor, by_customer=by_customer, reason=p.get("reason"))
        return {"status": "done", "order_ref": order.ref, "order_status": "CANCELLED"}

    if kind == "set_status":
        orders.set_status(session, order, OrderStatus(p["status"]), actor=actor, reason=p.get("reason"))
        return {"status": "done", "order_ref": order.ref, "order_status": order.status.value}

    if kind == "mark_paid":
        orders.mark_paid(session, order, actor=actor, method=p.get("method"))
        return {"status": "done", "order_ref": order.ref, "payment_status": "paid"}

    if kind == "location_decision":
        orders.decide_location_request(session, order, approve=bool(p["approve"]), actor=actor, note=p.get("note"))
        return {
            "status": "done",
            "order_ref": order.ref,
            "location_status": order.location_status.value,
            "order_status": order.status.value,
            "note": "The customer was texted the answer automatically.",
        }

    if kind == "order_approval":
        orders.decide_order_approval(session, order, approve=bool(p["approve"]), actor=actor, note=p.get("note"))
        return {
            "status": "done",
            "order_ref": order.ref,
            "order_status": order.status.value,
            "note": "The customer was texted the answer automatically.",
        }

    if kind == "message_customer":
        orders.message_customer(session, p["phone"], p["body"], actor=actor)
        return {"status": "done", "sent_to": p["phone"]}

    if kind == "availability":
        av = availability.load(session)
        for edit in p.get("edits") or [p]:  # older proposals held a single edit
            av = apply_availability_edit(av, edit)
        availability.save(session, av, actor)
        return {"status": "done", "availability": availability.describe(av, clock.now(), get_settings())}

    raise RuleError(f"Unknown action {kind!r}.")


def apply_availability_edit(av, p: dict):
    """Apply one proposed availability change (see the baker agent's propose_ tools) to av."""
    edit = p["edit"]
    if edit == "day_hours":
        return availability.set_day_hours(av, p["weekday"], p["start"], p["end"])
    if edit == "close_weekday":
        return availability.close_weekday(av, p["weekday"])
    if edit == "close_date":
        return availability.set_closed_date(av, date.fromisoformat(p["date"]), p.get("note") or "")
    if edit == "reopen_date":
        return availability.reopen_date(av, date.fromisoformat(p["date"]))
    if edit == "notice":
        return availability.set_notice(av, p["hours"])
    raise RuleError(f"Unknown availability change {edit!r}.")


def _check_owner(session: Session, conv: Conversation, order) -> None:
    customer = orders.get_customer_by_phone(session, conv.phone)
    if customer is None or order.customer_id != customer.id:
        raise RuleError("No order with that reference was found for this phone number.")


def confirmation_note() -> str:
    """What the agent is told went out automatically after an order is placed."""
    channels = get_settings().confirmation_channels
    sent = " and ".join(name for name in ("text", "email") if name in channels)
    return f"Confirmation {sent} sent automatically." if sent else "The order is saved."
