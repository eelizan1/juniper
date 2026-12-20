from datetime import date
from decimal import Decimal

from juniper.utils.formatting import format_date, format_datetime, format_money
from tests.conftest import local


def test_format_date():
    assert format_date(date(2026, 12, 16)) == "Wednesday, December 16"


def test_format_datetime(settings):
    assert format_datetime(local(2026, 12, 14, 12, 0), settings) == "Monday, December 14 at 12 pm"
    assert format_datetime(local(2026, 12, 14, 17, 30), settings) == "Monday, December 14 at 5:30 pm"


def test_format_money():
    assert format_money(Decimal("1234.5")) == "$1,234.50"


def test_sms_as_markdown_keeps_lines_and_literal_text():
    from juniper.utils.formatting import sms_as_markdown

    body = "Here is our menu:\n- White Sandwich Loaf $10.00\n- Garlic $15.00\n\n1. Pay at pickup"
    assert sms_as_markdown(body) == (
        "Here is our menu:  \n\\- White Sandwich Loaf \\$10.00  \n\\- Garlic \\$15.00  \n  \n1\\. Pay at pickup"
    )
