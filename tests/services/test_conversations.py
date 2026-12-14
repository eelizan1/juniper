"""Routing by phone number."""

from datetime import date

from juniper.config import get_secrets
from juniper.services import conversations

PHONE = "+15551234567"
WED = date(2026, 12, 16)
MON = date(2026, 12, 14)


def test_baker_number_routes_to_baker():
    from juniper.models import ConversationRole

    assert conversations.role_for_phone(get_secrets().baker_phone) == ConversationRole.baker
    assert conversations.role_for_phone("(555) 123-4567") == ConversationRole.customer
