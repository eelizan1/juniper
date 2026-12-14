from sqlalchemy import create_engine, inspect, text

from juniper.models import database


def test_tables_created(tmp_path):
    engine = database.configure(f"sqlite:///{tmp_path / 'schema.db'}")
    tables = set(inspect(engine).get_table_names())
    assert {"customers", "orders", "order_items", "conversations", "messages", "audit_log", "email_outbox"} <= tables


def test_old_database_gets_new_columns(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    old = create_engine(url)
    with old.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE messages (id CHAR(32) PRIMARY KEY, conversation_id CHAR(32), "
                "direction VARCHAR(20), body TEXT, author VARCHAR(20), sent_at DATETIME)"
            )
        )
    old.dispose()
    engine = database.configure(url)
    columns = {c["name"] for c in inspect(engine).get_columns("messages")}
    assert "tools_used" in columns
