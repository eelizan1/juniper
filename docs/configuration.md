# Configuration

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
| `JUNIPER_APP_PASSWORD` | Shared password for the demo UI (not real authentication). Required, 10 characters or more, on a hosted Postgres database |
| `DATABASE_URL` | SQLite by default; any SQLAlchemy URL, for example Postgres. `postgres://` and `postgresql://` URLs use psycopg 3 |
| `JUNIPER_MODEL`, `JUNIPER_EFFORT` | Model and effort for both agents (default `claude-sonnet-5-5`, `medium`) |
| `JUNIPER_NOW` | Optional start time for the demo clock |
| `ENABLE_SMS_TWILIO` | `true` sends real texts through Twilio; `false` (default) keeps the simulator |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER` | Twilio credentials and number, needed only with `ENABLE_SMS_TWILIO=true` |
| `PUBLIC_BASE_URL` | Public URL of `juniper serve`, used to check Twilio webhook signatures |
| `ENABLE_EMAIL_RESEND` | `true` sends real email through Resend; `false` (default) keeps email in the outbox |
| `RESEND_API_KEY` | Resend API key, needed only with `ENABLE_EMAIL_RESEND=true` |
| `EMAIL_FROM` | Sender address; blank uses Resend's test sender `onboarding@resend.dev` |

Setting up real SMS (Twilio account, number, A2P 10DLC registration, ngrok and hosting) is
covered in [twilio.md](twilio.md). Real email through Resend is covered in [resend.md](resend.md).

Both agents run on the Claude Messages API with server-side refusal fallback turned on, so a
declined request is retried on a fallback model.
