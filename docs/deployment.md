# Deployment

This is the setup in use today. The move to Railway is in [railway.md](railway.md).

The hosted demo has three parts:

| Part | Service | Notes |
| --- | --- | --- |
| Demo UI (simulator plus baker views) | Streamlit Community Cloud | Free. Talks to the database directly; no separate backend is needed while texts are simulated |
| Database | Supabase Postgres | Free tier. A free project pauses after a week with no activity; restore it from the Supabase dashboard |
| Twilio SMS webhook (`juniper serve`) | Render | Only needed once real texting is turned on. Free plan sleeps after 15 idle minutes, which can make Twilio time out on the first text; use Starter (about $7 a month) when going live |

Both Streamlit Cloud and Render deploy from the `deploy` branch. CI moves `deploy` to the newest commit
on `main` only after every test job has passed (lint, tests on Python 3.11 and 3.12, and the tests
against Postgres), so a red build never reaches the demo. Do not push to `deploy` by hand.

## Before it goes on the internet

- Set `JUNIPER_APP_PASSWORD` to something only you and the baker know, at least 10 characters. On a
  hosted (Postgres) database the app refuses to open with the default password or a short one.
- Set a monthly spending limit on the Anthropic API key (Claude Console, Settings, Limits). Anyone with
  the demo password can run the agents on your key.
- The demo password is a shared password, not real accounts. Fine for a demo with test data; not for real
  customer data.

## 1. Supabase

1. Create a project. Save the database password it asks for.
2. Open Connect, choose Session pooler, and copy the URI. It looks like
   `postgresql://postgres.PROJECTREF:[YOUR-PASSWORD]@aws-0-REGION.pooler.supabase.com:5432/postgres`.
   Put the database password in place of `[YOUR-PASSWORD]` and add `?sslmode=require` at the end.
   Use the pooler, not the direct connection: the direct host is IPv6 only, and Streamlit Cloud cannot
   reach it.
3. Optional: in Project Settings, Data API, turn the Data API off. Juniper does not use it. Juniper also
   turns on row level security on its tables, so the public API roles see no rows either way.

Juniper creates its tables on first start. Nothing needs to be run in the SQL editor.

## 2. Streamlit Community Cloud

1. Create app, from GitHub. Repository `eelizan1/juniper`, branch `deploy`, main file path
   `src/juniper/ui/streamlit_app.py`.
2. Advanced settings: Python 3.12. Paste the secrets below into the Secrets box.
3. Deploy. Streamlit installs `requirements.txt` and redeploys every time `deploy` moves.

Secrets (see `.streamlit/secrets.toml.example`):

```toml
ANTHROPIC_API_KEY = "sk-ant-..."
DATABASE_URL = "postgresql://postgres.PROJECTREF:PASSWORD@aws-0-REGION.pooler.supabase.com:5432/postgres?sslmode=require"
JUNIPER_APP_PASSWORD = "a long shared password"
JUNIPER_BAKER_PHONE = "+1XXXXXXXXXX"
ENABLE_SMS_TWILIO = "false"
```

Top-level secrets become environment variables, which is where Juniper reads its settings. After
changing a secret, reboot the app from its menu.

In the app's Settings, Sharing, you can also limit who can open the app to people you invite by email,
on top of the demo password.

## 3. Render (when real SMS is turned on)

1. New, Blueprint, pick `eelizan1/juniper`. Render reads `render.yaml` and creates the `juniper-sms`
   web service on the `deploy` branch.
2. It asks for each secret: the same `ANTHROPIC_API_KEY`, `DATABASE_URL`, `JUNIPER_BAKER_PHONE` and
   `JUNIPER_APP_PASSWORD` as Streamlit, plus the Twilio values from [twilio.md](twilio.md).
   `PUBLIC_BASE_URL` is the service's URL, for example `https://juniper-sms.onrender.com`.
3. Check `https://YOUR-SERVICE.onrender.com/healthz`, then point the Twilio number's incoming message
   webhook at `https://YOUR-SERVICE.onrender.com/webhooks/twilio/sms` and set `ENABLE_SMS_TWILIO=true`.

Render prompts for secrets only when the Blueprint is first created. Change them later under the
service's Environment tab.

## Secrets: where each one goes

| Variable | Streamlit Cloud | Render |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | yes | yes |
| `DATABASE_URL` (Supabase session pooler) | yes | yes |
| `JUNIPER_APP_PASSWORD` | yes | yes |
| `JUNIPER_BAKER_PHONE` | yes | yes |
| `ENABLE_SMS_TWILIO` | `false` | `false` until Twilio is ready |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER`, `PUBLIC_BASE_URL` | no | when SMS goes live |

GitHub Actions needs no secrets: the tests make no API calls and bring their own Postgres.

## Running the tests against Postgres locally

```bash
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/juniper_test pytest
```

The tests wipe that database, so never point it at Supabase.
