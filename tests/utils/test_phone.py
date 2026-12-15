from juniper.utils.phone import normalize_phone


def test_normalize_us_numbers():
    assert normalize_phone("(555) 123-4567") == "+15551234567"
    assert normalize_phone("+1 555 123 4567") == "+15551234567"
    assert normalize_phone("15551234567") == "+15551234567"


def test_normalize_keeps_e164_country_codes():
    assert normalize_phone("+15551234567") == "+15551234567"
    assert normalize_phone("+44 20 7946 0958") == "+442079460958"
