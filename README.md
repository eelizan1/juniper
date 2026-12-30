# Juniper

Juniper is a text-message ordering and back-office assistant for a small home sourdough bakery.

Customers text one phone number to ask questions and to place, check, change or cancel pickup
orders. The baker texts the same number from her own phone to check orders, update statuses,
record payments, enter walk-up sales and message customers. Claude agents handle the
conversations, and plain Python code decides every price, total, pickup window, cutoff and status.

> Status: working MVP demo. By default text messages and email are simulated (a chat simulator and
> an on-screen outbox), and the data lives in SQLite. Real SMS through Twilio can be turned on with
> `ENABLE_SMS_TWILIO=true` (see [docs/twilio.md](docs/twilio.md)), and real email through Resend
> with `ENABLE_EMAIL_RESEND=true` (see [docs/resend.md](docs/resend.md)). Postgres is supported too.

## Features

For customers
- Order by text, with no app or account. First-time customers give their name once (and their email
  too when customer emails are on).
- Ask about the menu, prices, pickup days and availability.
- Place, look up, change or cancel an order. Juniper reads back a summary and waits for a yes.
- Only valid pickup slots are offered, before the order deadline (Monday 5 pm for Wednesday pickup), never the same day. If a date is
  too soon, Juniper suggests the next open dates.
- Confirmation by text with items, total, pickup window and payment details. Customer emails are
  off for now (`orders.confirmation_channels` in config.yaml); the baker gets an email for every
  new, changed or cancelled order instead.

For the baker
- Text Juniper to list or search orders (by pickup date or by the day they were placed), move orders through their statuses, mark orders paid,
  enter orders by hand, see how many loaves to bake, or send a customer a message.
- A text on her phone for every new order, and for changes and cancellations made by customers.
- Customers can ask for her by replying HANDOFF. She accepts or declines by text; once connected,
  whatever she texts back goes straight to them, signed with her name, until she texts "end handshake".
- A web view with an orders table, a pickup calendar, every conversation, sent emails and an
  audit log of every action.

## How it works

Texts arrive at one number. The router sends the baker's number to the baker agent and every other
number to the customer agent. The agents can only call tools; the tools call the business rules,
which take every value from `config.yaml` and write to the database, the audit log and the
outgoing texts and emails. Nothing an agent proposes is saved until the person replies yes.

See [docs/architecture.md](docs/architecture.md) for the diagram, design principles, order
lifecycle and data model.

## Quick start

Requires Python 3.11 or newer and an Anthropic API key (https://platform.claude.com).

```bash
git clone https://github.com/eelizan1/juniper.git
cd juniper
scripts/dev_setup.sh          # creates .venv, installs Juniper, copies .env.example to .env
source .venv/bin/activate
# set ANTHROPIC_API_KEY in .env
juniper demo
```

Open http://localhost:8501, enter the demo password (`juniper` unless you set
`JUNIPER_APP_PASSWORD`), and click "Load sample data" in the sidebar. Without an API key the app
still runs, but every chat message gets an apology and the baker an alert.

You can also text Juniper from the terminal with `juniper chat +15551234567`. See
[docs/development.md](docs/development.md) for every command.

## Try it

In the Text simulator tab, choose who is texting.

As a new customer:
1. Text "Hi, can I get 2 white sandwich loaves?" Juniper greets you and asks for your name.
   Send it, and Juniper replies with the menu, prices and heat options, the general pickup hours and
   the order deadline, and asks what you would like, the pickup date and time, and how you will pay.
   Answer with something like "2 white loaves, wed dec 23 at 3pm, venmo". If you leave out the calendar
   date ("wed at 3pm"), Juniper asks which Wednesday. Every order records a pickup time and a payment
   method; orders the baker enters through the Admin assistant need a payment method too. These onboarding texts are written by code
   (`welcome_text` and `ask_details_text` in `agents/customer.py`), so they are the same in the simulator
   and over real SMS.
