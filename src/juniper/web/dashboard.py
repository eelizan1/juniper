"""The JSON API behind the React baker dashboard (the juniper-ui repository).

Everything under /api needs the baker's sign-in (see juniper.web.auth). Changes go through the same services as
the baker's texts, so the rules, the audit log and the customer texts are the same. Errors are
{"error": code, "message": words for the baker, when there are any}.

The simulator, sample data and clear data routes only exist with ENABLE_TEST_TOOLS on and real texting off.
ENABLE_CLEAR_DATA adds the clear data route alone, whether or not texting is real.
"""

from __future__ import annotations

import hmac
import logging
from dataclasses import replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from juniper.config import Secrets, Settings, get_settings
from juniper.models import (
    AuditLog,
    Conversation,
    Customer,
    EmailOutbox,
    InboundSms,
    Message,
    Order,
    OrderItem,
    OrderStatus,
    Problem,
    TextDelivery,
    Turn,
)
from juniper.models.database import session_scope
from juniper.services import availability, conversations, orders, router, seed
from juniper.services.rules import RuleError
from juniper.utils import clock
from juniper.utils.phone import normalize_phone
from juniper.web import auth

log = logging.getLogger("juniper.web")

# Stands in for the baker's phone number, so the dashboard need not know it.
BAKER = "baker"
ACTOR = "baker"
MAX_TEXT_LENGTH = 1600
MAX_NOTE_LENGTH = 300
# The newest rows sent to the dashboard. Far above what the bakery has; keeps a page load bounded.
MAX_ORDERS = 5000
MAX_TEXTS = 5000
MAX_TURNS = 100
MAX_PROBLEMS = 100
PROBLEM_DAYS = 30
COST_WEEKS = 8

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TEXT_LENGTH)]


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str | None = None):
        super().__init__(message or code)
        self.status, self.code, self.message = status, code, message


class LoginBody(BaseModel):
    password: str = Field(max_length=500)


class OrderActionBody(BaseModel):
    action: Literal["approve", "decline", "start", "complete", "cancel", "mark_paid", "mark_unpaid"]
    # The order's updatedAt as the dashboard last saw it. A change made from an old view is refused.
    expected_updated_at: str
    note: str | None = Field(default=None, max_length=MAX_NOTE_LENGTH)


class SimulatorBody(BaseModel):
    id: UUID  # made by the browser for each text, so a repeated request is not answered twice
    phone: str = Field(pattern=r"^(baker|\+1\d{10})$")
    text: Text


class ClearBody(BaseModel):
    # Spelled out, so that no other request can do it by accident.
    confirm: Literal["delete everything"]


# ---------------------------------------------------------------- what the dashboard reads


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _bakery(settings: Settings) -> dict:
    windows = [settings.windows.get(settings.schedule.get(day, "")) for day in range(7)]
    return {
        "name": settings.business_name,
        "baker_name": settings.baker_label,
        "pickup_location": settings.pickup_location_name or settings.pickup_location,
        "pickup_address": settings.pickup_location,
        "payment_methods": [settings.payment_label(m) for m in settings.payment_methods],
        "menu": [
            {
                "key": item.key,
                "name": item.name,
                "price": float(item.price),
                "active": item.active,
                "description": item.description,
                "variants": list(item.variants),
                "available_until": item.available_until.isoformat() if item.available_until else None,
            }
            for item in settings.menu.values()
        ],
        # One entry per weekday, Monday first; null means no pickup that day.
        "weekly_hours": [
            {"start": w.start.strftime("%H:%M"), "end": w.end.strftime("%H:%M")} if w else None for w in windows
        ],
        "order_notice_hours": settings.order_cutoff_hours,
        "same_day_orders": settings.same_day_orders,
        "approval_loaf_threshold": settings.approval_loaf_threshold,
    }


