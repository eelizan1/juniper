# Monitoring

How to know that a customer's text went unanswered, a text or email did not arrive, or Juniper is down.

## What Juniper keeps

`juniper.services.activity` writes these to the database, next to the orders. Nothing goes to another company.

| Table | What is in it |
| --- | --- |
| `turns` | Each incoming text: whether it was answered, the reply, the model and tool calls, time taken, tokens and AI cost |
| `text_deliveries` | Each text handed to Twilio and whether it arrived |
| `problems` | What went wrong. Repeats within an hour are counted on one row |

The row in `turns` is stored before Twilio's request is answered, so a text is known about even if the server stops
halfway through it. The dashboard's Activity page shows all three.

AI cost is an estimate from the prices in `activity.PRICES`. Update them when `JUNIPER_MODEL` or the prices change. A
model that is not listed shows its tokens and no cost.

## Alerts

`juniper.services.monitor` runs inside `juniper serve` and checks every 15 seconds. It emails about:

- a text with no reply after 3 minutes, or a turn that ended without one
- an AI failure, where the sender got an apology instead of an answer
- a text that Twilio refused, could not deliver, or still had waiting after 15 minutes
- an order email that could not be sent
- a server error on any address

After an email about one kind of problem, more of that kind are held for 30 minutes and then sent together. An email holds
the phone number and the error, never the customer's text. A text that carriers never confirm is not an alert, because
some carriers do not report arrival.

Alerts go to `JUNIPER_ALERT_EMAIL`, or `baker_email` in `config.yaml` when that is blank, and only when
`ENABLE_EMAIL_RESEND=true`. Resend's test sender only delivers to its own account's address (docs/resend.md). Without
Resend, or when it is down, problems still show on the Activity page.

## Outside uptime check

Juniper cannot report that it is down itself, so something outside has to look. `/healthz` answers 200 when the server
and its database work, and 503 when the database does not. In UptimeRobot (free, checks every 5 minutes):

1. Create an account and choose New monitor, type HTTP(s).
2. URL: `https://` + the production `juniper` domain + `/healthz`.
3. Interval 5 minutes, email alerts on.

It sees only that address and its answer, which holds no customer data.
