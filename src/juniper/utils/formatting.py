"""Human-friendly formatting for dates, times and money in texts and emails."""

from __future__ import annotations

import re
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


_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]<>#+!|~$])")


def sms_as_markdown(body: str) -> str:
    """Show a text message in a Markdown view (the demo chat) exactly as a phone would.

    Markdown joins single line breaks into one paragraph, reads "- " and "1." as lists and
    "$10 ... $15" as math. Escape those and turn each line break into a hard break.
    """
    lines = []
    for line in body.split("\n"):
        line = _MARKDOWN_SPECIAL.sub(r"\\\1", line)
        line = re.sub(r"^(\s*)-", r"\1\\-", line)
        line = re.sub(r"^(\s*\d+)\.", r"\1\\.", line)
        lines.append(line)
    return "  \n".join(lines)