def _order_row(settings: Settings, order: Order) -> dict:
    return {
        "id": str(order.id),
        "ref": order.ref,
        "customer_name": order.customer.name,
        "phone": order.customer.phone,
        "status": order.status.value,
        "items": [
            {
                "key": i.item_key,
                "name": i.item_name,
                "variant": i.variant,
                "qty": i.quantity,
                "price": float(i.unit_price),
            }
            for i in order.items
        ],
        "items_text": orders.describe_items(order),
        "loaves": order.loaf_count,
        "total": float(order.total or Decimal("0")),
        "pickup_date": order.pickup_date.isoformat(),
        "pickup_time": order.pickup_time.strftime("%H:%M") if order.pickup_time else None,
        "location": orders.location_text(settings, order),
        "payment_method": order.payment_method,
        "payment_status": order.payment_status.value,
        "notes": order.notes,
        "source": order.source.value,
        "location_request": order.location_request,
        "location_status": order.location_status.value if order.location_status else None,
        "before_request": order.pickup_before_request,
        "placed_at": _iso(order.created_at),
        "createdAt": _iso(order.created_at),
        "updatedAt": _iso(order.updated_at),
    }


def dashboard_data(session: Session, secrets: Secrets) -> dict:
    """Everything the dashboard shows, read in one go. The Admin assistant's chat is not a text thread, so it is
    left out."""
    availability.refresh(session)
    settings = get_settings()
    convs = session.scalars(select(Conversation).where(Conversation.phone != conversations.ADMIN_KEY)).all()
    phones = {c.id: BAKER if c.phone == secrets.baker_phone else c.phone for c in convs}
    newest = select(Message).where(Message.conversation_id.in_(phones)).order_by(Message.sent_at.desc())
    texts = reversed(session.scalars(newest.limit(MAX_TEXTS)).all())
    order_rows = orders.list_orders(session, limit=MAX_ORDERS)
    customers = session.scalars(select(Customer).where(Customer.phone.is_not(None)).order_by(Customer.created_at))
    return {
        "bakery": _bakery(settings),
        "orders": [_order_row(settings, o) for o in order_rows],
        "customers": [{"id": str(c.id), "phone": c.phone, "name": c.name} for c in customers],
        "texts": [
            {
                "id": str(m.id),
                "phone": phones[m.conversation_id],
                "direction": m.direction.value,
                "author": m.author,
                "body": m.body,
                "sent_at": _iso(m.sent_at),
            }
            for m in texts
        ],
        "chats": [
            {
                "id": str(c.id),
                "phone": phones[c.id],
                "role": c.role.value,
                "pending_action": {k: c.pending_action.get(k) for k in ("kind", "summary")}
                if c.pending_action
                else None,
                "handoff": c.handoff,
                "handoff_at": _iso(c.handoff_at),
                "handoff_requested_at": _iso(c.handoff_requested_at),
            }
            for c in convs
        ],
        "closed_dates": [{"date": d.isoformat(), "note": n or None} for d, n in sorted(settings.closed_dates.items())],
    }


def activity_data(session: Session, secrets: Secrets) -> dict:
    """What went wrong lately, what Juniper did with each text, and what the AI cost by week."""

    def shown(phone: str | None) -> str | None:
        return BAKER if phone == secrets.baker_phone else phone

    now = clock.now()
    problems = session.scalars(
        select(Problem)
        .where(Problem.last_at >= now - timedelta(days=PROBLEM_DAYS))
        .order_by(Problem.last_at.desc())
        .limit(MAX_PROBLEMS)
    ).all()
    turns = session.scalars(select(Turn).order_by(Turn.received_at.desc()).limit(MAX_TURNS)).all()
    ids = [i for t in turns for i in t.message_ids or []]
    deliveries: dict[str, list[TextDelivery]] = {}
    for row in session.scalars(select(TextDelivery).where(TextDelivery.message_id.in_(ids))):
        deliveries.setdefault(row.message_id, []).append(row)
    return {
        "problems": [
            {
                "id": str(p.id),
                "kind": p.kind,
                "phone": shown(p.phone),
                "summary": p.summary,
                "detail": p.detail,
                "count": p.count,
                "first_at": _iso(p.first_at),
                "last_at": _iso(p.last_at),
            }
            for p in problems
        ],
        "turns": [
            {
                "id": str(t.id),
                "phone": shown(t.phone),
                "status": t.status,
                "body": t.body,
                "reply": t.reply,
                "note": t.note,
                "steps": t.steps or [],
                "model": t.model,
                "input_tokens": t.input_tokens,
                "output_tokens": t.output_tokens,
                "cost": float(t.cost) if t.cost is not None else None,
                "received_at": _iso(t.received_at),
                "finished_at": _iso(t.finished_at),
                "deliveries": [
                    {"phone": shown(d.phone), "status": d.status, "error": d.error}
                    for i in t.message_ids or []
                    for d in deliveries.get(i, [])
                ],
            }
            for t in turns
        ],
        "weeks": _weekly_costs(session, now),
    }


