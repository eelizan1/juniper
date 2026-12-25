"""Moving to a new database: everything arrives, the source is untouched, and mistakes change nothing."""

import os

import pytest
from sqlalchemy import func, select

from juniper import main
from juniper.models import Conversation, Customer, InboundSms, Message, Order
from juniper.models import database as db
from juniper.services import availability, copy_data, orders, seed
from juniper.services.copy_data import TABLES, CopyError


def _all(engine):
    with engine.connect() as conn:
        return {t.name: copy_data._by_key(t, copy_data._rows(conn, t)) for t in TABLES}


@pytest.fixture
def urls(tmp_path):
    """A source with real-looking data and a target with test data. Set TEST_COPY_TO_URL too to use Postgres."""
    base = os.environ.get("TEST_DATABASE_URL", "").strip()
    target = os.environ.get("TEST_COPY_TO_URL", "").strip() or f"sqlite:///{tmp_path / 'to.db'}"
    source = base or f"sqlite:///{tmp_path / 'from.db'}"
    db.configure(target)
    db.reset_database()
    with db.session_scope() as s:
        orders.get_or_create_customer(s, "+15550001111")
    db.configure(source)
    db.reset_database()
    seed.seed()
    with db.session_scope() as s:
        conv = Conversation(phone="+15552010009", role="customer", pending_action={"kind": "order", "n": [1, 2]})
        s.add(conv)
        s.flush()
        s.add(Message(conversation_id=conv.id, direction="inbound", body="hi", tools_used=["menu"]))
        s.add(InboundSms(message_sid="SM1", from_phone="+15552010009"))
        availability.load(s)
    return source, target


def test_everything_is_copied_and_the_source_is_unchanged(urls):
    before = _all(db.get_engine())
    assert all(before[name] for name in ("customers", "orders", "order_items", "messages", "audit_log"))
    seen = {}

    def confirm(found, existing):
        seen.update(found=found, existing=existing)
        return True

    copied = copy_data.copy_data(*urls, confirm)
    assert copied == seen["found"] == {name: len(rows) for name, rows in before.items()}
    assert seen["existing"]["customers"] == 1  # the target's own test customer, which is gone below
    assert _all(db.get_engine()) == before
    assert _all(db.configure(urls[0])) == before


def test_saying_no_changes_nothing(urls):
    assert copy_data.copy_data(*urls, lambda *_: False) is None
    with db.session_scope() as s:
        assert s.scalars(select(Customer.phone)).all() == ["+15550001111"]


def test_a_failed_copy_leaves_the_target_as_it_was(urls, monkeypatch):
    real = copy_data._rows
    calls = []

    def lossy(conn, table):
        calls.append(table.name)
        rows = real(conn, table)
        return rows[1:] if table.name == "orders" and calls.count("orders") == 2 else rows

    monkeypatch.setattr(copy_data, "_rows", lossy)
    with pytest.raises(CopyError, match="did not match"):
        copy_data.copy_data(*urls, lambda *_: True)
    with db.session_scope() as s:
        assert s.scalars(select(Customer.phone)).all() == ["+15550001111"]
        assert s.scalar(select(func.count()).select_from(Order)) == 0


def test_wrong_addresses_are_refused(urls, tmp_path):
    def never(*_):
        raise AssertionError("should not get as far as asking")

    source, target = urls
    with pytest.raises(CopyError, match="same database"):
        copy_data.copy_data(source, source, never)
    with pytest.raises(CopyError, match="swapped"):
        copy_data.copy_data(source, "postgresql://u:p@aws-0-us-west-2.pooler.supabase.com:5432/postgres", never)
    with pytest.raises(CopyError, match="Is it the right one"):
        copy_data.copy_data(f"sqlite:///{tmp_path / 'empty.db'}", target, never)


def test_the_command_hides_passwords_and_needs_the_word_copy(urls, monkeypatch, capsys):
    answers = iter(urls)
    monkeypatch.setattr("getpass.getpass", lambda prompt: next(answers))
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    assert main.main(["copy-data"]) == 1
    assert "Nothing was changed" in capsys.readouterr().out
    answers = iter(urls)
    monkeypatch.setattr("builtins.input", lambda prompt: "copy")
    assert main.main(["copy-data"]) == 0
    assert "Copied and checked 4 customers" in capsys.readouterr().out
    assert copy_data.host("postgresql://postgres:secret@db.example.com:5432/railway") == "db.example.com"
