"""Human-friendly formatting for dates, times and money in texts and emails."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal

from juniper.config import Settings


def format_date(day: date) -> str:
    return day.strftime("%A, %B ") + str(day.day)


def format_time(moment: time | datetime) -> str:
    """3 pm, or 3:30 pm."""
    hour = moment.strftime("%I").lstrip("0")
    minutes = moment.strftime("%M")
    suffix = moment.strftime("%p").lower()
    return f"{hour} {suffix}" if minutes == "00" else f"{hour}:{minutes} {suffix}"


def format_datetime(moment: datetime, settings: Settings) -> str:
    local = moment.astimezone(settings.timezone)
    return f"{format_date(local.date())} at {format_time(local)}"


def format_money(amount: Decimal) -> str:
    return f"${amount:,.2f}"