def _weekly_costs(session: Session, now: datetime) -> list[dict]:
    """One entry for each of the last weeks, Monday to Sunday in the bakery's time zone, oldest first."""
    zone = get_settings().timezone
    today = now.astimezone(zone).date()
    this_week = today - timedelta(days=today.weekday())
    weeks = {
        this_week - timedelta(weeks=n): {"texts": 0, "cost": Decimal(0), "unpriced": 0}
        for n in reversed(range(COST_WEEKS))
    }
    since = datetime.combine(min(weeks), time(), tzinfo=zone)
    for received_at, cost in session.execute(select(Turn.received_at, Turn.cost).where(Turn.received_at >= since)):
        day = received_at.astimezone(zone).date()
        week = weeks.get(day - timedelta(days=day.weekday()))
        if week is None:
            continue
        week["texts"] += 1
        week["cost"] += cost or 0
        week["unpriced"] += cost is None
    return [{**week, "week": day.isoformat(), "cost": float(week["cost"])} for day, week in weeks.items()]


# ---------------------------------------------------------------- changes


def change_order(session: Session, ref: str, body: OrderActionBody) -> dict:
    """Carry out one order button, by the same code as the baker's texts."""
    availability.refresh(session)
    # Lock the row, so two clicks at once are checked one after the other (SQLite has no row locks).
    session.execute(select(Order.id).where(Order.ref == ref).with_for_update())
    order = orders.find_order(session, ref)
    if _iso(order.updated_at) != body.expected_updated_at:
        raise RuleError(f"Order {order.ref} has changed since this page loaded. Check it and try again.")
    note = (body.note or "").strip() or None
    texts_customer = False
    match body.action:
        case "approve" | "decline":
            # Also answers a pickup place request on an order that is already confirmed.
            decide = orders.decide_order_approval if order.awaiting_approval else orders.decide_location_request
            decide(session, order, approve=body.action == "approve", actor=ACTOR, note=note)
            texts_customer = True
        case "cancel":
            orders.cancel_order(session, order, actor=ACTOR, by_customer=False, reason=note)
            texts_customer = True
        case "start":
            orders.set_status(session, order, OrderStatus.IN_PROGRESS, actor=ACTOR)
        case "complete":
            orders.set_status(session, order, OrderStatus.COMPLETED, actor=ACTOR)
        case "mark_paid":
            orders.mark_paid(session, order, actor=ACTOR)
        case "mark_unpaid":
            orders.mark_unpaid(session, order, actor=ACTOR)
    texted = texts_customer and bool(order.customer.phone) and "text" in get_settings().confirmation_channels
    return {"ok": True, "customer_texted": texted}


def sample_missing(session: Session) -> bool:
    """True when none of the sample customers are there yet."""
    phones = [normalize_phone(phone) for phone, _, _ in seed.SAMPLE_CUSTOMERS]
    return session.scalar(select(Customer.id).where(Customer.phone.in_(phones)).limit(1)) is None


def clear_data(session: Session) -> None:
    """Delete every order, customer, text and log entry, and the closed dates. Weekly hours and notice stay."""
    log_tables = (AuditLog, EmailOutbox, Turn, TextDelivery, Problem)
    for table in (*log_tables, OrderItem, Order, Customer, Message, Conversation, InboundSms):
        session.execute(delete(table))
    availability.save(session, replace(availability.load(session), closed_dates={}), ACTOR)


# ---------------------------------------------------------------- routes


def _error(status: int, code: str, message: str | None = None) -> JSONResponse:
    content = {"error": code, **({"message": message} if message else {})}
    return JSONResponse(content, status_code=status, headers={"Cache-Control": "no-store"})


