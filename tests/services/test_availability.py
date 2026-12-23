"""Pickup availability stored in the database: seeding, edits, and the rules reading live values."""

from datetime import date, time

import pytest

from juniper.config import get_settings, use_availability
from juniper.models import AvailabilitySetting
from juniper.services import availability, rules
from juniper.services.rules import RuleError
from tests.conftest import local

# Week of December 14, 2026: Mon 14 ... Sun 20. Christmas is Friday the 25th.
MON, TUE, FRI = date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 18)
XMAS = date(2026, 12, 25)


def test_first_load_seeds_from_config(session, settings):
    assert session.get(AvailabilitySetting, availability.ROW_ID) is None
    av = availability.load(session)
    assert session.get(AvailabilitySetting, availability.ROW_ID).updated_by == "config.yaml"
    assert av.schedule == settings.schedule
    assert av.order_cutoff_hours == settings.order_cutoff_hours
    assert availability.from_data(availability.to_data(av)) == av


@pytest.mark.usefixtures("five_day_week")
def test_saved_changes_are_what_the_next_refresh_sees(session):
    av = availability.set_notice(availability.load(session), 72)
    availability.save(session, av, "baker agent")
    use_availability(None)  # another process, or a restart after a redeploy
    assert get_settings().order_cutoff_hours == 48
    availability.refresh(session)
    assert get_settings().order_cutoff_hours == 72
    # Everything else still comes from config.yaml.
    assert get_settings().business_name == "Juniper Sourdough"


@pytest.mark.usefixtures("five_day_week")
def test_reset_to_config(session):
    availability.save(session, availability.set_notice(availability.load(session), 24), "baker agent")
    availability.reset_to_config(session, "command line")
    assert availability.load(session).order_cutoff_hours == 48


def test_new_hours_make_a_window_and_reuse_matching_ones(session):
    av = availability.load(session)
    changed = availability.set_day_hours(av, MON.weekday(), "13:00", "18:30")
    window = changed.windows[changed.schedule[0]]
    assert (window.start, window.end, window.label) == (time(13), time(18, 30), "1 pm to 6:30 pm")
    assert "afternoon" in changed.windows  # kept for orders that already refer to it
    same = availability.set_day_hours(av, 5, "17:00", "22:00")  # Saturday, the evening hours
    assert same.schedule[5] == "evening"


@pytest.mark.parametrize("start, end", [("17:00", "12:00"), ("noon", "17:00"), (None, "17:00")])
def test_bad_hours_are_refused(session, start, end):
    with pytest.raises(RuleError):
        availability.set_day_hours(availability.load(session), 0, start, end)


def test_bad_notice_is_refused(session):
    with pytest.raises(RuleError):
        availability.set_notice(availability.load(session), -1)
    with pytest.raises(RuleError):
        availability.set_notice(availability.load(session), "soon")


@pytest.mark.usefixtures("five_day_week")
def test_closed_date_is_not_a_pickup_day(session):
    av = availability.set_closed_date(availability.load(session), XMAS, "Christmas")
    availability.save(session, av, "baker agent")
    s = get_settings()
    assert rules.window_for_date(s, XMAS) is None
    check = rules.check_pickup_date(s, XMAS, local(2026, 12, 13, 9))
    assert not check.ok and "closed on Friday, December 25 (Christmas)" in check.reason
    assert XMAS not in rules.next_pickup_dates(s, local(2026, 12, 13, 9), count=10)

    availability.save(session, availability.reopen_date(av, XMAS), "baker agent")
    assert rules.window_for_date(get_settings(), XMAS).key == "evening"


@pytest.mark.usefixtures("five_day_week")
def test_closing_a_weekday_and_changing_notice_apply_to_the_rules(session):
    av = availability.close_weekday(availability.load(session), TUE.weekday())
    av = availability.set_notice(av, 24)
    availability.save(session, av, "baker agent")
    s = get_settings()
    assert rules.window_for_date(s, TUE) is None
    assert rules.order_cutoff(s, FRI) == local(2026, 12, 17, 17)  # Friday 5 pm minus 24 hours
    assert "Tuesday" not in " ".join(rules.availability_lines(s))


@pytest.mark.usefixtures("five_day_week")
def test_welcome_text_lists_upcoming_closed_days(session):
    from juniper.agents import customer

    availability.save(session, availability.set_closed_date(availability.load(session), XMAS, "Christmas"), "x")
    text = customer.welcome_text(get_settings(), "Ana Lee")
    assert "Closed Friday, December 25 (Christmas)." in text
