# Email through Resend

Juniper records every email in the `email_outbox` table (the "Emails sent" tab). With
`ENABLE_EMAIL_RESEND=true` it also sends each one through [Resend](https://resend.com).

## Who gets email

- **The baker**, at `business.baker_email` in `config.yaml`, for every new order (including ones
  she enters by hand) and for changes and cancellations she did not make herself. Same rule as
  her order texts. The email has the customer's name, phone and email, the items, total, pickup
  and notes. Leave `baker_email` blank to turn these off.
- **Customers** only when `orders.confirmation_channels` includes `email`. It is `[text]` for now,
  so customers get their confirmation by text only, and new customers are asked for their full
  name only. Adding `email` back also brings back the email question during onboarding (update
  `business.greeting` to ask for it too).

The wording is in `config.yaml` under `messages` (`baker_email_subject`, `baker_email_body`).

## Setup

1. Create a Resend account with the baker's email address (junipersourdough@gmail.com).
   Until a domain is verified, Resend's test sender `onboarding@resend.dev` can only deliver to
   the address the account was created with, so this is what lets it work for free with no domain.
2. In the Resend dashboard, open API Keys and create a key with "Sending access".
3. Put it in your environment (your own `.env` locally, or the service's Environment tab on Render).
   Do not paste it anywhere else:

   ```
   ENABLE_EMAIL_RESEND=true
   RESEND_API_KEY=re_...
   EMAIL_FROM=
   ```

4. Restart the app. `juniper serve` prints `Email: Resend`, and `/healthz` shows `"email": "resend"`.
5. Place a test order. The baker's inbox gets the email; check spam the first time.

The free plan allows about 3,000 emails a month and 100 a day.

## Sending to customers later

To email customers, verify a domain (for example junipersourdough.com) in Resend under Domains,
add the DNS records it shows, set `EMAIL_FROM` to an address on it, such as
`Juniper Sourdough <orders@junipersourdough.com>`, and add `email` to
`orders.confirmation_channels`.

## When a send fails

The order is always kept. The outbox row is marked `failed`, an `email_failed` entry goes to the
audit log with Resend's reason, and the error is logged. A 403 that mentions "testing emails"
means the recipient is not the account's own address and no domain is verified yet.
