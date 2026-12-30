# Configuration

`config.yaml` holds everything the bakery may want to change without touching code:

| Setting | Default |
| --- | --- |
| Menu | Plain Sourdough Loaf $12; Roasted Garlic, Rosemary and Parmesan $20; Garlic Chilli Oil, Scallion and Cheddar $20 (Mild, Medium or Hot); Chocolate Croissant Loaf $20; Jalapeño Cheddar Loaf $15; Pumpkin Spice Loaf $20 (limited time: `available_until` is its last possible pickup day, January 1, 2027) |
| Pickup schedule | Wednesday 12 pm to 5 pm. Other days or times are a special request that waits for Jenna's approval |
| Order cutoff | 43 hours before the pickup window starts, which is Monday 5 pm for Wednesday pickup; no same-day orders |
| Large order approval | Customer orders over 10 loaves wait for the baker's OK (`orders.approval_loaf_threshold`; null turns it off) |
| Weekly loaf limit | Off. When set, caps total loaves across all orders in a Monday to Sunday week |
| Pickup location | Ace Pickleball Club, 1425 Market Blvd Ste 200, Roswell, GA 30076 (`business.pickup_location`) |
| Payment | Cash or Venmo (@Still_Jenna), paid at pickup |
| Time zone | America/New_York |
| Baker name | Jenna (`business.baker_name`). Signs her texts to customers ("- Jenna") |
| Dashboard link | The production dashboard (`business.dashboard_url`). The baker assistant texts it when she asks; customers never get it |
| Off-topic reply | Declines politely (`business.off_topic_reply`) |
| Opt-in notice | Ends the first reply to a new customer: opt-out, help and rates (`business.sms_opt_in_notice`) |
| Message templates | Confirmation and cancellation texts and emails |

## Reaching the baker

Customer side: only when someone asks to speak with Jenna, the baker or a person, Juniper offers "Reply
HANDOFF to speak with Jenna". Replying HANDOFF asks her to join; until she does, Juniper keeps helping.
Then the customer gets "You're now connected to Jenna", or "Jenna isn't available right now" if she
declines. When she leaves, they get "Jenna has left the chat. You're back with Juniper."

Baker side: she gets "Ana Lee requested to speak with you. Accept handoff?" and answers yes or no
(with several waiting, "yes Ana"). Once connected, the customer's texts are forwarded to her and what
she texts back goes to them right away, signed with `business.baker_name`, with no confirm step. With
several chats connected she starts a reply with the customer's name ("Ana: ..."), and Juniper asks if
it cannot tell who a reply is for. She texts "end handshake" to give the chat back. A chat with no texts either
way for 30 minutes goes back to Juniper on the customer's next text, and she is told.

## Another pickup date, time or location needs the baker's OK

Pickup is at `business.pickup_location` in the regular days and hours. A customer can ask for another
date, time or place, or all of them, when ordering or later (until the change deadline). Juniper asks for
the full order details, reads the order back, and once the customer says yes:

- the order is saved as `PENDING_APPROVAL`, and the customer is texted that the request went to Jenna and
  the order is not confirmed yet;
- the baker's order text and email show what was asked for. One answer covers the whole order: she
  approves or declines by texting the assistant ("approve J-4F7Q2K") or with the buttons on the Orders tab;
- approving moves it to `CREATED` and the customer gets the usual confirmation text;
- declining cancels a new order. If the customer was changing an order that was already confirmed, it
  keeps its earlier pickup (`orders.pickup_before_request`). The customer is texted either way.

Closed dates, today and past days can't be requested, and a regular pickup day keeps its order deadline.

Orders the baker enters or changes herself can name any day and place, with no approval step. Each order
stores where it is picked up in `orders.location` (the usual location unless she set or approved
another), plus the customer's request in `location_request` and her answer in `location_status`.
Orders from before the column existed are filled in with the usual location on startup.

## Large orders need the baker's OK

1 to 5 loaves is a normal order and 6 to 10 is big but fine: both go through as usual. A customer
order of more than `orders.approval_loaf_threshold` loaves (10 by default) is unusual, so:

- when Juniper reads the order back, it gives the loaf count and asks the customer to check the amount
  is right, saying orders that large need Jenna's approval (if they meant fewer, it proposes again);
- once they confirm, the order is saved as `PENDING_APPROVAL`, not confirmed. The customer gets a
  "not confirmed yet" text instead of the usual confirmation, and the order is left off the bake list;
