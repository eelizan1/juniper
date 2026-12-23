import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from juniper.config import base_settings, get_settings, use_availability
from juniper.models import database as db
from juniper.services import messaging, orders
from juniper.utils import clock

TZ = ZoneInfo("America/New_York")
PHONE = "+15551234567"


def local(*args) -> datetime:
    return datetime(*args, tzinfo=TZ)


@pytest.fixture
def settings():
    return get_settings()


@pytest.fixture
def fresh_db(tmp_path):
    """An empty database: a temporary SQLite file, or TEST_DATABASE_URL (for example Postgres in CI) wiped clean."""
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if url:
        db.configure(url)
        db.reset_database()
    else:
        db.configure(f"sqlite:///{tmp_path / 'test.db'}")


@pytest.fixture
def session(fresh_db):
    with db.session_scope() as s:
        yield s


@pytest.fixture
def customer_emails_on():
    """Turn customer confirmation emails on (and with them the email onboarding question) for one test."""
    s = get_settings()
    before = s.confirmation_channels
    object.__setattr__(s, "confirmation_channels", ("text", "email"))  # Settings is frozen
    yield s
    object.__setattr__(s, "confirmation_channels", before)


@pytest.fixture(autouse=True)
def simulated_sms():
    """Never send a real text or email from a test, whatever a local .env sets."""
    messaging.set_transports(sms=messaging.SimulatorSmsTransport(), email=messaging.OutboxEmailTransport())
    yield


@pytest.fixture(autouse=True)
def config_availability():
    """Start every test on config.yaml's pickup hours, whatever an earlier test saved."""
    use_availability(None)
    yield
    use_availability(None)


@pytest.fixture(autouse=True)
def frozen_clock():
    # Sunday, December 13, 2026, 9:00 am local.
    clock.set_now(local(2026, 12, 13, 9, 0))
    yield
    clock.set_now(None)


@pytest.fixture
def customer(session):
    """A customer with name and email on file, ready to order."""
    c = orders.get_or_create_customer(session, PHONE)
    orders.update_customer_details(session, c, "customer agent", name="Ana Baker", email="ana@example.com")
    return c


@pytest.fixture
def five_day_week():
    """A Monday to Friday schedule with two windows and 48 hours of notice, for tests of the general rules
    that should not depend on the bakery's current hours in config.yaml."""
    s = base_settings()
    before = (s.schedule, s.order_cutoff_hours)
    schedule = {0: "afternoon", 1: "evening", 2: "afternoon", 3: "evening", 4: "evening"}
    object.__setattr__(s, "schedule", schedule)  # Settings is frozen
    object.__setattr__(s, "order_cutoff_hours", 48)
    yield s
    object.__setattr__(s, "schedule", before[0])
    object.__setattr__(s, "order_cutoff_hours", before[1])
