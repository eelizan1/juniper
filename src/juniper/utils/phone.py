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


def format_phone(phone: str) -> str:
    """Write a phone number for people to read: (678) 517-4706 for US numbers, E.164 otherwise."""
    e164 = normalize_phone(phone)
    digits = e164[1:]
    if len(digits) == 11 and digits.startswith("1"):
        return f"({digits[1:4]}) {digits[4:7]}-{digits[7:]}"
    return e164
