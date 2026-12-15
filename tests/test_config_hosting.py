from dataclasses import replace

from juniper.config import get_secrets
from juniper.models.database import normalize_url


def secrets(**changes):
    return replace(get_secrets(), **changes)


def test_local_sqlite_allows_the_default_password():
    assert secrets(database_url="sqlite:///juniper.db", app_password="juniper").app_password_problem() is None


def test_hosted_refuses_the_default_password():
    s = secrets(database_url="postgresql://u:p@db.example.com/postgres", app_password="juniper")
    assert s.hosted
    assert "not set" in s.app_password_problem()


def test_hosted_refuses_a_short_password():
    s = secrets(database_url="postgresql://u:p@db.example.com/postgres", app_password="short")
    assert "at least" in s.app_password_problem()


def test_hosted_accepts_a_long_password():
    s = secrets(database_url="postgresql://u:p@db.example.com/postgres", app_password="rye-and-honey-42")
    assert s.app_password_problem() is None


def test_postgres_urls_use_psycopg3():
    assert normalize_url("postgres://u:p@h:5432/db") == "postgresql+psycopg://u:p@h:5432/db"
    assert (
        normalize_url("postgresql://u:p@h:6543/db?sslmode=require")
        == "postgresql+psycopg://u:p@h:6543/db?sslmode=require"
    )
    assert normalize_url("postgresql+psycopg://u@h/db") == "postgresql+psycopg://u@h/db"
    assert normalize_url("sqlite:///x.db") == "sqlite:///x.db"
