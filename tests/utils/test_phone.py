from juniper.config import load_settings
from juniper.utils.phone import format_phone, normalize_phone


def test_normalize_us_numbers():
    assert normalize_phone("(555) 123-4567") == "+15551234567"
    assert normalize_phone("+1 555 123 4567") == "+15551234567"
    assert normalize_phone("15551234567") == "+15551234567"


def test_normalize_keeps_e164_country_codes():
    assert normalize_phone("+15551234567") == "+15551234567"
    assert normalize_phone("+44 20 7946 0958") == "+442079460958"


def test_format_us_numbers_for_display():
    assert format_phone("+16785174706") == "(678) 517-4706"
    assert format_phone("678 517 4706") == "(678) 517-4706"


def test_format_keeps_other_countries_in_e164():
    assert format_phone("+44 20 7946 0958") == "+442079460958"


def test_config_has_sidebar_numbers():
    settings = load_settings()
    assert settings.juniper_phone == "+18043153377"
    assert settings.baker_display_phone == "+16785174706"
