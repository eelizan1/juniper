"""Business rules. Pure functions: values come from Settings, time is passed in.

The AI never decides any of this. Agents call services, services call these rules.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from juniper.config import MenuItem, PickupWindow, Settings
from juniper.models import OrderStatus
from juniper.utils.formatting import format_date, format_datetime, format_time


class RuleError(ValueError):
    """A request that breaks a business rule. The message is safe to show to people."""


# ---------------------------------------------------------------- pickup dates


def closed_note(settings: Settings, day: date) -> str | None:
    """Why a normally open day is closed ("" when no note was given), or None when it is not closed."""
    return settings.closed_dates.get(day)


def window_for_date(settings: Settings, day: date) -> PickupWindow | None:
    if day in settings.closed_dates:
        return None
    key = settings.schedule.get(day.weekday())
    return settings.windows[key] if key else None


def pickup_start(settings: Settings, day: date) -> datetime:
    window = window_for_date(settings, day)
    if window is None:
        raise RuleError(f"{format_date(day)} is not a pickup day.")
    return datetime.combine(day, window.start, tzinfo=settings.timezone)


def order_cutoff(settings: Settings, day: date) -> datetime:
    """Latest moment to order, change or cancel (as a customer) for this pickup day."""
    return pickup_start(settings, day) - timedelta(hours=settings.order_cutoff_hours)


def local_today(settings: Settings, now: datetime) -> date:
    return now.astimezone(settings.timezone).date()


@dataclass(frozen=True)
class PickupCheck:
    ok: bool
    reason: str
    window: PickupWindow | None = None
    cutoff: datetime | None = None


def check_pickup_date(settings: Settings, day: date, now: datetime) -> PickupCheck:
    window = window_for_date(settings, day)
    if window is None:
        note = closed_note(settings, day)
        if note is not None:
            why = f" ({note})" if note else ""
            return PickupCheck(False, f"We are closed on {format_date(day)}{why}, so there is no pickup that day.")
        days = ", ".join(_day_names(settings))
        return PickupCheck(False, f"{format_date(day)} is not a pickup day. Pickup days are {days}.")
    today = local_today(settings, now)
    if day < today:
        return PickupCheck(False, f"{format_date(day)} is in the past.", window)
    if day == today and not settings.same_day_orders:
        return PickupCheck(False, "Same-day orders are not accepted.", window)
    cutoff = order_cutoff(settings, day)
    if now >= cutoff:
        return PickupCheck(
            False,
            f"Orders for {format_date(day)} closed at {format_datetime(cutoff, settings)}.",
            window,
            cutoff,
        )
    return PickupCheck(True, "ok", window, cutoff)


def is_special_pickup(settings: Settings, day: date, at: time | None) -> bool:
    """A pickup outside the regular days and hours. A customer's order for one waits for the baker's approval."""
    window = window_for_date(settings, day)
    return window is None or (at is not None and not window.start <= at <= window.end)


def check_special_pickup(settings: Settings, day: date, at: time | None, now: datetime) -> PickupCheck:
    """Whether a customer may ask the baker for this day and time. Closed dates and past days are refused, and
    a regular pickup day keeps its order deadline whatever the time."""
    if at is None:
        return PickupCheck(False, "Ask the customer what time they would like to pick up first.")
    if window_for_date(settings, day) is not None or day in settings.closed_dates:
        return check_pickup_date(settings, day, now)
    if day <= local_today(settings, now):
        return PickupCheck(False, f"{format_date(day)} is too soon. Special pickup requests start tomorrow.")
    return PickupCheck(True, "ok")


def parse_time(value: str | None) -> time | None:
    """'15:00' (24-hour HH:MM) to a time. None or blank gives None."""
    if value is None or not str(value).strip():
        return None
    try:
        return time.fromisoformat(str(value).strip())
    except ValueError:
        raise RuleError(f"{value!r} is not a time in 24-hour HH:MM form, for example 15:00.") from None


def check_pickup_time(settings: Settings, day: date, at: time) -> None:
    """A pickup time must fall inside that day's window (start and end included)."""
    window = window_for_date(settings, day)
    if window is None:
        return
    if not (window.start <= at <= window.end):
        raise RuleError(
            f"{format_time(at)} is outside pickup hours on {format_date(day)} ({window.label}). "
            "Ask for a time inside that window."
        )


def availability_lines(settings: Settings) -> list[str]:
    """General pickup hours grouped by window, for example 'Monday and Wednesday, 12 pm to 5 pm'."""
    names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    by_window: dict[str, list[int]] = {}
    for weekday in sorted(settings.schedule):
        by_window.setdefault(settings.schedule[weekday], []).append(weekday)
    lines = []
    for key, days in by_window.items():
        day_names = [names[d] for d in days]
        joined = day_names[0] if len(day_names) == 1 else ", ".join(day_names[:-1]) + " and " + day_names[-1]
        lines.append(f"{joined}, {settings.windows[key].label}")
    return lines


