"""SMS and email transports, behind small interfaces.

Every message is recorded in the database by the conversation and notification code.
A transport only delivers it. By default the SMS transport is the simulator (the Streamlit
chat reads the messages table) and email goes to the outbox table (the Streamlit app shows
it). Set ENABLE_SMS_TWILIO=true to send real texts through Twilio (docs/twilio.md), and
ENABLE_EMAIL_RESEND=true to send real email through Resend (docs/resend.md).
Tests and other callers can swap transports with set_transports().
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from juniper.config import Secrets

log = logging.getLogger("juniper.messaging")


class SmsTransport(Protocol):
    def deliver(self, to_phone: str, body: str) -> None: ...


class EmailTransport(Protocol):
    def deliver(self, to_address: str, subject: str, body: str) -> None: ...


class SimulatorSmsTransport:
    """Nothing to deliver: the chat simulator shows the recorded messages."""

    def deliver(self, to_phone: str, body: str) -> None:
        log.info("SMS to %s: %s", to_phone, body)


class OutboxEmailTransport:
    """Nothing to deliver: the email_outbox table is the demo inbox."""

    def deliver(self, to_address: str, subject: str, body: str) -> None:
        log.info("Email to %s: %s", to_address, subject)


# Twilio accepts bodies up to 1600 characters and splits them into segments itself.
TWILIO_MAX_BODY = 1600


def split_body(body: str, limit: int = TWILIO_MAX_BODY) -> list[str]:
    """Split a long text into parts of at most limit characters, breaking at whitespace when possible."""
    body = body.strip()
    parts: list[str] = []
    while len(body) > limit:
        cut = body.rfind(" ", 0, limit + 1)
        if cut <= 0:
            cut = limit
        parts.append(body[:cut].rstrip())
        body = body[cut:].lstrip()
    if body:
        parts.append(body)
    return parts


@dataclass(frozen=True)
class SendOutcome:
    """What happened when a text was handed to Twilio. juniper.services.monitor stores these."""

    phone: str
    message_id: str | None
    sid: str | None = None  # None: Twilio did not take it, and error says why
    error: str | None = None


# Kept in memory first, because texts are sent while the caller's database transaction is still open.
outcomes: deque[SendOutcome] = deque(maxlen=1000)

# What the common Twilio errors mean. https://www.twilio.com/docs/api/errors
ERROR_MEANINGS = {
    21610: "this phone opted out by texting STOP",
    30003: "the phone is off or out of reach",
    30004: "the phone or its carrier blocks these texts",
    30005: "the number is not in use",
    30006: "the number is a landline or cannot get texts",
    30007: "the carrier filtered it as spam",
    30034: "the sending number is not registered with the carriers",
}


def describe_error(code: int | None, message: str | None = None) -> str:
    meaning = ERROR_MEANINGS.get(code) or message or "no reason given"
    return f"{meaning} (Twilio error {code})" if code else meaning


# A text goes to a phone only once the one before it has arrived, because carriers can deliver texts sent close
# together in the wrong order. Not every carrier reports arrival, so the wait has a limit.
MAX_ORDER_WAIT_SECONDS = 60
STATUS_CHECK_SECONDS = 1
FINISHED_STATUSES = {"delivered", "read", "undelivered", "failed", "canceled"}
FAILED_STATUSES = {"undelivered", "failed", "canceled"}


@dataclass
class _Line:
    """The texts to one phone: those waiting to go, and the last one sent."""

    waiting: deque[tuple[str, str | None]] = field(default_factory=deque)
    busy: bool = False  # a thread is sending, and will also send whatever is added to waiting
    last_sid: str | None = None
    last_sent: float = 0.0
    sender: threading.Thread | None = None


class TwilioSmsTransport:
    """Sends texts through the Twilio REST API (needs the twilio extra and a registered number).

    Delivery failures are logged, never raised: the message is already recorded, and a failed
    send must not undo the agent's turn or crash the inbound handler.

    A text goes out right away, unless one was sent to the same phone in the last minute. Then it is
    sent from a background thread, once Twilio reports that the earlier one arrived.
    """

    def __init__(self, account_sid: str, auth_token: str, from_number: str, client: Any | None = None):
        if client is None:
            from twilio.rest import Client

            client = Client(account_sid, auth_token)
        self.client = client
        self.from_number = from_number
        self._lines: dict[str, _Line] = {}
        self._lock = threading.Lock()
        self._closing = threading.Event()

    def deliver(self, to_phone: str, body: str, message_id: str | None = None) -> None:
        with self._lock:
            line = self._lines.setdefault(to_phone, _Line())
            line.waiting.extend((part, message_id) for part in split_body(body))
            if line.busy or not line.waiting:
                return
            line.busy = True
            first = None if self._in_flight(line) else line.waiting.popleft()
        if first is not None:
            self._send(line, to_phone, *first)
            with self._lock:
                if not line.waiting:
                    line.busy = False
                    return
        line.sender = threading.Thread(target=self._send_waiting, args=(line, to_phone), name="sms")
        line.sender.start()

    def close(self) -> None:
        """The server is stopping: send what is waiting now instead of holding it for its turn."""
        self._closing.set()
        for line in list(self._lines.values()):
            if line.sender is not None:
                line.sender.join(timeout=5)

    def _in_flight(self, line: _Line) -> bool:
        return line.last_sid is not None and time.monotonic() - line.last_sent < MAX_ORDER_WAIT_SECONDS

    def _send_waiting(self, line: _Line, to_phone: str) -> None:
        while True:
            with self._lock:
                if not line.waiting:
                    line.busy = False
                    return
                part = line.waiting.popleft()
            self._wait_for_last(line, to_phone)
            self._send(line, to_phone, *part)

    def _wait_for_last(self, line: _Line, to_phone: str) -> None:
        """Return once the last text to this phone arrived or failed, or has had long enough."""
        while self._in_flight(line) and not self._closing.is_set():
            try:
                if self.client.messages(line.last_sid).fetch().status in FINISHED_STATUSES:
                    return
            except Exception as exc:
                log.warning("Could not check SMS %s: %s", line.last_sid, exc)
            self._closing.wait(STATUS_CHECK_SECONDS)
        if line.last_sid and not self._closing.is_set():
            log.warning("SMS %s to %s not reported delivered in time, sending the next one", line.last_sid, to_phone)

    def status(self, sid: str) -> tuple[str, str | None]:
        """Twilio's current status of a text, and what went wrong if it did not arrive."""
        message = self.client.messages(sid).fetch()
        failed = message.status in FAILED_STATUSES
        return message.status, describe_error(message.error_code, message.error_message) if failed else None

    def _send(self, line: _Line, to_phone: str, part: str, message_id: str | None) -> None:
        from twilio.base.exceptions import TwilioRestException

        line.last_sid = None  # a text that fails to send holds nothing up
        try:
            message = self.client.messages.create(to=to_phone, from_=self.from_number, body=part)
        except TwilioRestException as exc:
            log.error("Twilio refused SMS to %s: status %s, code %s: %s", to_phone, exc.status, exc.code, exc.msg)
            outcomes.append(SendOutcome(to_phone, message_id, error=describe_error(exc.code, exc.msg)))
            return
        except Exception as exc:
            log.exception("Could not send SMS to %s through Twilio", to_phone)
            outcomes.append(SendOutcome(to_phone, message_id, error=f"Twilio could not be reached: {exc}"))
            return
        line.last_sid, line.last_sent = message.sid, time.monotonic()
        outcomes.append(SendOutcome(to_phone, message_id, sid=message.sid))
        log.info("SMS to %s sent through Twilio, sid %s", to_phone, message.sid)


