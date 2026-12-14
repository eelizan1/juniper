# Juniper

Juniper is a text-message ordering and back-office assistant for a small home sourdough bakery.

Customers text one phone number to ask questions and to place, check, change or cancel pickup
orders. The baker texts the same number from her own phone to check orders, update statuses,
record payments, enter walk-up sales and message customers. Claude agents handle the
conversations, and plain Python code decides every price, total, pickup window, cutoff and status.

> Status: working MVP demo. Text messages and email are simulated (a chat simulator and an
> on-screen outbox), and the data lives in SQLite. Interfaces for Twilio, a transactional email
> service and Postgres are already in place.

## Features

For customers
- Order by text, with no app or account. First-time customers give their name and email once.
- Ask about the menu, prices, pickup days and availability.
- Place, look up, change or cancel an order. Juniper reads back a summary and waits for a yes.
- Only valid pickup slots are offered, at least 48 hours ahead, never the same day. If a date is
  too soon, Juniper suggests the next open dates.
- Confirmation by text and email with items, total, pickup window and payment details.

For the baker
- Text Juniper to list or search orders, move orders through their statuses, mark orders paid,
  enter orders by hand, see how many loaves to bake, or send a customer a message.
- A text on her phone for every new order, and for changes and cancellations made by customers.
- Take over any customer conversation and reply as herself. Juniper also hands a chat to her when
  it is unsure or something fails.
- A web view with an orders table, a pickup calendar, every conversation, sent emails and an
  audit log of every action.

## How it works

```
 Customer phone ─┐
                 ├─> Juniper number ─> router ─┬─> customer agent ─┐
 Baker's phone ──┘   (simulator now,           └─> baker agent ────┤
                      Twilio later)                                 v
                                        business rules (prices, cutoffs, statuses)
                                                     │
                       config.yaml ──────────────────┤
                                                     v
                                    database (SQLite now, Postgres-ready)
                                                     │
                       ┌─────────────────────────────┼──────────────────────┐
                       v                             v                      v
               texts to customers           confirmation emails      Streamlit baker view
               and the baker
```

The router identifies the sender by phone number: the baker's registered number goes to the baker
agent and every other number is a customer.

### Design principles

- **The AI drafts, code decides.** Agents can only call tools. Prices and totals come from
  `config.yaml` through `rules.price_items`. Pickup windows, the 48 hour cutoff and the no
  same-day rule come from `rules.check_pickup_date`. Status changes go through
  `rules.check_transition`.
- **Nothing changes without a yes.** Every change an agent makes (new order, edit, cancellation,
  status, payment, manual order, message to a customer) is first proposed and stored. Code only
  carries it out after the person has sent another message, and checks the rules again at that
  point, so a cutoff that passed in the meantime still blocks it.
- **Customers only see their own orders.** Orders are looked up by the sender's phone number.
- **A person is always one step away.** If the agent is unsure, the request is out of scope, or
  anything fails, the chat is handed to the baker. Juniper stops answering that customer and
  forwards their texts to her until she hands the chat back.
- **Everything is logged.** Every action is written to the audit log with before and after values.

### Order lifecycle

```
CREATED ──> IN_PROGRESS ──> COMPLETED
   │              │
   └──────────────┴──> CANCELLED
```

Payment status (unpaid or paid) is tracked separately and set by the baker at pickup. Customers can
change or cancel on their own only while an order is CREATED and before the cutoff.

## Quick start

Requires Python 3.11 or newer and an Anthropic API key (https://platform.claude.com).

```bash
git clone https://github.com/eelizan1/juniper.git
cd juniper
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then set ANTHROPIC_API_KEY in .env
streamlit run app/streamlit_app.py
```

Open http://localhost:8501, enter the demo password (`juniper` unless you set
`JUNIPER_APP_PASSWORD`), and click "Load sample data" in the sidebar. Without an API key the app
still runs, but every chat message falls back to a baker handoff.

## Try it

In the Text simulator tab, choose who is texting.

As a new customer:
1. Text "Hi, can I get 2 white sandwich loaves?" Juniper greets you and asks for your name and email.
2. Ask for a day whose cutoff has passed. Juniper explains why and offers the next open dates.
3. Pick a date and reply "yes" to the summary. The confirmation text appears in the chat, the email
   appears under "Emails sent", and the baker gets a text.
