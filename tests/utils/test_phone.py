from juniper.utils.phone import normalize_phone


def test_normalize_us_numbers():
    assert normalize_phone("(555) 123-4567") == "+15551234567"
    assert normalize_phone("+1 555 123 4567") == "+15551234567"
    assert normalize_phone("15551234567") == "+15551234567"
