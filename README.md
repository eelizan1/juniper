# Juniper

Text-based ordering and back-office assistant for a small sourdough bakery. Customers and the
baker text one number; Claude agents answer, and business logic in code decides every price,
total, cutoff and status. This repository is the MVP demo: a Python backend package plus a
Streamlit UI that simulates the text line and gives the baker her views.

The design lives on the Notion page "Juniper". This README covers how to run the demo and how the
code maps to that design.

## Setup

Requires Python 3.11 or newer.

```bash
cd "Juniper"
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Then edit `.env` and set at least `ANTHROPIC_API_KEY` (get one at https://platform.claude.com).
Without a key the app still runs, but every chat message falls back to a baker handoff.

## Run

```bash
streamlit run app/streamlit_app.py
```

Open http://localhost:8501 and enter the password (`juniper` unless you set `JUNIPER_APP_PASSWORD`).
Click "Load sample data" in the sidebar for a few customers and orders.

Run the tests:

```bash
pytest
```

## What to try

In the Text simulator tab, pick who is texting:

1. Choose "New customer number" and text "Hi, can I get 2 white sandwich loaves?" Juniper greets
   you and asks for your name and email before ordering.
2. Give a name and email and ask for Monday. If Monday's cutoff has passed, Juniper explains why
   and offers the next open dates.
3. Pick a date. Juniper reads back the items, total and pickup window and asks you to confirm.
   Reply "yes". The confirmation text appears in the chat, the email shows up in "Emails sent",
   and the baker gets a text (switch to "Baker" to see it).
4. Ask for a chilli oil loaf without saying the heat level; Juniper asks Mild, Medium or Hot.
5. Text "change my order to 3 loaves" or "cancel my order".
6. As the Baker: "what's on for this week?", "how many loaves do I need for Wednesday?",
   "mark J-XXXXXX in progress", "Maya paid cash", "add a walk-up sale: 2 white loaves, paid cash,
   already handed over", "text Luis that his bread is ready early".
7. As a customer, say something the agent should not handle ("can you do a wedding cake?").
   Juniper hands off: the baker gets a text, and the chat stays quiet until she hands it back in
   the Conversations tab, where she can also reply herself.

The Orders tab has the table, status and payment updates, and a manual order form. The Calendar
tab shows pickups by date with open or closed status. The Audit log tab shows every action.

To demo the cutoff rules at a fixed time, start the app with a pinned clock, for example
`JUNIPER_NOW=2026-12-14T09:00:00-05:00 streamlit run app/streamlit_app.py`. The clock starts at
that moment and runs forward from there.

## Layout

```
config.yaml              Menu, prices, variants, pickup schedule, cutoff, payment methods, message templates
juniper/                 Backend package (no Streamlit imports; grows into the production service)
  config.py              Loads config.yaml and environment secrets
  rules.py               Pure business rules: pickup days, 48 hour cutoff, pricing, lifecycle
  services.py            Order and customer operations: rules + audit log + notifications
  actions.py             Propose-then-confirm guard for every change an agent makes
  models.py, db.py       SQLAlchemy schema (Postgres-ready) and session setup
  conversations.py       One conversation per phone number, message storage
  messaging.py           SMS and email transport interfaces (simulator and outbox stubs today)
  router.py              Inbound entry point: routes by phone number, runs the agent, handles failures
  agents/base.py         Manual tool-use loop on the Claude Messages API
  agents/customer.py     Customer agent and its tools
  agents/baker.py        Baker agent and its tools
  seed.py                Sample data
  clock.py               Current time, overridable for demos and tests
app/streamlit_app.py     Demo UI (thin client over the package)
tests/                   Business rule, lifecycle and agent loop tests
```

## How the design is enforced

- The AI drafts, code decides. Agents only call tools. Prices and totals come from `rules.price_items`
  using `config.yaml`; pickup windows, the 48 hour cutoff and no same-day orders come from
  `rules.check_pickup_date`; status changes go through `rules.check_transition`.
- Confirmation before saving. Every change (new order, change, cancel, status, payment, manual
  order, customer message) is first proposed and stored on the conversation. It only runs when the
  agent confirms after the person has sent another message, and code checks that. The rules run
  again at confirm time, so a cutoff that passed in the meantime still blocks it.
- Routing. The baker's number (`JUNIPER_BAKER_PHONE`) goes to the baker agent; every other number is
  a customer, and new numbers become new customers. A customer cannot see or touch another
  customer's orders.
- Handoff. If the agent is unsure, the customer needs a person, or anything fails, the chat is
  handed to the baker: she gets a text, Juniper stops answering that customer, and new texts from
  them are forwarded to her until she hands the chat back.
- Audit. Every action is written to `audit_log` with before and after values.
- Notifications. New, changed and cancelled orders send the customer a text and an email (templates
  in `config.yaml`). The baker gets a text for every new order, including ones she enters by hand,
  and for changes and cancellations unless she made them herself. Baker texts go through the same
  SMS interface as everything else, so they become real texts once Twilio is connected; in the demo
  they appear when you text as "Baker".

## Defaults chosen for the demo

These were not pinned down in the spec; change them in `config.yaml` or `.env`.

- Time zone: America/New_York (Eastern).
- Weekly loaf limit: off. When set, it caps total loaves across all orders in one Monday to Sunday
  week (not per customer).
- Manual orders by the baker skip the pickup schedule and cutoff, so she can record market and
  walk-up sales on any day. They are still priced from config. Such orders have no pickup window.
- The baker may also change an order after the customer cutoff; customers may not.
- Cancelled orders keep their history. Completed and cancelled orders cannot change status again.
- Venmo handle, Zelle contact and pickup location in `config.yaml` are placeholders.
- Order references look like `J-4F7Q2K`.
- Model `claude-sonnet-5-5` at effort `medium`, with server-side refusal fallback turned on
  (`fallbacks: "default"`), so a declined request is retried on a fallback model. Set
  `JUNIPER_MODEL` or `JUNIPER_EFFORT` to change it.
- The demo password is shared and simple. It is not real authentication.

Three small additions to the spec's data model: `conversations.pending_action` (the proposal waiting
for a yes), `messages.author` (agent, system or baker), and an `email_outbox` table that records
every email so the demo can show them.

## Moving toward production

- Postgres: set `DATABASE_URL=postgresql+psycopg://...` (for example Supabase) and
  `pip install -e ".[postgres]"`. Tables are created on startup; add Alembic migrations before real data.
- SMS: implement `messaging.SmsTransport` with Twilio and call `messaging.set_transports(...)` at
  startup. Expose `router.handle_inbound(phone, body)` behind a FastAPI webhook for Twilio's inbound
  messages. Start A2P 10DLC registration early.
- Email: implement `messaging.EmailTransport` with Resend or Postmark.
- Replace the shared password with real authentication before the baker web app goes live.