4. Ask for a chilli oil loaf without a heat level. Juniper asks for Mild, Medium or Hot.
5. Text "change my order to 3 loaves" or "cancel my order".
6. Ask for something out of scope, such as a wedding cake. Juniper hands the chat to the baker.

As the baker:
- "What's on for this week?" or "How many loaves do I need for Wednesday?"
- "Mark J-XXXXXX in progress" or "Maya paid cash"
- "Add a walk-up sale: 2 white loaves, paid cash, already handed over"
- "Text Luis that his bread is ready early"

To try the cutoff rules at a fixed time, start the app with a pinned clock, for example
`JUNIPER_NOW=2026-12-14T09:00:00-05:00 streamlit run app/streamlit_app.py`. The clock starts at that
moment and runs forward.

## Configuration

`config.yaml` holds everything the bakery may want to change without touching code:

| Setting | Default |
| --- | --- |
| Menu | White Sandwich Loaf $10; Roasted Garlic, Rosemary and Cheese $15; Chilli Oil, Green Onion and Cheddar $15 (Mild, Medium or Hot) |
| Pickup schedule | Monday and Wednesday 12 pm to 5 pm; Tuesday, Thursday and Friday 5 pm to 10 pm |
| Order cutoff | 48 hours before the pickup window starts; no same-day orders |
| Weekly loaf limit | Off. When set, caps total loaves across all orders in a Monday to Sunday week |
| Payment | Cash, Venmo or Zelle, paid at pickup |
| Time zone | America/New_York |
| Message templates | Confirmation and cancellation texts and emails |

The Venmo handle, Zelle contact and pickup location in `config.yaml` are placeholders.

Environment variables (see `.env.example`):

| Variable | Purpose |
| --- | --- |
| `ANTHROPIC_API_KEY` | Claude API key |
| `JUNIPER_BAKER_PHONE` | The baker's personal number; texts from it go to the baker agent |
| `JUNIPER_APP_PASSWORD` | Shared password for the demo UI (not real authentication) |
| `DATABASE_URL` | SQLite by default; any SQLAlchemy URL, for example Postgres |
| `JUNIPER_MODEL`, `JUNIPER_EFFORT` | Model and effort for both agents (default `claude-sonnet-5-5`, `medium`) |
| `JUNIPER_NOW` | Optional start time for the demo clock |

Both agents run on the Claude Messages API with server-side refusal fallback turned on, so a
declined request is retried on a fallback model.

## Project layout

```
config.yaml              Menu, prices, pickup schedule, cutoff, payment methods, message templates
juniper/                 Backend package (no UI code; grows into the production service)
  rules.py               Pure business rules: pickup days, cutoff, pricing, lifecycle
  services.py            Order and customer operations: rules, audit log, notifications
  actions.py             Propose-then-confirm guard for every change an agent makes
  router.py              Inbound entry point: routes by phone number, runs the agent, handles failures
  agents/base.py         Tool-use loop on the Claude Messages API
  agents/customer.py     Customer agent and its tools
  agents/baker.py        Baker agent and its tools
  models.py, db.py       SQLAlchemy schema and session setup
  conversations.py       One conversation per phone number, message storage
  messaging.py           SMS and email transport interfaces
  config.py, clock.py    Settings and secrets; overridable clock
  seed.py                Sample data
app/streamlit_app.py     Demo UI: text simulator and baker views
tests/                   Business rule, lifecycle and agent loop tests
```

### Data model

`customers`, `orders` (status, payment status, total, pickup date and window), `order_items` (item,
variant, quantity and the price at the time of the order), `conversations` (one per phone number,
with handoff state and any proposal waiting for a yes), `messages`, `audit_log` and
`email_outbox`. Menu items and pickup windows live in `config.yaml`, not in the database. Orders
keep the item name and price they were placed with, so history stays correct when the menu changes.

## Tests

```bash
pytest
```

The tests cover pickup days, the cutoff table, same-day and past dates, pricing and variants, the
weekly limit, every status transition, customer change rules, notifications, and the agent loop with
a scripted model (including that an order cannot be placed without the customer's yes). They make
no API calls.

## Roadmap

- Real SMS through Twilio on a dedicated number (A2P 10DLC registration), behind a FastAPI webhook
  that calls `router.handle_inbound`.
- Confirmation emails through a transactional email service such as Resend or Postmark.
- Postgres (for example Supabase) with Alembic migrations.
- A full baker web app with real authentication, payments and revenue history.
- Bake planning and ingredient shopping suggestions.
- Optional card payments at pickup.
