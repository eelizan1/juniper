"""SMS transport selection and the Twilio transport, with a mocked Twilio client."""

import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from twilio.base.exceptions import TwilioRestException

from juniper.config import get_secrets, load_secrets
from juniper.services import messaging
from juniper.services.messaging import SimulatorSmsTransport, TwilioSmsTransport, build_sms_transport, split_body
from juniper.web.app import create_app

FROM = "+15550009999"


def twilio_secrets(**changes):
    base = replace(
        get_secrets(),
        twilio_sms_enabled=True,
        twilio_account_sid="ACtest",
        twilio_auth_token="test-token",
        twilio_phone_number=FROM,
    )
    return replace(base, **changes)


def test_simulator_is_the_default(monkeypatch):
    monkeypatch.delenv("ENABLE_SMS_TWILIO", raising=False)
    secrets = load_secrets()
    assert secrets.twilio_sms_enabled is False
    assert isinstance(build_sms_transport(secrets), SimulatorSmsTransport)


def test_flag_off_with_blank_twilio_settings_uses_simulator(monkeypatch):
    for name in (
        "ENABLE_SMS_TWILIO",
        "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN",
        "TWILIO_PHONE_NUMBER",
        "PUBLIC_BASE_URL",
    ):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("ENABLE_SMS_TWILIO", "false")
    secrets = load_secrets()
    assert secrets.twilio_sms_enabled is False
    assert secrets.twilio_phone_number == ""
    assert isinstance(build_sms_transport(secrets), SimulatorSmsTransport)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("", False),
        ("false", False),
        ("0", False),
        ("No", False),
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
    ],
)
def test_enable_flag_values(monkeypatch, value, expected):
    monkeypatch.setenv("ENABLE_SMS_TWILIO", value)
    assert load_secrets().twilio_sms_enabled is expected


def test_invalid_flag_is_refused(monkeypatch):
    monkeypatch.setenv("ENABLE_SMS_TWILIO", "maybe")
    with pytest.raises(ValueError, match="ENABLE_SMS_TWILIO must be true or false"):
        load_secrets()


def test_twilio_env_is_read_and_normalized(monkeypatch):
    monkeypatch.setenv("ENABLE_SMS_TWILIO", "true")
    monkeypatch.setenv("TWILIO_PHONE_NUMBER", "(555) 000-9999")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.ngrok.app/")
    secrets = load_secrets()
    assert secrets.twilio_sms_enabled is True
    assert secrets.twilio_phone_number == FROM
    assert secrets.public_base_url == "https://example.ngrok.app"


def test_twilio_provider_needs_credentials():
    with pytest.raises(ValueError, match="TWILIO_AUTH_TOKEN"):
        build_sms_transport(twilio_secrets(twilio_auth_token=""))


def test_twilio_provider_builds_twilio_transport():
    transport = build_sms_transport(twilio_secrets())
    assert isinstance(transport, TwilioSmsTransport)
    assert transport.from_number == FROM


def test_sms_builds_transport_lazily(monkeypatch):
    monkeypatch.setattr(messaging, "_sms", None)
    monkeypatch.setattr(messaging, "build_sms_transport", lambda secrets: "built")
    assert messaging.sms() == "built"


def test_twilio_sends_through_rest_api():
    client = MagicMock()
    client.messages.create.return_value = SimpleNamespace(sid="SM123")
    TwilioSmsTransport("ACtest", "token", FROM, client=client).deliver("+15551234567", "Your bread is ready")
    client.messages.create.assert_called_once_with(to="+15551234567", from_=FROM, body="Your bread is ready")


def test_twilio_splits_long_messages():
    client = MagicMock()
    client.messages.create.return_value = SimpleNamespace(sid="SM123")
    body = " ".join(["sourdough"] * 400)  # about 4000 characters
    client.messages.return_value.fetch.return_value = SimpleNamespace(status="delivered")
    transport = TwilioSmsTransport("ACtest", "token", FROM, client=client)
    transport.deliver("+15551234567", body)
    finish(transport)
    sent = [c.kwargs["body"] for c in client.messages.create.call_args_list]
    assert len(sent) == 3
    assert all(len(part) <= messaging.TWILIO_MAX_BODY for part in sent)
    assert " ".join(sent) == body


def test_twilio_errors_are_logged_not_raised(caplog):
    client = MagicMock()
    client.messages.create.side_effect = TwilioRestException(400, "https://api.twilio.com", "Opted out", code=21610)
    TwilioSmsTransport("ACtest", "token", FROM, client=client).deliver("+15551234567", "hello")
    assert "21610" in caplog.text


def test_twilio_network_errors_are_logged_not_raised(caplog):
    client = MagicMock()
    client.messages.create.side_effect = ConnectionError("down")
    TwilioSmsTransport("ACtest", "token", FROM, client=client).deliver("+15551234567", "hello")
    assert "Could not send SMS" in caplog.text


class SlowCarrier:
    """A Twilio client whose texts are only delivered when the test says so."""

    def __init__(self):
        self.sent = []
        self.statuses = {}
        self.checked = threading.Event()  # set each time Juniper asks about a text
        self.messages = self

    def create(self, to, from_, body):
        self.sent.append((to, body))
        sid = f"SM{len(self.sent)}"
        self.statuses[sid] = "sent"
        return SimpleNamespace(sid=sid)

    def __call__(self, sid):
        def fetch():
            self.checked.set()
            return SimpleNamespace(status=self.statuses[sid])

        return SimpleNamespace(fetch=fetch)


