"""The baker's sign-in for the dashboard API: one shared password and a signed cookie.

The cookie holds an expiry time and an HMAC of it keyed by JUNIPER_APP_PASSWORD, so nothing is stored on the
server and changing the password signs everyone out. It is HttpOnly and SameSite=Strict, and every request must
also carry a header another site cannot send without a CORS grant, which this app never gives.
"""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from collections import deque

COOKIE = "juniper_session"
SESSION_DAYS = 7
APP_HEADER = "X-Juniper-App"

# Wrong passwords allowed, from everyone together, before sign-in pauses. People already signed in are not
# affected. It is not per address, because behind a proxy the sender's address can be made up.
MAX_FAILURES = 10
FAILURE_WINDOW_SECONDS = 10 * 60


def _signature(password: str, expires: int) -> str:
    return hmac.new(password.encode(), f"juniper-dashboard:{expires}".encode(), hashlib.sha256).hexdigest()


def make_token(password: str) -> str:
    expires = int(time.time()) + SESSION_DAYS * 86400
    return f"{expires}.{_signature(password, expires)}"


def token_valid(password: str, token: str | None) -> bool:
    expires_text, _, signature = (token or "").partition(".")
    if not (expires_text.isascii() and expires_text.isdigit() and signature.isascii()):
        return False
    expires = int(expires_text)
    return expires > time.time() and hmac.compare_digest(signature, _signature(password, expires))


class LoginThrottle:
    """Counts recent wrong passwords in this process."""

    def __init__(self) -> None:
        self._failures: deque[float] = deque()
        self._lock = threading.Lock()

    def blocked(self) -> bool:
        with self._lock:
            oldest = time.monotonic() - FAILURE_WINDOW_SECONDS
            while self._failures and self._failures[0] < oldest:
                self._failures.popleft()
            return len(self._failures) >= MAX_FAILURES

    def record_failure(self) -> None:
        with self._lock:
            self._failures.append(time.monotonic())