RESEND_API_URL = "https://api.resend.com/emails"


class ResendEmailTransport:
    """Sends plain-text email through the Resend API.

    Unlike texts, a failed email is raised: send_email marks the outbox row failed and records it
    in the audit log, and the order is kept either way.
    """

    def __init__(self, api_key: str, from_address: str, client: Any | None = None):
        if client is None:
            import httpx

            client = httpx.Client(timeout=10.0)
        self.client = client
        self.api_key = api_key
        self.from_address = from_address

    def deliver(self, to_address: str, subject: str, body: str) -> None:
        response = self.client.post(
            RESEND_API_URL,
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={"from": self.from_address, "to": [to_address], "subject": subject, "text": body},
        )
        if response.status_code >= 400:
            log.error("Resend refused email to %s: status %s: %s", to_address, response.status_code, response.text)
            raise RuntimeError(f"Resend refused the email (status {response.status_code}): {response.text[:300]}")
        log.info("Email to %s sent through Resend, id %s", to_address, response.json().get("id"))


def build_email_transport(secrets: Secrets) -> EmailTransport:
    """The Resend transport when ENABLE_EMAIL_RESEND is true, otherwise the outbox only."""
    if not secrets.resend_email_enabled:
        return OutboxEmailTransport()
    if not secrets.resend_api_key:
        raise ValueError("ENABLE_EMAIL_RESEND=true needs the RESEND_API_KEY environment variable")
    return ResendEmailTransport(secrets.resend_api_key, secrets.email_from)


def build_sms_transport(secrets: Secrets) -> SmsTransport:
    """The Twilio transport when ENABLE_SMS_TWILIO is true, otherwise the simulator."""
    if not secrets.twilio_sms_enabled:
        return SimulatorSmsTransport()
    missing = [
        name
        for name, value in (
            ("TWILIO_ACCOUNT_SID", secrets.twilio_account_sid),
            ("TWILIO_AUTH_TOKEN", secrets.twilio_auth_token),
            ("TWILIO_PHONE_NUMBER", secrets.twilio_phone_number),
        )
        if not value
    ]
    if missing:
        raise ValueError(f"ENABLE_SMS_TWILIO=true needs these environment variables: {', '.join(missing)}")
    return TwilioSmsTransport(secrets.twilio_account_sid, secrets.twilio_auth_token, secrets.twilio_phone_number)


_sms: SmsTransport | None = None  # built from the environment on first use
_email: EmailTransport | None = None  # built from the environment on first use


def set_transports(sms: SmsTransport | None = None, email: EmailTransport | None = None) -> None:
    global _sms, _email
    if sms is not None:
        _sms = sms
    if email is not None:
        _email = email


def sms() -> SmsTransport:
    global _sms
    if _sms is None:
        from juniper.config import get_secrets

        _sms = build_sms_transport(get_secrets())
    return _sms


def deliver_text(to_phone: str, body: str, message_id: str) -> None:
    """Send a recorded text. With Twilio, its delivery is followed under this messages row."""
    transport = sms()
    if isinstance(transport, TwilioSmsTransport):
        transport.deliver(to_phone, body, message_id)
    else:
        transport.deliver(to_phone, body)


def close() -> None:
    """Call when the process is stopping, so no text is left waiting for its turn."""
    if isinstance(_sms, TwilioSmsTransport):
        _sms.close()


def email() -> EmailTransport:
    global _email
    if _email is None:
        from juniper.config import get_secrets

        _email = build_email_transport(get_secrets())
    return _email
