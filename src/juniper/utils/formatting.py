"""Human-friendly formatting for dates, times and money in texts and emails."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from juniper.config import Settings


def format_date(day: date) -> str:
    return day.strftime("%A, %B ") + str(day.day)


def format_datetime(moment: datetime, settings: Settings) -> str:
    local = moment.astimezone(settings.timezone)
    hour = local.strftime("%I").lstrip("0")
    minutes = local.strftime("%M")
    clock_text = (
        f"{hour} {local.strftime('%p').lower()}"
        if minutes == "00"
        else f"{hour}:{minutes} {local.strftime('%p').lower()}"
    )
    return f"{format_date(local.date())} at {clock_text}"


def format_money(amount: Decimal) -> str:
    return f"${amount:,.2f}"
