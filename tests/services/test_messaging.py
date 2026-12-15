"""SMS transport selection and the Twilio transport, with a mocked Twilio client."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from twilio.base.exceptions import TwilioRestException

from juniper.config import get_secrets, load_secrets
from juniper.services import messaging
from juniper.services.messaging import SimulatorSmsTransport, TwilioSmsTransport, build_sms_transport, split_body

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
    TwilioSmsTransport("ACtest", "token", FROM, client=client).deliver("+15551234567", body)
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


def test_split_body():
    assert split_body("short") == ["short"]
    assert split_body("aaaa bbbb", limit=5) == ["aaaa", "bbbb"]
    assert split_body("abcdefghij", limit=4) == ["abcd", "efgh", "ij"]