@pytest.fixture
def carrier(monkeypatch):
    monkeypatch.setattr(messaging, "STATUS_CHECK_SECONDS", 0.01)
    return SlowCarrier()


def finish(transport, phone="+15551234567"):
    transport._lines[phone].sender.join(timeout=5)
    assert not transport._lines[phone].sender.is_alive()


@pytest.mark.parametrize("outcome", ["delivered", "undelivered"])
def test_a_text_waits_for_the_one_before_it(carrier, outcome):
    transport = TwilioSmsTransport("ACtest", "token", FROM, client=carrier)
    transport.deliver("+15551234567", "we got your order")
    transport.deliver("+15551234567", "order confirmed")
    transport.deliver("+15550000001", "another phone does not wait")
    assert carrier.checked.wait(5)
    assert [body for _, body in carrier.sent] == ["we got your order", "another phone does not wait"]
    carrier.statuses["SM1"] = outcome
    finish(transport)
    assert carrier.sent[2:] == [("+15551234567", "order confirmed")]


def test_several_waiting_texts_go_in_order(carrier):
    transport = TwilioSmsTransport("ACtest", "token", FROM, client=carrier)
    for body in ("one", "two", "three"):
        transport.deliver("+15551234567", body)
    carrier.statuses["SM1"] = "delivered"
    while len(carrier.sent) < 2:
        time.sleep(0.01)
    carrier.statuses["SM2"] = "delivered"
    finish(transport)
    assert [body for _, body in carrier.sent] == ["one", "two", "three"]


def test_a_text_never_reported_delivered_does_not_block_the_next(carrier, monkeypatch, caplog):
    monkeypatch.setattr(messaging, "MAX_ORDER_WAIT_SECONDS", 0.2)
    transport = TwilioSmsTransport("ACtest", "token", FROM, client=carrier)
    transport.deliver("+15551234567", "one")
    transport.deliver("+15551234567", "two")
    finish(transport)
    assert len(carrier.sent) == 2
    assert "not reported delivered in time" in caplog.text


def test_waiting_texts_are_sent_when_the_server_stops(carrier, monkeypatch):
    transport = TwilioSmsTransport("ACtest", "token", FROM, client=carrier)
    monkeypatch.setattr(messaging, "_sms", transport)
    with TestClient(create_app(twilio_secrets())):
        transport.deliver("+15551234567", "one")
        transport.deliver("+15551234567", "two")
        assert len(carrier.sent) == 1
    assert [body for _, body in carrier.sent] == ["one", "two"]


def test_split_body():
    assert split_body("short") == ["short"]
    assert split_body("aaaa bbbb", limit=5) == ["aaaa", "bbbb"]
    assert split_body("abcdefghij", limit=4) == ["abcd", "efgh", "ij"]


# ---------------------------------------------------------------- email


class FakeResponse:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


def test_email_outbox_is_the_default(monkeypatch):
    monkeypatch.delenv("ENABLE_EMAIL_RESEND", raising=False)
    secrets = load_secrets()
    assert secrets.resend_email_enabled is False
    assert isinstance(messaging.build_email_transport(secrets), messaging.OutboxEmailTransport)


def test_resend_env_is_read(monkeypatch):
    monkeypatch.setenv("ENABLE_EMAIL_RESEND", "true")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("EMAIL_FROM", "")
    secrets = load_secrets()
    assert secrets.resend_email_enabled is True
    assert secrets.resend_api_key == "re_test"
    assert secrets.email_from == "Juniper Sourdough <onboarding@resend.dev>"


def test_resend_flag_without_key_is_refused():
    secrets = replace(get_secrets(), resend_email_enabled=True, resend_api_key="")
    with pytest.raises(ValueError, match="RESEND_API_KEY"):
        messaging.build_email_transport(secrets)


def test_resend_flag_builds_resend_transport():
    secrets = replace(get_secrets(), resend_email_enabled=True, resend_api_key="re_test", email_from="J <a@b.com>")
    transport = messaging.build_email_transport(secrets)
    assert isinstance(transport, messaging.ResendEmailTransport)
    assert transport.from_address == "J <a@b.com>"


def test_resend_transport_posts_plain_text_email():
    client = MagicMock()
    client.post.return_value = FakeResponse(200, {"id": "email_123"})
    messaging.ResendEmailTransport("re_test", "J <a@b.com>", client=client).deliver("baker@example.com", "Hi", "Body")
    client.post.assert_called_once_with(
        messaging.RESEND_API_URL,
        headers={"Authorization": "Bearer re_test"},
        json={"from": "J <a@b.com>", "to": ["baker@example.com"], "subject": "Hi", "text": "Body"},
    )


def test_resend_refusal_is_raised():
    client = MagicMock()
    client.post.return_value = FakeResponse(
        403, text='{"message":"You can only send testing emails to your own email"}'
    )
    transport = messaging.ResendEmailTransport("re_test", "J <a@b.com>", client=client)
    with pytest.raises(RuntimeError, match="status 403"):
        transport.deliver("someone@example.com", "Hi", "Body")
