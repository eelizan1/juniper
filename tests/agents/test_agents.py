"""The agent loop and router, driven by a scripted fake Claude client (no API calls)."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from juniper.agents import base
from juniper.config import get_secrets
from juniper.models import Conversation, Order
from juniper.models import database as db
from juniper.services import router

PHONE = "+15557770001"


def text(t):
    return SimpleNamespace(type="text", text=t)


def tool(tool_name, **inp):
    return SimpleNamespace(type="tool_use", id=f"tu_{tool_name}", name=tool_name, input=inp)


class FakeClient:
    """Replays scripted responses and records the tool results it was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.tool_results = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        last = kwargs["messages"][-1]
        if isinstance(last["content"], list):
            self.tool_results.extend(last["content"])
        content = self.script.pop(0)
        stop = "tool_use" if any(b.type == "tool_use" for b in content) else "end_turn"
        return SimpleNamespace(content=content, stop_reason=stop)


@pytest.fixture
def fresh_db(tmp_path):
    db.configure(f"sqlite:///{tmp_path / 'agents.db'}")


def use(monkeypatch, script):
    fake = FakeClient(script)
    monkeypatch.setattr(base, "client", lambda: fake)
    return fake


def test_order_needs_a_second_message_to_confirm(fresh_db, monkeypatch):
    fake = use(
        monkeypatch,
        [
            [tool("save_customer_details", name="Ana Lee", email="ana@example.com")],
            [tool("propose_order", items=[{"item_key": "white_sandwich", "quantity": 2}], pickup_date="2026-12-16")],
            # The model tries to skip the customer's yes: code must refuse.
            [tool("confirm_pending_action")],
            [text("That is 2 White Sandwich Loaves, $20.00, Wednesday 12 to 5 pm. Shall I place it?")],
            [tool("confirm_pending_action")],
            [text("Done, see you Wednesday!")],
        ],
    )
    reply = router.handle_inbound(PHONE, "Hi, Ana Lee, ana@example.com. 2 white loaves for Wednesday?")
    assert "Shall I place it" in reply
    refused = [r for r in fake.tool_results if r.get("is_error")]
    assert refused and "not replied" in refused[0]["content"]
    with db.session_scope() as s:
        assert s.scalars(select(Order)).all() == []

    with db.session_scope() as s:
        from juniper.models import Message

        last = s.scalars(select(Message).where(Message.author == "agent")).all()[-1]
        assert any(t.startswith("propose_order(") for t in last.tools_used)

    reply = router.handle_inbound(PHONE, "yes please")
    assert reply == "Done, see you Wednesday!"
    with db.session_scope() as s:
        orders = s.scalars(select(Order)).all()
        assert len(orders) == 1 and str(orders[0].total) == "20.00"


def test_agent_failure_hands_off_to_baker(fresh_db, monkeypatch):
    def boom():
        raise base.AgentUnavailable("no key")

    monkeypatch.setattr(base, "run_agent", lambda *a, **k: boom())
    monkeypatch.setattr("juniper.agents.customer.run_agent", lambda *a, **k: boom())
    reply = router.handle_inbound(PHONE, "hello?")
    assert reply == router.CUSTOMER_FALLBACK
    with db.session_scope() as s:
        conv = s.scalar(select(Conversation).where(Conversation.phone == PHONE))
        assert conv.handoff is True
        baker = s.scalar(select(Conversation).where(Conversation.phone == get_secrets().baker_phone))
        assert baker is not None and "Handoff" in baker.messages[-1].body

    # While handed off, texts go to the baker and Juniper stays quiet.
    assert router.handle_inbound(PHONE, "are you there") is None
