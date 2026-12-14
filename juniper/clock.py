"""Current time, overridable for demos and tests.

Set JUNIPER_NOW (ISO 8601, for example 2026-12-14T09:00:00-05:00) to start the clock at
that moment; it then runs forward in real time. Tests call set_now() to freeze it.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

_override: datetime | None = None
_started = datetime.now(timezone.utc)
_last_tick: datetime | None = None


def set_now(value: datetime | None) -> None:
    global _override
    _override = value


def now() -> datetime:
    """Timezone-aware current time in UTC."""
    if _override is not None:
        return _override.astimezone(timezone.utc)
    env = os.environ.get("JUNIPER_NOW")
    if env:
        elapsed = datetime.now(timezone.utc) - _started
        return datetime.fromisoformat(env).astimezone(timezone.utc) + elapsed
    return datetime.now(timezone.utc)


def tick() -> datetime:
    """Like now(), but strictly increasing within the process, for ordering messages."""
    global _last_tick
    value = now()
    if _last_tick is not None and value <= _last_tick:
        value = _last_tick + timedelta(microseconds=1)
    _last_tick = value
    return value
