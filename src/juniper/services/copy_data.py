"""Copy everything from one Juniper database to another, for moving to a new host (`juniper copy-data`).

The source is only read. The target's rows are replaced in one transaction, which is checked against the source
before it is saved, so a failed copy leaves the target as it was.
"""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import Connection, Engine, create_engine, delete, func, insert, inspect, select
from sqlalchemy.engine import make_url

from juniper.models import database
from juniper.models.orm import Base

TABLES = Base.metadata.sorted_tables


class CopyError(Exception):
    """The copy was not made. The message says why."""


def host(url: str) -> str:
    """Where a database is, without its password."""
    parsed = make_url(database.normalize_url(url))
    return parsed.host or parsed.database or "?"


def _connect(url: str) -> Engine:
    url = database.normalize_url(url)
    return create_engine(url, **database._engine_kwargs(url))


def _counts(conn: Connection) -> dict[str, int]:
    return {t.name: conn.scalar(select(func.count()).select_from(t)) or 0 for t in TABLES}


def _rows(conn: Connection, table) -> list[dict]:
    return [dict(row) for row in conn.execute(select(table)).mappings()]


def _by_key(table, rows: list[dict]) -> dict:
    return {tuple(row[c.name] for c in table.primary_key): row for row in rows}


def _check_source(engine: Engine) -> None:
    """The source is never changed, so it must already have every table and column this version uses."""
    inspector = inspect(engine)
    for table in TABLES:
        if not inspector.has_table(table.name):
            raise CopyError(f"The database to copy from has no {table.name} table. Is it the right one?")
        missing = {c.name for c in table.columns} - {c["name"] for c in inspector.get_columns(table.name)}
        if missing:
            raise CopyError(f"The database to copy from has an older {table.name} table, without {sorted(missing)}.")


def copy_data(
    source_url: str, target_url: str, confirm: Callable[[dict[str, int], dict[str, int]], bool]
) -> dict[str, int] | None:
    """Replace the target's data with the source's. Returns the rows copied, or None if confirm said no.

    confirm gets the row counts of the source and the target.
    """
    if "supabase" in host(target_url):
        raise CopyError("The database to copy to is on Supabase. The two addresses look swapped, so nothing was done.")
    source = _connect(source_url)
    try:
        if make_url(database.normalize_url(source_url)) == make_url(database.normalize_url(target_url)):
            raise CopyError("Both addresses are the same database.")
        _check_source(source)
        with source.connect() as conn:
            if source.dialect.name == "postgresql":
                # One consistent view of every table, on a connection that cannot write.
                conn = conn.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
            data = {t.name: _rows(conn, t) for t in TABLES}
        found = {name: len(rows) for name, rows in data.items()}

        target = database.configure(target_url)  # creates the tables if they are missing
        with target.connect() as conn:
            existing = _counts(conn)
        if not confirm(found, existing):
            return None
        with target.begin() as conn:
            for table in reversed(TABLES):
                conn.execute(delete(table))
            for table in TABLES:
                if data[table.name]:
                    conn.execute(insert(table), data[table.name])
            for table in TABLES:
                if _by_key(table, _rows(conn, table)) != _by_key(table, data[table.name]):
                    raise CopyError(f"The {table.name} rows did not match after copying, so nothing was saved.")
        return found
    finally:
        source.dispose()