- the baker's order text and email say it needs her approval. She approves or declines by texting
  the assistant ("approve J-4F7Q2K"), or with the Approve order and Decline order buttons on the
  Orders tab, where waiting orders are listed;
- approving confirms it (status `CREATED`) and the customer gets the usual confirmation text.
  Declining cancels it and the customer is told. Either way she can add a note for them.

A customer who changes an order to more loaves than were already approved, and over the threshold,
waits for her again; an order still waiting that drops to the threshold or below is confirmed at
once. Customers can still change or cancel an order while it waits. Orders the baker enters or
changes herself never need approval. `orders.max_items_per_order`, if set, is a separate hard limit
that refuses larger orders outright.

## Pickup availability is edited by the baker

The pickup schedule, closed dates (`closed_dates`) and order cutoff in `config.yaml` are starting
values only. The first time the app runs against a database it copies them into the `availability`
table, and from then on the table is what counts. The baker changes them by asking the assistant
(texts from her phone or the Admin assistant tab), for example:

- "What are my pickup hours?"
- "Mondays 1 to 6 pm" or "no more Wednesday pickups"
- "Closed Dec 23 to 25 for the holidays" or "open Dec 25 again"
- "Make the notice 72 hours"

Each change is read back and only saved after she replies yes, the same as order changes. Several
days or dates asked for together are one change with one yes. It applies
to the very next text: the welcome message, the dates customers are offered, date checks and
change deadlines all read the stored values. Existing orders are never moved; if a change touches a
day that already has orders, the read-back names them. Every change is written to the audit log. The demo's Availability tab shows the current weekly
hours, notice period, upcoming closed dates and the next dates open for orders.

They live in the database rather than in `config.yaml` because a hosted app (Render, Streamlit
Cloud) resets its files to what is in the repository on every redeploy, which would undo the
baker's edits. To throw her changes away and go back to the file's values, run
`juniper reset-availability`.

Environment variables (see `.env.example`):

| Variable | Purpose |
| --- | --- |
| `ANTHROPIC_API_KEY` | Claude API key |
| `JUNIPER_BAKER_PHONE` | The baker's personal number; texts from it go to the baker agent |
| `JUNIPER_APP_PASSWORD` | Shared password for the dashboard and the demo UI. Required, 10 characters or more, on a hosted Postgres database |
| `DATABASE_URL` | SQLite by default; any SQLAlchemy URL, for example Postgres. `postgres://` and `postgresql://` URLs use psycopg 3 |
| `JUNIPER_MODEL`, `JUNIPER_EFFORT` | Model and effort for both agents (default `claude-sonnet-5-5`, `medium`) |
| `JUNIPER_NOW` | Optional start time for the demo clock |
| `ENABLE_SMS_TWILIO` | `true` sends real texts through Twilio; `false` (default) keeps the simulator |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER` | Twilio credentials and number, needed only with `ENABLE_SMS_TWILIO=true` |
| `PUBLIC_BASE_URL` | Public URL of `juniper serve`, used to check Twilio webhook signatures |
| `ENABLE_DASHBOARD_API` | `true` adds the `/api` routes the React dashboard uses. On by default with SQLite, off on a hosted database |
| `ENABLE_TEST_TOOLS` | `true` adds the dashboard's text simulator, sample data and clear data. Same defaults; ignored while `ENABLE_SMS_TWILIO` is on |
| `ENABLE_CLEAR_DATA` | `true` adds only the clear data button, even while `ENABLE_SMS_TWILIO` is on. It deletes every order, customer and text, so turn it off before real orders. Off by default |
| `ENABLE_EMAIL_RESEND` | `true` sends real email through Resend; `false` (default) keeps email in the outbox |
| `RESEND_API_KEY` | Resend API key, needed only with `ENABLE_EMAIL_RESEND=true` |
| `EMAIL_FROM` | Sender address; blank uses Resend's test sender `onboarding@resend.dev` |
| `JUNIPER_ALERT_EMAIL` | Who gets alerts about failures ([monitoring.md](monitoring.md)); blank uses `baker_email` in config.yaml |

Setting up real SMS (Twilio account, number, A2P 10DLC registration, ngrok and hosting) is
covered in [twilio.md](twilio.md). Real email through Resend is covered in [resend.md](resend.md).

Both agents run on the Claude Messages API with server-side refusal fallback turned on, so a
declined request is retried on a fallback model.
