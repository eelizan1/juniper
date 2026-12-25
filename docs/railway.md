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

| | `production` | `staging` |
| --- | --- | --- |
| Data | Real orders | Made-up orders |
| Texts | Real, once Twilio is moved over | Simulated |
| Simulator, sample data and clear data buttons | Off | On |
| Branch | `deploy` | `main` |
| Deploys | When you run Promote to production | On every merge to `main`, after the tests pass |

## 1. Create the project, in `production`

Keep `ENABLE_SMS_TWILIO=false` here until the move in section 5.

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

4. In its settings, set the healthcheck path to `/healthz` and the branch to `deploy`, which only moves when you
   run Promote to production (section 4).
5. Add a service from `eelizan1/juniper-ui`, name it `juniper-ui`, and give it these variables:

   ```
   PORT=8080
   API_URL=http://${{juniper-api.RAILWAY_PRIVATE_DOMAIN}}:${{juniper-api.PORT}}
   ```

6. Deploy, then generate a domain for `juniper-ui` under Settings, Networking, with port 8080. Open it and sign in with
   `JUNIPER_APP_PASSWORD`. Juniper creates its tables on the first start.
7. Run Promote to production once in `juniper-ui`, which creates its `deploy` branch, then set that service's branch to
   `deploy`. On both services turn automatic deploys on and leave Wait for CI off: the workflow has already checked the
   tests, and none run on `deploy`.
8. Open the Postgres service's Backups tab and turn on the daily schedule. On the Hobby plan it is off until you do.

## 2. Add `staging`

1. In the environment menu at the top, choose New Environment, Duplicate Environment, and name it `staging`.
2. Review the staged changes before deploying them. Sealed variables are not copied. Change these on `juniper-api`:

   ```
   ENABLE_TEST_TOOLS=true
   JUNIPER_APP_PASSWORD=(a different password)
   ```

   If `DATABASE_URL` was pasted in rather than a reference, replace it with the one from this environment's Postgres.
   Use the private address (`postgres.railway.internal`), not the public one (`proxy.rlwy.net`).

   Check that `ENABLE_SMS_TWILIO` and `ENABLE_EMAIL_RESEND` are `false`. Never put the Twilio values here.
3. Set the branch to `main` on both services, turn automatic deploys on, and turn on Wait for CI.
4. Generate a domain for `juniper-ui` and sign in. The label at the top says "Test data". If any order is listed, stop:
   the database was copied or shared, and Clear data would delete it.

## 3. Test in `staging`

Load the sample data, text as a customer and as the baker in the simulator, and use the order buttons.

## 4. Release to `production`

In each repository that changed, on GitHub: Actions, Promote to production, Run workflow. It checks that the commit is
on `main` and passed CI, then moves `deploy` to it, and Railway deploys it. If both changed, release `juniper` first and
wait for it to be online.

To roll back, run it again with an older commit, or redeploy an earlier deployment in Railway.

Until section 6 is done, Render and Streamlit Cloud also deploy from this repository's `deploy` branch, so a release
updates them too.

## 5. Move the live service

Render, Streamlit and Supabase stay as they are until this has run well for a while.

Prepare, at any time. Nothing changes for customers yet:

1. Set `ENABLE_TEST_TOOLS=false` on `juniper-api` in `production`, and use passwords nobody else has seen.
2. Generate a domain for `juniper-api` with port 8000.
3. Copy these from Render's Environment page to `juniper-api`: `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`,
   `TWILIO_PHONE_NUMBER`, `JUNIPER_BAKER_PHONE`, `ENABLE_EMAIL_RESEND`, `RESEND_API_KEY`, `EMAIL_FROM`. Then set
   `PUBLIC_BASE_URL=https://THAT-DOMAIN` with no slash at the end, and `ENABLE_SMS_TWILIO=true`.
4. `/healthz` on that domain should say `"sms":"twilio"`.

Move, in one sitting at a quiet time. A text that arrives between steps 1 and 2 stays in the old database only:

1. On your computer run `juniper copy-data`. Copy from Supabase's session pooler address to `DATABASE_PUBLIC_URL` of
   Railway's `production` Postgres. It shows the row counts, replaces what is in the Railway database, and checks every
   row before saving. It only reads from Supabase.
2. Straight away, change the Twilio Messaging Service's incoming webhook to
   `https://THAT-DOMAIN/webhooks/twilio/sms`, HTTP POST.
3. Text the number. The reply should come back, and the text should show in the Railway dashboard.

From here on do not use the Streamlit app: it shows the old database and can still text customers. Do not run
`copy-data` again either, because it would delete what has arrived since.

To go back, point the webhook at Render again. Orders taken on Railway in the meantime are not in Supabase.

## 6. Remove Streamlit, Render and Supabase

Once the dashboard has run in `production` for a while, delete `src/juniper/ui`, the `demo` extra, `.streamlit`,
`render.yaml` and `requirements.txt`, then close the old services.

These are only in Streamlit today, so decide on each one first: the Admin assistant chat, replying to a customer or
joining their chat, the calendar, the sent emails and the audit log. The baker can already do the first two by text.