def order_deadline_lines(settings: Settings) -> list[str]:
    """The weekly order deadline for each pickup day, for example 'Monday at 5 pm for Wednesday pickup'."""
    lines = []
    for weekday in sorted(settings.schedule):
        # Any date with this weekday works: the deadline is the same clock time every week.
        day = date(2024, 1, 1) + timedelta(days=weekday)  # January 1, 2024 was a Monday
        start = datetime.combine(day, settings.windows[settings.schedule[weekday]].start)
        cutoff = start - timedelta(hours=settings.order_cutoff_hours)
        lines.append(f"{cutoff:%A} at {format_time(cutoff)} for {day:%A} pickup")
    return lines


def order_notice_text(settings: Settings) -> str:
    """When customers must order by. Names the day and time when there is one pickup day a week and the
    deadline falls within the week before it; otherwise gives the notice period in hours."""
    if len(settings.schedule) == 1 and settings.order_cutoff_hours < 7 * 24:
        return f"Please order before {order_deadline_lines(settings)[0]}"
    return f"Please order at least {settings.order_cutoff_hours} hours before your pickup window starts"


def upcoming_closed_dates(settings: Settings, now: datetime, days: int = 60) -> list[tuple[date, str]]:
    """Closed dates from today through the next `days` days, soonest first."""
    today = local_today(settings, now)
    last = today + timedelta(days=days)
    return sorted((d, note) for d, note in settings.closed_dates.items() if today <= d <= last)


def next_pickup_dates(settings: Settings, now: datetime, count: int = 5, start: date | None = None) -> list[date]:
    """The next pickup days that can still be ordered for."""
    day = max(start or local_today(settings, now), local_today(settings, now))
    found: list[date] = []
    for _ in range(60):
        if check_pickup_date(settings, day, now).ok:
            found.append(day)
            if len(found) == count:
                break
        day += timedelta(days=1)
    return found


def orderable_menu(settings: Settings, now: datetime) -> list[MenuItem]:
    """What a customer can order now: active items that can still be picked up on an open day."""
    upcoming = next_pickup_dates(settings, now, count=1)
    return settings.active_menu(upcoming[0] if upcoming else local_today(settings, now))


def last_pickup_day(settings: Settings, item: MenuItem) -> date | None:
    """The last open pickup day for a limited-time item, or None for a regular item."""
    if item.available_until is None:
        return None
    for back in range(28):
        day = item.available_until - timedelta(days=back)
        if window_for_date(settings, day):
            return day
    return item.available_until


def check_items_available(settings: Settings, lines: tuple[PricedLine, ...], day: date) -> None:
    """Limited-time items can't be picked up after their last day."""
    for line in lines:
        item = settings.menu[line.item_key]
        if not item.available_on(day):
            raise RuleError(
                f"{item.name} is a limited-time item. The last pickup day for it is {format_date(last_pickup_day(settings, item))}."
            )


def week_bounds(day: date) -> tuple[date, date]:
    """Monday and Sunday of the week that contains day."""
    monday = day - timedelta(days=day.weekday())
    return monday, monday + timedelta(days=6)


# ---------------------------------------------------------------- pricing


@dataclass(frozen=True)
class PricedLine:
    item_key: str
    item_name: str
    variant: str | None
    quantity: int
    unit_price: Decimal
    line_total: Decimal


@dataclass(frozen=True)
class PricedOrder:
    lines: tuple[PricedLine, ...]
    total: Decimal

    @property
    def loaf_count(self) -> int:
        return sum(line.quantity for line in self.lines)


def _find_item(settings: Settings, key_or_name: str) -> MenuItem:
    needle = (key_or_name or "").strip().lower()
    for item in settings.menu.values():
        if needle in (item.key.lower(), item.name.lower()):
            return item
    raise RuleError(f"{key_or_name!r} is not on the menu.")