def add_dashboard(app: FastAPI, secrets: Secrets) -> None:
    """Add the /api routes to the web server."""
    throttle = auth.LoginThrottle()
    test_tools = secrets.test_tools_allowed
    if secrets.test_tools_enabled and not test_tools:
        log.warning("ENABLE_TEST_TOOLS is ignored while ENABLE_SMS_TWILIO is on")
    if secrets.clear_data_enabled:
        log.warning("ENABLE_CLEAR_DATA is on: the dashboard can delete every order. Turn it off before real orders")

    def from_dashboard(request: Request, response: Response) -> None:
        response.headers["Cache-Control"] = "no-store"
        if request.headers.get(auth.APP_HEADER) != "1":
            raise ApiError(403, "not_allowed")

    def is_signed_in(request: Request) -> bool:
        return secrets.app_password_problem() is None and auth.token_valid(
            secrets.app_password, request.cookies.get(auth.COOKIE)
        )

    def signed_in(request: Request) -> None:
        if not is_signed_in(request):
            raise ApiError(401, "signed_out")

    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError) -> JSONResponse:
        return _error(exc.status, exc.code, exc.message)

    @app.exception_handler(RuleError)
    async def rule_error(_: Request, exc: RuleError) -> JSONResponse:
        return _error(409, "refused", str(exc))

    @app.exception_handler(RequestValidationError)
    async def bad_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        return _error(400, "bad_request")

    public = APIRouter(prefix="/api", dependencies=[Depends(from_dashboard)])
    private = APIRouter(prefix="/api", dependencies=[Depends(from_dashboard), Depends(signed_in)])

    @public.get("/session")
    def session_state(request: Request) -> dict:
        signed = is_signed_in(request)
        return {
            "signed_in": signed,
            "test_tools": signed and test_tools,
            "clear_data": signed and secrets.clear_data_allowed,
        }

    @public.post("/login")
    def login(body: LoginBody, response: Response) -> dict:
        if problem := secrets.app_password_problem():
            raise ApiError(503, "no_password_set", problem)
        if throttle.blocked():
            raise ApiError(429, "too_many_tries")
        if not hmac.compare_digest(body.password.encode(), secrets.app_password.encode()):
            throttle.record_failure()
            raise ApiError(401, "wrong_password")
        response.set_cookie(
            auth.COOKIE,
            auth.make_token(secrets.app_password),
            max_age=auth.SESSION_DAYS * 86400,
            path="/api",
            httponly=True,
            samesite="strict",
            secure=secrets.hosted,  # a local SQLite run is plain http
        )
        return {"signed_in": True}

    @public.post("/logout")
    def logout(response: Response) -> dict:
        response.delete_cookie(auth.COOKIE, path="/api", httponly=True, samesite="strict", secure=secrets.hosted)
        return {"signed_in": False}

    @private.get("/dashboard")
    def dashboard() -> dict:
        with session_scope() as session:
            return dashboard_data(session, secrets)

    @private.get("/activity")
    def activity() -> dict:
        with session_scope() as session:
            return activity_data(session, secrets)

    @private.post("/orders/{ref}/action")
    def order_action(ref: str, body: OrderActionBody) -> dict:
        with session_scope() as session:
            return change_order(session, ref, body)

    if test_tools:

        @private.post("/test/text")
        def simulator_text(body: SimulatorBody) -> dict:
            phone = secrets.baker_phone if body.phone == BAKER else body.phone
            if body.phone != BAKER and phone == secrets.baker_phone:
                raise ApiError(400, "bad_request")
            try:
                with session_scope() as session:
                    session.add(InboundSms(message_sid=f"simulator-{body.id}", from_phone=phone))
            except IntegrityError:
                raise ApiError(409, "duplicate") from None
            return {"ok": True, "replied": router.handle_inbound(phone, body.text) is not None}

        @private.post("/test/sample")
        def sample() -> dict:
            with session_scope() as session:
                availability.refresh(session)
                if not sample_missing(session):
                    return {"status": "already_loaded", "customers_added": 0, "orders_added": 0}
                before = _counts(session)
            seed.seed()
            with session_scope() as session:
                after = _counts(session)
            return {
                "status": "loaded",
                "customers_added": after[0] - before[0],
                "orders_added": after[1] - before[1],
            }

    if secrets.clear_data_allowed:

        @private.post("/test/clear")
        def clear(body: ClearBody) -> dict:
            with session_scope() as session:
                clear_data(session)
            return {"ok": True}

    app.include_router(public)
    app.include_router(private)


def _counts(session: Session) -> tuple[int, int]:
    """Customers with a phone, and orders."""
    return (
        session.scalar(select(func.count()).select_from(Customer).where(Customer.phone.is_not(None))) or 0,
        session.scalar(select(func.count()).select_from(Order)) or 0,
    )
