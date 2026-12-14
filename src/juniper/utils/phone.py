"""Phone number helpers."""

from __future__ import annotations


def normalize_phone(phone: str) -> str:
    """Reduce a phone number to digits with a leading plus, assuming US numbers."""
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) == 10:
        digits = "1" + digits
    return "+" + digits
