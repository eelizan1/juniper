from datetime import date, timedelta
from decimal import Decimal

import pytest

from juniper.models import OrderStatus
from juniper.services import rules
from juniper.services.rules import RuleError
from tests.conftest import local

# Week of December 14, 2026: Mon 14, Tue 15, Wed 16, Thu 17, Fri 18, Sat 19, Sun 20.
MON, TUE, WED, THU, FRI, SAT, SUN = (date(2026, 12, d) for d in range(14, 21))


# ---------------------------------------------------------------- pickup days


@pytest.mark.usefixtures("five_day_week")
@pytest.mark.usefixtures("five_day_week")
def test_pickup_windows_follow_schedule(settings):
    assert rules.window_for_date(settings, MON).key == "afternoon"
    assert rules.window_for_date(settings, TUE).key == "evening"
    assert rules.window_for_date(settings, WED).key == "afternoon"
    assert rules.window_for_date(settings, THU).key == "evening"
    assert rules.window_for_date(settings, FRI).key == "evening"
    assert rules.window_for_date(settings, SAT) is None
    assert rules.window_for_date(settings, SUN) is None


def test_weekend_is_not_a_pickup_day(settings):
    check = rules.check_pickup_date(settings, SAT, local(2026, 12, 1, 9))
    assert not check.ok
    assert "not a pickup day" in check.reason


# ---------------------------------------------------------------- cutoff


@pytest.mark.parametrize(
    "pickup, order_by",
    [
        (MON, local(2026, 12, 12, 12)),  # Monday 12 pm -> Saturday 12 pm
        (TUE, local(2026, 12, 13, 17)),  # Tuesday 5 pm -> Sunday 5 pm
        (WED, local(2026, 12, 14, 12)),  # Wednesday 12 pm -> Monday 12 pm
        (THU, local(2026, 12, 15, 17)),  # Thursday 5 pm -> Tuesday 5 pm
        (FRI, local(2026, 12, 16, 17)),  # Friday 5 pm -> Wednesday 5 pm
    ],
)
@pytest.mark.usefixtures("five_day_week")
def test_cutoff_table_from_spec(settings, pickup, order_by):
    assert rules.order_cutoff(settings, pickup) == order_by


@pytest.mark.usefixtures("five_day_week")
def test_cutoff_boundary(settings):
    cutoff = local(2026, 12, 13, 17)  # Tuesday pickup
    assert rules.check_pickup_date(settings, TUE, cutoff - timedelta(minutes=1)).ok
    assert not rules.check_pickup_date(settings, TUE, cutoff).ok


def test_no_same_day_orders(settings):
    # Even if the cutoff were short, today is never offered.
    check = rules.check_pickup_date(settings, MON, local(2026, 12, 14, 8))
    assert not check.ok


def test_past_dates_rejected(settings):
    assert not rules.check_pickup_date(settings, MON, local(2026, 12, 20, 9)).ok


@pytest.mark.usefixtures("five_day_week")
def test_next_pickup_dates_skip_closed_days(settings):
    # Sunday 9 am: Monday closed (Sat noon), Tuesday still open until Sunday 5 pm.
    days = rules.next_pickup_dates(settings, local(2026, 12, 13, 9), 3)
    assert days == [TUE, WED, THU]
    # Sunday 6 pm: Tuesday has closed too.
    days = rules.next_pickup_dates(settings, local(2026, 12, 13, 18), 3)
    assert days == [WED, THU, FRI]


# ---------------------------------------------------------------- pricing


def test_pricing_from_config(settings):
    priced = rules.price_items(
        settings,
        [
            {"item_key": "white_sandwich", "quantity": 2},
            {"item_key": "chilli_oil_cheddar", "quantity": 1, "variant": "hot"},
        ],
    )
    assert priced.total == Decimal("44.00")
    assert priced.loaf_count == 3
    chilli = [line for line in priced.lines if line.item_key == "chilli_oil_cheddar"][0]
    assert chilli.variant == "Hot"  # normalized
    assert chilli.unit_price == Decimal("20.00")


def test_pricing_merges_duplicate_lines(settings):
    priced = rules.price_items(
        settings,
        [
            {"item_key": "white_sandwich", "quantity": 1},
            {"item_key": "Plain Sourdough Loaf", "quantity": 2},
        ],
    )
    assert len(priced.lines) == 1
    assert priced.lines[0].quantity == 3
    assert priced.total == Decimal("36.00")


