# Railway

Railway replaces Render, Streamlit Cloud and Supabase with one project:

| Service | Built from | Public address |
| --- | --- | --- |
| `juniper-ui` | `eelizan1/juniper-ui` | Yes. The dashboard the baker opens |
| `juniper-api` | `eelizan1/juniper` (this repository) | Yes. Only Twilio needs it |
| `Postgres` | Railway's Postgres | No |

The dashboard passes `/api` requests to `juniper-api` over Railway's private network, so the browser sees one
address and the sign-in cookie stays on it. Both repositories have a `Dockerfile`, which Railway builds without any
other build settings.

The project has two environments, each with its own services, variables and database:

| | `production` | `dev` |
| --- | --- | --- |
| Data | Real orders | Made-up orders |
| Texts | Real, once Twilio is moved over | Simulated |
| Simulator, sample data and clear data buttons | Off | On |
| Deploys | By hand, when you release | On every merge to `main`, after the tests pass |

## 1. Create the project, in `production`

Keep `ENABLE_SMS_TWILIO=false` here until the move in step 4.

1. New Project, then add a Postgres database. Leave its name as `Postgres`.
2. Add a service from the GitHub repository `eelizan1/juniper` and name it `juniper-api`. The names matter, because the
   variables below refer to them.
3. Give it these variables:

   ```
   PORT=8000
   DATABASE_URL=${{Postgres.DATABASE_URL}}
   ENABLE_DASHBOARD_API=true
   ENABLE_TEST_TOOLS=false
   ENABLE_SMS_TWILIO=false
   ENABLE_EMAIL_RESEND=false
   JUNIPER_APP_PASSWORD=(a password of 10 or more characters)
   JUNIPER_BAKER_PHONE=(the baker's number, +1 and ten digits)
   ANTHROPIC_API_KEY=(the Claude API key)
   ```

4. In its settings, set the healthcheck path to `/healthz` and the branch to `deploy`, which only moves after the tests
   pass.
5. Add a service from `eelizan1/juniper-ui`, name it `juniper-ui`, and give it these variables:

   ```
   PORT=8080
   API_URL=http://${{juniper-api.RAILWAY_PRIVATE_DOMAIN}}:${{juniper-api.PORT}}
   ```

6. Deploy, then generate a domain for `juniper-ui` under Settings, Networking, with port 8080. Open it and sign in with
   `JUNIPER_APP_PASSWORD`. Juniper creates its tables on the first start.
7. In both services' settings, disable automatic deploys. To release, open the command palette (Cmd+K) and choose
   Deploy Latest Commit.
8. Open the Postgres service's Backups tab and turn on the daily schedule. On the Hobby plan it is off until you do.

## 2. Add `dev`

1. In the environment menu at the top, choose New Environment, Duplicate Environment, and name it `dev`.
2. Review the staged changes before deploying them. Sealed variables are not copied. Change these on `juniper-api`:

   ```
   ENABLE_TEST_TOOLS=true
   JUNIPER_APP_PASSWORD=(a different password)
   ```

   Check that `ENABLE_SMS_TWILIO` and `ENABLE_EMAIL_RESEND` are `false`. Never put the Twilio values here.
3. Set the branch to `main` on both services, turn automatic deploys on, and turn on Wait for CI.
4. Generate a domain for `juniper-ui` and sign in. The label at the top says "Test data". If any order is listed, stop:
   the database was copied or shared, and Clear data would delete it.

## 3. Test in `dev`

Load the sample data, text as a customer and as the baker in the simulator, and use the order buttons.

## 4. Move the live service

Do this together and at a quiet time. Render, Streamlit and Supabase stay as they are, so going back means pointing
Twilio at Render again.

1. Copy the real orders from Supabase into the `production` database, and compare the counts.
2. Generate a domain for `juniper-api` with port 8000. Add the Twilio values,
   `PUBLIC_BASE_URL=https://${{RAILWAY_PUBLIC_DOMAIN}}` and `ENABLE_SMS_TWILIO=true`, then the Resend values and
   `ENABLE_EMAIL_RESEND=true`.
3. `/healthz` on that domain should say `"sms": "twilio"`.
4. In the Twilio Messaging Service, change the webhook to `https://THAT-DOMAIN/webhooks/twilio/sms` and send a text.

## 5. Remove Streamlit, Render and Supabase

Once the dashboard has run in `production` for a while, delete `src/juniper/ui`, the `demo` extra, `.streamlit`,
`render.yaml` and `requirements.txt`, then close the old services.

These are only in Streamlit today, so decide on each one first: the Admin assistant chat, replying to a customer or
joining their chat, the calendar, the sent emails and the audit log. The baker can already do the first two by text.
