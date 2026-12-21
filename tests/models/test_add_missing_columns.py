"""The demo's column upgrade survives two processes adding the same column at once."""

import sqlalchemy

from juniper.models import database as db


def test_a_column_another_process_added_first_is_not_an_error(tmp_path, monkeypatch):
    engine = db.configure(f"sqlite:///{tmp_path / 'race.db'}")
    real_inspect = sqlalchemy.inspect
    calls = {"n": 0}

    class Stale:
        """The first look misses handoff_requested_at, as if checked just before the other process added it."""

        def __init__(self, inner):
            self.inner = inner

        def has_table(self, name):
            return self.inner.has_table(name)

        def get_columns(self, name):
            cols = self.inner.get_columns(name)
            if name == "conversations" and calls["n"] == 0:
                calls["n"] += 1
                return [c for c in cols if c["name"] != "handoff_requested_at"]
            return cols

    monkeypatch.setattr(sqlalchemy, "inspect", lambda e: Stale(real_inspect(e)))
    db._add_missing_columns(engine)  # must not raise "duplicate column name"
    assert calls["n"] == 1