def price_items(settings: Settings, items: list[dict], allow_inactive: bool = False) -> PricedOrder:
    """Validate requested items against the menu and compute every price and the total.

    Each item is a dict with item_key, quantity and an optional variant.
    Identical item and variant lines are merged.
    """
    if not items:
        raise RuleError("An order needs at least one item.")
    merged: dict[tuple[str, str | None], int] = {}
    for raw in items:
        item = _find_item(settings, str(raw.get("item_key", "")))
        if not item.active and not allow_inactive:
            raise RuleError(f"{item.name} is not available right now.")
        try:
            quantity = int(raw.get("quantity", 0))
        except (TypeError, ValueError):
            raise RuleError("Quantity must be a whole number.") from None
        if quantity < 1:
            raise RuleError("Quantity must be at least 1.")
        variant = raw.get("variant") or None
        if item.variants:
            if variant is None:
                raise RuleError(f"{item.name} needs a choice of {', '.join(item.variants)}.")
            match = [v for v in item.variants if v.lower() == str(variant).strip().lower()]
            if not match:
                raise RuleError(f"{item.name} comes in {', '.join(item.variants)}, not {variant!r}.")
            variant = match[0]
        elif variant is not None:
            variant = None  # ignore stray variants on items that have none
        merged[(item.key, variant)] = merged.get((item.key, variant), 0) + quantity

    lines = []
    for (key, variant), quantity in merged.items():
        item = settings.menu[key]
        lines.append(
            PricedLine(
                item_key=key,
                item_name=item.name,
                variant=variant,
                quantity=quantity,
                unit_price=item.price,
                line_total=(item.price * quantity).quantize(Decimal("0.01")),
            )
        )
    total = sum((line.line_total for line in lines), Decimal("0.00"))
    priced = PricedOrder(tuple(lines), total)
    if settings.max_items_per_order and priced.loaf_count > settings.max_items_per_order:
        raise RuleError(f"Orders are limited to {settings.max_items_per_order} loaves.")
    return priced


def needs_approval(settings: Settings, loaf_count: int) -> bool:
    """A customer order this big waits for the baker's approval (orders.approval_loaf_threshold)."""
    limit = settings.approval_loaf_threshold
    return bool(limit) and loaf_count > limit


def check_weekly_limit(settings: Settings, loaves_already_booked: int, loaves_requested: int) -> None:
    limit = settings.weekly_loaf_limit
    if limit and loaves_already_booked + loaves_requested > limit:
        left = max(limit - loaves_already_booked, 0)
        raise RuleError(f"That week is nearly full: only {left} loaves left.")


# ---------------------------------------------------------------- lifecycle

ALLOWED_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.PENDING_APPROVAL: {OrderStatus.CREATED, OrderStatus.CANCELLED},
    OrderStatus.CREATED: {OrderStatus.IN_PROGRESS, OrderStatus.CANCELLED},
    OrderStatus.IN_PROGRESS: {OrderStatus.COMPLETED, OrderStatus.CANCELLED},
    OrderStatus.COMPLETED: set(),
    OrderStatus.CANCELLED: set(),
}


def check_transition(current: OrderStatus, new: OrderStatus) -> None:
    if new not in ALLOWED_TRANSITIONS[current]:
        raise RuleError(f"An order that is {current.value} cannot move to {new.value}.")


def check_customer_can_modify(settings: Settings, status: OrderStatus, pickup_date: date, now: datetime) -> None:
    """Customers change or cancel on their own only while CREATED (or still waiting for the baker's
    approval) and before the cutoff."""
    if status not in (OrderStatus.CREATED, OrderStatus.PENDING_APPROVAL):
        raise RuleError(
            f"This order is {status.value.replace('_', ' ').lower()}, so changes have to go through the baker."
        )
    if status == OrderStatus.CREATED and window_for_date(settings, pickup_date) is None:
        # A special day the baker approved has no window, so the notice counts back from the start of the day.
        start = datetime.combine(pickup_date, time.min, tzinfo=settings.timezone)
        late = pickup_date not in settings.closed_dates and now >= start - timedelta(hours=settings.order_cutoff_hours)
    else:
        late = window_for_date(settings, pickup_date) is not None and now >= order_cutoff(settings, pickup_date)
    if late:
        raise RuleError("The change deadline for this order has passed, so changes have to go through the baker.")


# ---------------------------------------------------------------- misc

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def check_email(email: str) -> str:
    email = (email or "").strip()
    if not _EMAIL.match(email):
        raise RuleError(f"{email!r} does not look like an email address.")
    return email.lower()


MAX_LOCATION_LENGTH = 200


def check_location_request(place: str) -> str:
    """A pickup place a customer asked for: an address or a named spot, on one line."""
    place = " ".join((place or "").split())
    if len(place) < 3:
        raise RuleError("Ask the customer for the address or place they would like to pick up at.")
    if len(place) > MAX_LOCATION_LENGTH:
        raise RuleError(f"Keep the pickup place under {MAX_LOCATION_LENGTH} characters.")
    return place


def check_payment_method(settings: Settings, method: str | None) -> str | None:
    if method in (None, ""):
        return None
    method = method.strip().lower()
    if method not in settings.payment_methods:
        raise RuleError(f"Payment methods are {', '.join(settings.payment_methods)}.")
    return method


def _day_names(settings: Settings) -> list[str]:
    names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    return [names[d] for d in sorted(settings.schedule)]
