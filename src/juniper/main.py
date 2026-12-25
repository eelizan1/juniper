"""Command-line entry point.

juniper demo       Start the Streamlit demo UI
juniper init-db    Create the database tables
juniper seed       Load sample customers and orders
juniper reset-db   Delete all data and recreate the tables
juniper reset-availability  Replace the baker's pickup hour changes with config.yaml's values
juniper copy-data  Replace one database's data with another's, to move hosts (asks for both addresses)
juniper chat PHONE Text Juniper from the terminal as PHONE (the baker's number or a customer's)
juniper serve      Start the web server: the Twilio SMS webhook and the dashboard API
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path


def _demo(args: argparse.Namespace) -> int:
    from streamlit.web import cli as streamlit_cli

    app = Path(__file__).resolve().parent / "ui" / "streamlit_app.py"
    sys.argv = ["streamlit", "run", str(app), "--server.port", str(args.port)]
    return streamlit_cli.main()


def _init_db(_: argparse.Namespace) -> int:
    from juniper.models.database import configure

    configure()
    print("Database ready.")
    return 0


def _seed(_: argparse.Namespace) -> int:
    from juniper.services.seed import seed

    seed()
    print("Sample data loaded.")
    return 0


def _reset_db(args: argparse.Namespace) -> int:
    from juniper.models.database import reset_database

    if not args.yes:
        answer = input("This deletes every customer, order and message. Type 'yes' to continue: ")
        if answer.strip().lower() != "yes":
            print("Cancelled.")
            return 1
    reset_database()
    print("Database reset.")
    return 0


def _reset_availability(args: argparse.Namespace) -> int:
    from juniper.models.database import session_scope
    from juniper.services import availability

    if not args.yes:
        answer = input("This replaces the pickup hours, closed dates and order notice with config.yaml's. Type 'yes': ")
        if answer.strip().lower() != "yes":
            print("Cancelled.")
            return 1
    with session_scope() as session:
        av = availability.reset_to_config(session, "command line")
        print("\n".join(availability.week_lines(av)))
    print("Pickup availability reset to config.yaml.")
    return 0


def _copy_data(_: argparse.Namespace) -> int:
    from getpass import getpass

    from sqlalchemy.exc import SQLAlchemyError

    from juniper.services.copy_data import CopyError, copy_data, host

    # Typed in, not arguments, so the passwords stay off the screen and out of the shell history.
    source = getpass("Database address to copy FROM (hidden): ").strip()
    target = getpass("Database address to copy TO (hidden): ").strip()
    if not source or not target:
        print("Both addresses are needed. Nothing was copied.")
        return 1

    def confirm(found: dict[str, int], existing: dict[str, int]) -> bool:
        print(f"\nFrom: {host(source)}\nTo:   {host(target)}\n")
        print(f"{'':16}{'copying':>10}{'deleting':>10}")
        for name, count in found.items():
            print(f"{name:16}{count:>10}{existing[name]:>10}")
        return input(f"\nThis deletes everything on {host(target)} first. Type 'copy' to go on: ").strip() == "copy"

    try:
        copied = copy_data(source, target, confirm)
    except CopyError as exc:
        print(exc)
        return 1
    except (SQLAlchemyError, ValueError) as exc:
        # The first line only: the rest can hold customers' rows.
        print(f"Database error, nothing was copied: {str(exc).splitlines()[0]}")
        return 1
    if copied is None:
        print("Cancelled. Nothing was changed.")
        return 1
    print(f"Copied and checked {copied['customers']} customers, {copied['orders']} orders, {copied['messages']} texts.")
    return 0


def _chat(args: argparse.Namespace) -> int:
    from juniper.services.router import handle_inbound

    print(f"Texting Juniper as {args.phone}. Press Ctrl+D to quit.")
    while True:
        try:
            text = input("> ")
        except EOFError:
            print()
            return 0
        reply = handle_inbound(args.phone, text)
        if reply:
            print(f"Juniper: {reply}")


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from juniper.config import get_secrets
    from juniper.models.database import configure
    from juniper.services import messaging
    from juniper.web.app import WEBHOOK_PATH, create_app

    secrets = get_secrets()
    configure()
    messaging.sms()  # fail now, not on the first text, if the Twilio settings are incomplete
    messaging.email()  # and the same for the Resend settings
    sms_mode = "Twilio" if secrets.twilio_sms_enabled else "simulator (ENABLE_SMS_TWILIO is off)"
    email_mode = "Resend" if secrets.resend_email_enabled else "outbox only (ENABLE_EMAIL_RESEND is off)"
    print(f"SMS: {sms_mode}. Email: {email_mode}. Webhook: POST {secrets.public_base_url or ''}{WEBHOOK_PATH}")
    if secrets.dashboard_enabled:
        tools = "on" if secrets.test_tools_allowed else "off"
        print(f"Dashboard API: on. Test tools: {tools}. {secrets.app_password_problem() or ''}".rstrip())
    uvicorn.run(create_app(secrets), host=args.host, port=args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="juniper", description="Juniper sourdough ordering assistant")
    parser.add_argument("-v", "--verbose", action="store_true", help="Log tool calls and messages")
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="Start the Streamlit demo UI")
    demo.add_argument("--port", type=int, default=8501)
    demo.set_defaults(func=_demo)

    sub.add_parser("init-db", help="Create the database tables").set_defaults(func=_init_db)
    sub.add_parser("seed", help="Load sample customers and orders").set_defaults(func=_seed)

    reset = sub.add_parser("reset-db", help="Delete all data and recreate the tables")
    reset.add_argument("--yes", action="store_true", help="Skip the confirmation prompt")
    reset.set_defaults(func=_reset_db)

    reset_av = sub.add_parser(
        "reset-availability", help="Replace the baker's pickup hour changes with config.yaml's values"
    )
    reset_av.add_argument("--yes", action="store_true", help="Skip the confirmation prompt")
    reset_av.set_defaults(func=_reset_availability)

    sub.add_parser("copy-data", help="Replace one database's data with another's (asks for both)").set_defaults(
        func=_copy_data
    )

    chat = sub.add_parser("chat", help="Text Juniper from the terminal")
    chat.add_argument("phone", help="Sender phone number")
    chat.set_defaults(func=_chat)

    serve = sub.add_parser("serve", help="Start the web server: the Twilio SMS webhook and the dashboard API")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8000)
    serve.set_defaults(func=_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
