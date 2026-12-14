"""SMS and email transports, behind small interfaces.

Every message is recorded in the database by the conversation and notification code.
A transport only delivers it. The demo uses the simulator transport (the Streamlit chat
reads the messages table) and the outbox email sender (the Streamlit app shows the
email_outbox table). Swap in Twilio and a real email service by implementing these
interfaces and passing them to set_transports().
"""

from __future__ import annotations

import logging
from typing import Protocol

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


class TwilioSmsTransport:  # pragma: no cover - placeholder for production
    """Sketch of the production transport. Needs the twilio package and A2P 10DLC registration."""

    def __init__(self, account_sid: str, auth_token: str, from_number: str):
        self.account_sid = account_sid
        self.auth_token = auth_token
        self.from_number = from_number

    def deliver(self, to_phone: str, body: str) -> None:
        raise NotImplementedError("Twilio delivery is not wired up in the MVP.")


class ResendEmailTransport:  # pragma: no cover - placeholder for production
    def __init__(self, api_key: str, from_address: str):
        self.api_key = api_key
        self.from_address = from_address

    def deliver(self, to_address: str, subject: str, body: str) -> None:
        raise NotImplementedError("Email delivery is not wired up in the MVP.")


_sms: SmsTransport = SimulatorSmsTransport()
_email: EmailTransport = OutboxEmailTransport()


def set_transports(sms: SmsTransport | None = None, email: EmailTransport | None = None) -> None:
    global _sms, _email
    if sms is not None:
        _sms = sms
    if email is not None:
        _email = email


def sms() -> SmsTransport:
    return _sms


def email() -> EmailTransport:
    return _email
