# Development

## Setup

```bash
scripts/dev_setup.sh
source .venv/bin/activate
```

Or by hand: create a virtual environment, run `pip install -e ".[demo,dev,twilio]"`, and copy `.env.example`
to `.env`.

## Command line

The package installs a `juniper` command (defined in `src/juniper/main.py`):

| Command | What it does |
| --- | --- |
| `juniper demo [--port 8501]` | Start the Streamlit demo UI |
| `juniper init-db` | Create the database tables |
| `juniper seed` | Load sample customers and orders |
| `juniper reset-db [--yes]` | Delete all data and recreate the tables |
| `juniper chat PHONE` | Text Juniper from the terminal as PHONE (the baker's number or a customer's) |
| `juniper serve [--host 0.0.0.0] [--port 8000]` | Start the web server with the Twilio SMS webhook (see [twilio.md](twilio.md)) |

Add `-v` before the command to log tool calls, for example `juniper -v chat +15551234567`.
`python -m juniper.main` works too.

`scripts/seed_demo.sh` resets the local database and loads sample data in one step.

## Project layout

```
.github/workflows/ci.yml   Lint, tests (SQLite and Postgres), and promotion of main to the deploy branch
docs/                      Architecture, configuration and development notes
scripts/                   Setup and demo helper scripts
src/juniper/
  main.py                  CLI entry point
  config.py                Settings from config.yaml and environment variables
  agents/                  Claude agents: tool loop, customer agent, baker agent
  models/                  SQLAlchemy schema (orm.py) and engine and sessions (database.py)
  services/                Business logic: rules, orders, actions, conversations, router, messaging, seed
  utils/                   Clock, formatting and phone helpers
  ui/                      Streamlit demo UI
  web/                     FastAPI app with the Twilio inbound SMS webhook
tests/                     Mirrors src/juniper: agents/, models/, services/, utils/, web/, test_main.py
config.yaml                Menu, prices, pickup schedule, cutoff, payment methods, message templates
```

## Tests and linting

```bash
pytest
ruff check src tests
ruff format src tests
```

The tests cover pickup days, the cutoff table, same-day and past dates, pricing and variants, the
weekly limit, every status transition, customer change rules, notifications, and the agent loop with
a scripted model (including that an order cannot be placed without the customer's yes). They make
no API calls.

GitHub Actions runs the same lint and test steps on Python 3.11 and 3.12 for every push to `main`
and every pull request.
