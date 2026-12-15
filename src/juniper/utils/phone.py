"""Phone number helpers."""

from __future__ import annotations


def normalize_phone(phone: str) -> str:
    """Reduce a phone number to E.164: digits with a leading plus.

    Numbers without a country code are taken as US numbers. A number that already starts with a
    plus (as Twilio sends them) keeps its country code.
    """
    phone = (phone or "").strip()
    digits = "".join(ch for ch in phone if ch.isdigit())
    if not phone.startswith("+") and len(digits) == 10:
        digits = "1" + digits
    return "+" + digits
