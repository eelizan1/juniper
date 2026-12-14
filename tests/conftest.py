from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from juniper import clock, db
from juniper.config import get_settings

TZ = ZoneInfo("America/New_York")


def local(*args) -> datetime:
    return datetime(*args, tzinfo=TZ)


@pytest.fixture
def settings():
    return get_settings()


@pytest.fixture
def session(tmp_path):
    db.configure(f"sqlite:///{tmp_path / 'test.db'}")
    with db.session_scope() as s:
        yield s


@pytest.fixture(autouse=True)
def frozen_clock():
    # Sunday, December 13, 2026, 9:00 am local.
    clock.set_now(local(2026, 12, 13, 9, 0))
    yield
    clock.set_now(None)
