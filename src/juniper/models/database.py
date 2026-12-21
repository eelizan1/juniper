"""Engine and session setup."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from juniper.config import get_secrets
from juniper.models.orm import Base

_engine: Engine | None = None
_SessionLocal: sessionmaker | None = None


def normalize_url(url: str) -> str:
    """Point postgres:// and postgresql:// URLs (as Supabase and Render give them) at the psycopg 3 driver."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


def _engine_kwargs(url: str) -> dict:
    if url.startswith("sqlite"):
        return {"connect_args": {"check_same_thread": False}}
    if url.startswith("postgresql+psycopg"):
        # pool_pre_ping drops connections a pooler or an idle timeout closed. prepare_threshold=None turns
        # off server-side prepared statements, which a transaction pooler (Supabase port 6543) cannot keep.
        return {"pool_pre_ping": True, "connect_args": {"prepare_threshold": None}}
    return {"pool_pre_ping": True}


def configure(database_url: str | None = None) -> Engine:
    """Create the engine (once) and the tables if they do not exist yet."""
    global _engine, _SessionLocal
    url = normalize_url(database_url or get_secrets().database_url)
    _engine = create_engine(url, **_engine_kwargs(url))
    if url.startswith("sqlite"):

        @event.listens_for(_engine, "connect")
        def _fk_on(dbapi_conn, _):  # enforce foreign keys like Postgres does
            dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(_engine)
    _add_missing_columns(_engine)
    _lock_down_tables(_engine)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def _add_missing_columns(engine: Engine) -> None:
    """Demo-only upgrade for databases made by an older version. Use Alembic in production."""
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    added: set[str] = set()
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name not in existing and column.nullable:
                col_type = column.type.compile(dialect=engine.dialect)
                try:
                    with engine.begin() as conn:
                        conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {column.name} {col_type}"))
                except Exception:
                    # Another process or Streamlit session added it first (both saw it missing): fine.
                    if column.name not in {c["name"] for c in inspect(engine).get_columns(table.name)}:
                        raise
                    continue
                added.add(f"{table.name}.{column.name}")
    if "orders.location" in added:
        _fill_order_locations(engine)


def _fill_order_locations(engine: Engine) -> None:
    """Give orders made before the location column their pickup place: an approved request, else the usual one."""
    from sqlalchemy import text

    from juniper.config import get_settings

    usual = get_settings().pickup_location or None
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE orders SET location = CASE WHEN location_status = 'approved' AND location_request IS NOT NULL "
                "THEN location_request ELSE :usual END WHERE location IS NULL"
            ),
            {"usual": usual},
        )


def _lock_down_tables(engine: Engine) -> None:
    """Turn on row level security on Postgres, with no policies.

    Juniper connects as the tables' owner, which row level security does not restrict. Other roles get no
    rows, which keeps the tables closed to Supabase's public Data API (the anon and authenticated roles).
    """
    if engine.dialect.name != "postgresql":
        return
    from sqlalchemy import text

    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            conn.execute(text(f'ALTER TABLE "{table.name}" ENABLE ROW LEVEL SECURITY'))


def get_engine() -> Engine:
    if _engine is None:
        configure()
    return _engine


@contextmanager
def session_scope() -> Iterator[Session]:
    if _SessionLocal is None:
        configure()
    session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def reset_database() -> None:
    engine = get_engine()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    _lock_down_tables(engine)
