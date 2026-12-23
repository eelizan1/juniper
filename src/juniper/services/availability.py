"""Live pickup availability: weekly hours, closed dates and the order notice period.

config.yaml holds the defaults. The first time the app starts on a database, they are copied into the
availability table; from then on the table is the source of truth, so changes the baker makes through
the assistant survive a redeploy (a file edit would not). refresh() loads the table and makes
get_settings() return it, and runs at the start of every turn, so a change applies to the next text.

Every edit here is a pure function on an Availability value. The baker agent proposes the edit, and the
confirmed action calls save().
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time

from sqlalchemy.orm import Session

from juniper.config import WEEKDAYS, Availability, PickupWindow, base_settings, use_availability
from juniper.models import AvailabilitySetting, Order, OrderStatus
from juniper.services.rules import RuleError, local_today, order_deadline_lines
from juniper.utils.formatting import format_date, format_time

ROW_ID = 1
MAX_NOTICE_HOURS = 14 * 24
DAY_NAMES = [d.capitalize() for d in WEEKDAYS]


# ---------------------------------------------------------------- storage


def to_data(av: Availability) -> dict:
    return {
        "windows": {
            key: {"start": w.start.strftime("%H:%M"), "end": w.end.strftime("%H:%M"), "label": w.label}
            for key, w in av.windows.items()
        },
        "schedule": {WEEKDAYS[day]: key for day, key in sorted(av.schedule.items())},
        "order_cutoff_hours": av.order_cutoff_hours,
        "closed_dates": {d.isoformat(): note for d, note in sorted(av.closed_dates.items())},
    }


def from_data(data: dict) -> Availability:
    windows = {
        key: PickupWindow(key, time.fromisoformat(w["start"]), time.fromisoformat(w["end"]), w["label"])
        for key, w in data["windows"].items()
    }
    return Availability(
        windows=windows,
        schedule={WEEKDAYS.index(day): key for day, key in data["schedule"].items() if key in windows},
        order_cutoff_hours=int(data["order_cutoff_hours"]),
        closed_dates={date.fromisoformat(d): note or "" for d, note in (data.get("closed_dates") or {}).items()},
    )


def load(session: Session) -> Availability:
    """The stored availability, seeding it from config.yaml the first time."""
    row = session.get(AvailabilitySetting, ROW_ID)
    if row is None:
        av = Availability.from_settings(base_settings())
        session.add(AvailabilitySetting(id=ROW_ID, data=to_data(av), updated_by="config.yaml"))
        session.flush()
        return av
    return from_data(row.data)


def refresh(session: Session) -> Availability:
    """Load the stored availability and make get_settings() use it."""
    av = load(session)
    use_availability(av)
    return av


def save(session: Session, av: Availability, actor: str) -> Availability:
    from juniper.services import orders  # orders imports config only; avoid a cycle at import time

    load(session)  # make sure the row exists
    row = session.get(AvailabilitySetting, ROW_ID)
    before = row.data
    row.data = to_data(av)
    row.updated_by = actor
    session.flush()
    orders.audit(session, actor, "availability_changed", before=before, after=row.data)
    use_availability(av)
    return av


def reset_to_config(session: Session, actor: str) -> Availability:
    """Throw away the baker's changes and go back to config.yaml's values."""
    return save(session, Availability.from_settings(base_settings()), actor)


# ---------------------------------------------------------------- edits


def parse_weekday(value: str) -> int:
    name = (value or "").strip().lower()
    for i, day in enumerate(WEEKDAYS):
        if name in (day, day[:3]):
            return i
    raise RuleError(f"{value!r} is not a day of the week.")


def _parse_hhmm(value: str | None, what: str) -> time:
    try:
        return time.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        raise RuleError(f"The {what} time must be 24-hour HH:MM, for example 12:00 or 17:30.") from None


def window_label(start: time, end: time) -> str:
    return f"{format_time(start)} to {format_time(end)}"


def set_day_hours(av: Availability, weekday: int, start: str | None, end: str | None) -> Availability:
    """Open a weekday for pickup from start to end (24-hour HH:MM), reusing a window with the same hours."""
    begin, finish = _parse_hhmm(start, "start"), _parse_hhmm(end, "end")
    if begin >= finish:
        raise RuleError("Pickup hours must end after they start.")
    windows = dict(av.windows)
    key = next((k for k, w in windows.items() if w.start == begin and w.end == finish), None)
    if key is None:
        # Old windows stay in the table: existing orders refer to them by key.
        key = f"h{begin.strftime('%H%M')}-{finish.strftime('%H%M')}"
        windows[key] = PickupWindow(key, begin, finish, window_label(begin, finish))
    return replace(av, windows=windows, schedule={**av.schedule, weekday: key})


def close_weekday(av: Availability, weekday: int) -> Availability:
    schedule = dict(av.schedule)
    schedule.pop(weekday, None)
    return replace(av, schedule=schedule)


def set_closed_date(av: Availability, day: date, note: str = "") -> Availability:
    return replace(av, closed_dates={**av.closed_dates, day: (note or "").strip()})


def reopen_date(av: Availability, day: date) -> Availability:
    if day not in av.closed_dates:
        raise RuleError(f"{format_date(day)} is not marked closed.")
    closed = dict(av.closed_dates)
    closed.pop(day)
    return replace(av, closed_dates=closed)


def set_notice(av: Availability, hours: int) -> Availability:
    try:
        hours = int(hours)
    except (TypeError, ValueError):
        raise RuleError("The notice period must be a whole number of hours.") from None
    if not 0 <= hours <= MAX_NOTICE_HOURS:
        raise RuleError(f"The notice period must be between 0 and {MAX_NOTICE_HOURS} hours.")
    return replace(av, order_cutoff_hours=hours)


def drop_past_closed_dates(av: Availability, today: date) -> Availability:
    return replace(av, closed_dates={d: n for d, n in av.closed_dates.items() if d >= today})


# ---------------------------------------------------------------- views


def week_lines(av: Availability) -> list[str]:
    """One line per weekday, for example 'Monday: 12 pm to 5 pm' or 'Saturday: closed'."""
    lines = []
    for i, name in enumerate(DAY_NAMES):
        key = av.schedule.get(i)
        lines.append(f"{name}: {av.windows[key].label if key else 'closed'}")
    return lines


def describe(av: Availability, now: datetime, settings) -> dict:
    today = local_today(settings, now)
    return {
        "weekly_hours": week_lines(av),
        "order_notice_hours": av.order_cutoff_hours,
        "order_deadlines": order_deadline_lines(settings),
        "closed_dates": [
            {"date": d.isoformat(), "day": format_date(d), "note": note}
            for d, note in sorted(av.closed_dates.items())
            if d >= today
        ],
    }


def open_orders_on(
    session: Session, today: date, *, day: date | None = None, weekday: int | None = None
) -> list[Order]:
    """Open (placed or in progress) orders from today on, on one date or on every such weekday."""
    from sqlalchemy import select

    query = select(Order).where(
        Order.status.in_([OrderStatus.CREATED, OrderStatus.IN_PROGRESS]), Order.pickup_date >= today
    )
    if day is not None:
        query = query.where(Order.pickup_date == day)
    found = list(session.scalars(query.order_by(Order.pickup_date)))
    if weekday is not None:
        found = [o for o in found if o.pickup_date.weekday() == weekday]
    return found
