from juniper import main


def test_cli_commands_parse():
    parser = main.build_parser()
    assert parser.parse_args(["demo"]).port == 8501
    assert parser.parse_args(["chat", "+15551234567"]).phone == "+15551234567"
    assert parser.parse_args(["reset-db", "--yes"]).yes is True
    assert parser.parse_args(["serve"]).port == 8000


def test_init_and_seed(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'cli.db'}")
    from juniper.config import get_secrets
    from juniper.models import database

    get_secrets.cache_clear()
    database._engine = None
    database._SessionLocal = None
    try:
        assert main.main(["init-db"]) == 0
        assert main.main(["seed"]) == 0
    finally:
        get_secrets.cache_clear()
        database._engine = None
        database._SessionLocal = None