2. Ask for a day whose cutoff has passed. Juniper explains why and offers the next open dates. Ask for
   another day, such as a Friday at 2 pm: Juniper asks for the order details, and the order waits for Jenna's approval.
3. Pick a date and reply "yes" to the summary. The confirmation text appears in the chat, the baker's
   order email appears under "Emails sent", and the baker gets a text.
4. Ask for a chilli oil loaf without a heat level. Juniper asks for Mild, Medium or Hot.
5. Text "change my order to 3 loaves" or "cancel my order". Text only "cancel" and Juniper asks if you mean an order or the texts.
6. Ask to speak with Jenna. Juniper offers "Reply HANDOFF to speak with Jenna". Reply HANDOFF, then pick "Baker" and answer yes to "Accept handoff?". Both sides are
   connected; the baker's texts reach the customer signed "- Jenna". Text "end handshake" to
   give the chat back to Juniper.
7. Ask something unrelated to bread, such as "write me a poem". Juniper sends the fixed
   `business.off_topic_reply` from config.yaml.

As the baker, open the Admin assistant tab (or pick "Baker" in the Text simulator to text Juniper as
her phone). The Admin assistant is the same baker agent in its own chat, kept apart from her texts and
never sent by SMS, with shortcut buttons, Confirm and Discard buttons for a pending change, and a few
numbers at a glance. Try:
- "What's on for this week?" or "How many loaves do I need for Wednesday?"
- "Mark J-XXXXXX in progress" or "Maya paid cash"
- "Add a walk-up sale: 2 white loaves, paid cash, already handed over"
- "Text Luis that his bread is ready early"

To try the cutoff rules at a fixed time, start the app with a pinned clock, for example
`JUNIPER_NOW=2026-12-14T09:00:00-05:00 juniper demo`. The clock starts at that
moment and runs forward.

## Configuration

Menu, prices, payment methods and message templates live in `config.yaml`. The pickup schedule,
closed dates and order notice start there too, but are then stored in the database so the baker can
change them by asking the assistant.
Secrets and settings such as the API key and the baker's phone number come from environment
variables (see `.env.example`). Details are in [docs/configuration.md](docs/configuration.md).

## Project layout

```
.github/workflows/   CI: lint and tests on pull requests and main; Promote to production moves the deploy branch
docs/                Architecture, configuration and development notes
scripts/             Setup and demo helper scripts
src/juniper/         The Python package
  main.py            CLI entry point (the juniper command)
  config.py          Settings
  agents/            Claude agents: tool loop, customer agent, baker agent
  models/            Database schema and sessions
  services/          Business logic: rules, orders, confirmations, conversations, routing, messaging
  utils/             Clock, formatting and phone helpers
  ui/                Streamlit demo UI
  web/               Twilio SMS webhook (FastAPI)
tests/               Mirrors src/juniper
config.yaml          Business configuration
pyproject.toml       Dependencies, build, pytest and ruff settings
requirements.txt     Install line for Streamlit Community Cloud
render.yaml          Render Blueprint for the Twilio webhook service
```

## Tests

```bash
pytest
ruff check src tests
```

The tests make no API calls. The agent loop is tested with a scripted model. Set `TEST_DATABASE_URL` to
run them against Postgres.

## Hosting

The demo runs on Streamlit Community Cloud with a Supabase Postgres database; the Twilio webhook runs on
Render once real texting is on. Steps and the list of secrets are in [docs/deployment.md](docs/deployment.md).
The move to Railway, with separate dev and production environments, is in [docs/railway.md](docs/railway.md).
Alerts and the record of each text are in [docs/monitoring.md](docs/monitoring.md).

## Roadmap

- Go live on real SMS: buy a Twilio number and finish A2P 10DLC registration (the code is in place,
  see [docs/twilio.md](docs/twilio.md)).
- Customer confirmation emails from a verified domain (the Resend sender is in place).
- Postgres (for example Supabase) with Alembic migrations.
- A full baker web app with real authentication, payments and revenue history.
- Bake planning and ingredient shopping suggestions.
- Optional card payments at pickup.
