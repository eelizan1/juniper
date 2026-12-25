# Architecture

```
 Customer phone ─┐
                 ├─> Juniper number ─> router ─┬─> customer agent ─┐
 Baker's phone ──┘   (simulator or           └─> baker agent ────┤
                      Twilio webhook)                               v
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

## Design principles

- **The AI drafts, code decides.** Agents can only call tools. Prices and totals come from
  `config.yaml` through `rules.price_items`. Pickup windows, the order cutoff and the no
  same-day rule come from `rules.check_pickup_date`. Status changes go through
  `rules.check_transition`.
- **Nothing changes without a yes.** Every change an agent makes (new order, edit, cancellation,
  status, payment, manual order, message to a customer) is first proposed and stored. Code only
  carries it out after the person has sent another message, and checks the rules again at that
  point, so a cutoff that passed in the meantime still blocks it. The one exception is the baker's
  approve or decline of a waiting order, which is already an answer and applies at once.
- **Customers only see their own orders.** Orders are looked up by the sender's phone number.
- **A person is one reply away.** Only when a customer asks to speak with the baker or a person,
  Juniper offers "Reply HANDOFF to speak with Jenna". Juniper never starts a handoff itself. On
  HANDOFF the baker is asked "Accept handoff?". When she says yes, both sides are told they are
  connected; Juniper then stays quiet with that customer, forwards their texts to her, and sends her
  replies straight out, signed with her name. She texts "end handshake" to give the chat back, and the customer
  is told Juniper is back (a chat with no texts either way for 30 minutes also ends). If Juniper
  itself fails, the customer gets an apology and the baker an alert, with no handoff. See
  `juniper.services.handoff`.
- **Everything is logged.** Every action is written to the audit log with before and after values.

## Order lifecycle

```
PENDING_APPROVAL ──> CREATED ──> IN_PROGRESS ──> COMPLETED
       │                │              │
       └────────────────┴──────────────┴──> CANCELLED
```

PENDING_APPROVAL is only for a customer order over `orders.approval_loaf_threshold` loaves or for
another pickup date, time or place: the baker approves it (CREATED) or declines it (CANCELLED,
or back to its earlier confirmed pickup if the customer was moving an existing order). Every other order starts at CREATED.

Payment status (unpaid or paid) is tracked separately and set by the baker at pickup. Customers can
change or cancel on their own only while an order is PENDING_APPROVAL or CREATED and before the cutoff.

## Data model

`customers`, `orders` (status, payment status, total, pickup date and window), `order_items` (item,
variant, quantity and the price at the time of the order), `conversations` (one per phone number,
with handoff state and any proposal waiting for a yes), `messages`, `audit_log` and
`email_outbox`, plus `availability`: one row with the live pickup hours, closed dates and order
notice, seeded from `config.yaml` and then edited by the baker through the assistant. Menu items live
in `config.yaml`, not in the database. Orders
keep the item name and price they were placed with, so history stays correct when the menu changes.

## Where the code lives

| Concern | Module |
| --- | --- |
| Inbound texts and routing by phone number | `juniper.services.router` |
| Business rules (pickup days, cutoff, pricing, lifecycle) | `juniper.services.rules` |
| Orders and customers: rules, audit log, notifications | `juniper.services.orders` |
| Propose-then-confirm guard for agent changes | `juniper.services.actions` |
| Conversations and message storage | `juniper.services.conversations` |
| SMS and email transports (simulator, Twilio) | `juniper.services.messaging` |
| Twilio inbound SMS webhook (`juniper serve`) | `juniper.web.app` |
| React dashboard API and its sign-in | `juniper.web.dashboard`, `juniper.web.auth` |
| Claude tool-use loop and history | `juniper.agents.base` |
| Customer and baker agents and their tools | `juniper.agents.customer`, `juniper.agents.baker` |
| Database schema and sessions | `juniper.models.orm`, `juniper.models.database` |
| Settings from `config.yaml` and the environment | `juniper.config` |
| Clock, formatting and phone helpers | `juniper.utils` |
| Demo UI | `juniper.ui.streamlit_app` |