@pytest.mark.parametrize(
    "items, message",
    [
        ([], "at least one item"),
        ([{"item_key": "baguette", "quantity": 1}], "not on the menu"),
        ([{"item_key": "white_sandwich", "quantity": 0}], "at least 1"),
        ([{"item_key": "chilli_oil_cheddar", "quantity": 1}], "needs a choice"),
        ([{"item_key": "chilli_oil_cheddar", "quantity": 1, "variant": "Volcanic"}], "comes in"),
    ],
)
def test_pricing_rejects_bad_items(settings, items, message):
    with pytest.raises(RuleError, match=message):
        rules.price_items(settings, items)


def test_weekly_limit(settings):
    from dataclasses import replace

    limited = replace(settings, weekly_loaf_limit=5)
    rules.check_weekly_limit(limited, 3, 2)
    with pytest.raises(RuleError, match="only 2 loaves left"):
        rules.check_weekly_limit(limited, 3, 3)
    rules.check_weekly_limit(settings, 1000, 1000)  # off by default


# ---------------------------------------------------------------- lifecycle


@pytest.mark.parametrize(
    "current, new, allowed",
    [
        (OrderStatus.CREATED, OrderStatus.IN_PROGRESS, True),
        (OrderStatus.CREATED, OrderStatus.CANCELLED, True),
        (OrderStatus.CREATED, OrderStatus.COMPLETED, False),
        (OrderStatus.IN_PROGRESS, OrderStatus.COMPLETED, True),
        (OrderStatus.IN_PROGRESS, OrderStatus.CANCELLED, True),
        (OrderStatus.IN_PROGRESS, OrderStatus.CREATED, False),
        (OrderStatus.COMPLETED, OrderStatus.CANCELLED, False),
        (OrderStatus.CANCELLED, OrderStatus.CREATED, False),
    ],
)
def test_transitions(current, new, allowed):
    if allowed:
        rules.check_transition(current, new)
    else:
        with pytest.raises(RuleError):
            rules.check_transition(current, new)


@pytest.mark.usefixtures("five_day_week")
def test_customer_can_modify_only_created_before_cutoff(settings):
    now = local(2026, 12, 13, 9)
    rules.check_customer_can_modify(settings, OrderStatus.CREATED, TUE, now)
    with pytest.raises(RuleError, match="deadline"):
        rules.check_customer_can_modify(settings, OrderStatus.CREATED, MON, now)
    with pytest.raises(RuleError, match="baker"):
        rules.check_customer_can_modify(settings, OrderStatus.IN_PROGRESS, FRI, now)


def test_email_validation():
    assert rules.check_email(" Ana@Example.com ") == "ana@example.com"
    with pytest.raises(RuleError):
        rules.check_email("not-an-email")


def test_pickup_time_inside_window(settings):
    from datetime import date, time

    wed = date(2026, 12, 16)
    rules.check_pickup_time(settings, wed, time(12, 0))
    rules.check_pickup_time(settings, wed, time(17, 0))
    with pytest.raises(rules.RuleError):
        rules.check_pickup_time(settings, wed, time(11, 59))
    with pytest.raises(rules.RuleError):
        rules.check_pickup_time(settings, wed, time(17, 30))


def test_parse_time():
    assert rules.parse_time("15:00").hour == 15
    assert rules.parse_time(None) is None
    with pytest.raises(rules.RuleError):
        rules.parse_time("3pm")


@pytest.mark.usefixtures("five_day_week")
def test_availability_lines(settings):
    assert rules.availability_lines(settings) == [
        "Monday and Wednesday, 12 pm to 5 pm",
        "Tuesday, Thursday and Friday, 5 pm to 10 pm",
    ]


# ---------------------------------------------------------------- the bakery's current hours


def test_wednesday_pickup_closes_monday_at_5pm(settings):
    assert rules.availability_lines(settings) == ["Wednesday, 12 pm to 5 pm"]
    deadline = local(2026, 12, 14, 17)
    assert rules.order_cutoff(settings, WED) == deadline
    assert rules.check_pickup_date(settings, WED, deadline - timedelta(minutes=1)).ok
    late = rules.check_pickup_date(settings, WED, deadline)
    assert not late.ok and "closed at Monday, December 14 at 5 pm" in late.reason
    assert rules.next_pickup_dates(settings, deadline, 1) == [date(2026, 12, 23)]
    for day in (MON, TUE, THU, FRI, SAT, SUN):
        assert rules.window_for_date(settings, day) is None


def test_order_notice_names_the_deadline_for_one_pickup_day(settings):
    assert rules.order_notice_text(settings) == "Please order before Monday at 5 pm for Wednesday pickup"


@pytest.mark.usefixtures("five_day_week")
def test_order_notice_is_in_hours_for_several_pickup_days(settings):
    assert rules.order_notice_text(settings) == "Please order at least 48 hours before your pickup window starts"
