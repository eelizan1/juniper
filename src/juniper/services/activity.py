"""What Juniper did with each text, and what went wrong.

Each incoming text is one row in turns. While it is being handled, the agent loop and send_text add to the
current Trace, which is saved when the turn ends. Problems are rows in the problems table; juniper.services.monitor
emails them, and the dashboard's Activity page shows both.

Keeping this record must never get in the way of an answer, so a failure to write it is only logged.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from juniper.models import Problem, Turn
from juniper.models.database import session_scope
from juniper.utils import clock

log = logging.getLogger("juniper.activity")

# US dollars per million tokens: input, output, cache read. Checked 2026-12-30 against Anthropic's price list.
# A model that is not here is recorded with its tokens and no cost.
PRICES = {
    "claude-sonnet-5-5": ("2", "10", "0.10"),
    "claude-sonnet-5-6": ("2", "10", "0.10"),
    "claude-sonnet-5": ("2", "10", "0.20"),
    "claude-opus-5-5": ("4", "20", "0.20"),
    "claude-opus-5-6": ("4", "20", "0.20"),
}
CACHE_WRITE_FACTOR = Decimal("1.25")  # of the input price

MAX_RESULT_LENGTH = 500
REPEAT_WINDOW = timedelta(hours=1)


@dataclass
class Trace:
    """What is known so far about the text being handled."""

    turn_id: UUID | None  # None when the row could not be made
    phone: str
    reply: str | None = None
    note: str | None = None
    status: str | None = None  # set early when something went wrong
    problem: tuple[str, str] | None = None  # kind and summary
    steps: list[dict] = field(default_factory=list)
    texts: list[tuple[str, str]] = field(default_factory=list)  # phone, message id
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost: Decimal | None = Decimal(0)

    def texted(self, phone: str) -> bool:
        return any(to == phone for to, _ in self.texts)

    def failed(self, error: Exception | None) -> None:
        """The agent broke down. The sender gets an apology instead of an answer."""
        self.status, self.note = "failed", describe(error)
        self.problem = ("ai", f"Juniper could not answer a text from {who(self.phone)}, and apologized instead.")

    def unanswered(self, reason: str) -> None:
        self.status, self.note = "unanswered", reason
        self.problem = ("unanswered", f"A text from {who(self.phone)} got no reply.")


_current: ContextVar[Trace | None] = ContextVar("juniper_trace", default=None)


def who(phone: str) -> str:
    from juniper.config import get_secrets, get_settings
    from juniper.services.conversations import ADMIN_KEY

    if phone == ADMIN_KEY:
        return "the Admin assistant chat"
    return get_settings().baker_label if phone == get_secrets().baker_phone else phone


def describe(error: Exception | None) -> str:
    """The error in one line. Database errors go on to quote the row, which can hold a customer's text, and
    this ends up in an email."""
    if error is None:
        return "Unknown error"
    return f"{type(error).__name__}: {str(error).partition(chr(10))[0]}"[:300]


def start(session: Session, phone: str, body: str) -> UUID:
    """Record that a text arrived. If nothing more is heard of it, the monitor reports it."""
    row = Turn(phone=phone, body=body)
    session.add(row)
    session.flush()
    return row.id


@contextmanager
def turn(phone: str, body: str, turn_id: UUID | None = None) -> Iterator[Trace]:
    """Follow one text from here until it is answered."""
    if turn_id is None:
        try:
            with session_scope() as session:
                turn_id = start(session, phone, body)
        except Exception:
            log.exception("Could not record a text from %s", phone)
    trace = Trace(turn_id, phone)
    token = _current.set(trace)
    try:
        yield trace
    except Exception as exc:
        trace.unanswered(describe(exc))
        raise
    finally:
        _current.reset(token)
        _finish(trace)


def _finish(trace: Trace) -> None:
    try:
        with session_scope() as session:
            row = session.get(Turn, trace.turn_id) if trace.turn_id else None
            if row:
                row.status = trace.status or ("answered" if trace.reply or trace.texted(trace.phone) else "no_reply")
                row.reply, row.note = trace.reply, trace.note
                row.steps = trace.steps or None
                row.message_ids = [message_id for _, message_id in trace.texts] or None
                row.model, row.cost = trace.model, trace.cost
                row.input_tokens, row.output_tokens = trace.input_tokens, trace.output_tokens
                row.finished_at = clock.now()
            if trace.problem:
                kind, summary = trace.problem
                add_problem(session, kind, summary, phone=trace.phone, detail=trace.note)
    except Exception:
        log.exception("Could not record what happened to a text from %s", trace.phone)


# ---------------------------------------------------------------- what the rest of the app reports


def text_sent(phone: str, message_id: str) -> None:
    if trace := _current.get():
        trace.texts.append((phone, message_id))


def tool_called(call: str, result: str, seconds: float, failed: bool) -> None:
    if trace := _current.get():
        trace.steps.append(
            {
                "kind": "tool",
                "call": call,
                "result": result[:MAX_RESULT_LENGTH],
                "failed": failed,
                "ms": round(seconds * 1000),
            }
        )


def model_called(response: Any, seconds: float) -> None:
    trace = _current.get()
    if trace is None:
        return
    try:
        trace.steps.append({"kind": "model", "model": response.model, "ms": round(seconds * 1000)})
        trace.model = response.model
        # One entry per attempt when a fallback model took over; each is billed at its own model's price.
        for usage in response.usage.iterations or [response.usage]:
            _add_usage(trace, getattr(usage, "model", None) or response.model, usage)
    except Exception:
        trace.cost = None
        log.exception("Could not record the cost of a model call")


def _add_usage(trace: Trace, model: str, usage: Any) -> None:
    read, written = usage.cache_read_input_tokens or 0, usage.cache_creation_input_tokens or 0
    trace.input_tokens += usage.input_tokens + read + written
    trace.output_tokens += usage.output_tokens
    if model not in PRICES:
        trace.cost = None
    if trace.cost is None:
        return
    price_in, price_out, price_read = (Decimal(p) / 1_000_000 for p in PRICES[model])
    trace.cost += (
        usage.input_tokens * price_in
        + written * price_in * CACHE_WRITE_FACTOR
        + read * price_read
        + usage.output_tokens * price_out
    )


# ---------------------------------------------------------------- problems


def add_problem(session: Session, kind: str, summary: str, phone: str | None = None, detail: str | None = None) -> None:
    """Add a problem, or count it on the last one like it when that was within the hour."""
    now = clock.now()
    same = session.scalar(
        select(Problem)
        .where(Problem.kind == kind, Problem.phone == phone, Problem.summary == summary)
        .where(Problem.last_at >= now - REPEAT_WINDOW)
        .order_by(Problem.last_at.desc())
        .limit(1)
    )
    if same:
        same.count += 1
        same.last_at, same.detail = now, detail
    else:
        session.add(Problem(kind=kind, phone=phone, summary=summary, detail=detail, first_at=now, last_at=now))


def record_problem(kind: str, summary: str, phone: str | None = None, detail: str | None = None) -> None:
    """add_problem on its own, for places with no database session open."""
    try:
        with session_scope() as session:
            add_problem(session, kind, summary, phone, detail)
    except Exception:
        log.exception("Could not record a problem: %s", summary)
