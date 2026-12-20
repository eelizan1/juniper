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


class TwilioSmsTransport:
    """Sends texts through the Twilio REST API (needs the twilio extra and a registered number).

    Delivery failures are logged, never raised: the message is already recorded, and a failed
    send must not undo the agent's turn or crash the inbound handler.
    """

    def __init__(self, account_sid: str, auth_token: str, from_number: str, client: Any | None = None):
        if client is None:
            from twilio.rest import Client

            client = Client(account_sid, auth_token)
        self.client = client
        self.from_number = from_number

    def deliver(self, to_phone: str, body: str) -> None:
        from twilio.base.exceptions import TwilioRestException

        for part in split_body(body):
            try:
                message = self.client.messages.create(to=to_phone, from_=self.from_number, body=part)
            except TwilioRestException as exc:
                log.error("Twilio refused SMS to %s: status %s, code %s: %s", to_phone, exc.status, exc.code, exc.msg)
                return
            except Exception:
                log.exception("Could not send SMS to %s through Twilio", to_phone)
                return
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


def email() -> EmailTransport:
    global _email
    if _email is None:
        from juniper.config import get_secrets

        _email = build_email_transport(get_secrets())
    return _email
