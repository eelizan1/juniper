# Real SMS with Twilio

Juniper runs with simulated texts by default. Setting `ENABLE_SMS_TWILIO=true` sends replies through
the Twilio REST API, and `juniper serve` starts a small web server that receives texts from Twilio.

## How it fits together

```
Customer or baker phone
        |  text
        v
Twilio number --POST--> /webhooks/twilio/sms   (juniper serve, FastAPI)
                              |  1. check X-Twilio-Signature (403 if invalid)
                              |  2. skip a MessageSid already accepted
                              |  3. answer empty TwiML at once
                              v
                     router.handle_inbound     (same path as the simulator and juniper chat)
                              |
                              v
                     conversations.send_text --> TwilioSmsTransport --> Twilio REST API --> phone
```

- The baker is still recognised by `JUNIPER_BAKER_PHONE`. Twilio sends numbers in E.164 form
  (`+1` and ten digits for US numbers) and Juniper normalizes every number the same way.
- Agent turns can take longer than Twilio's 15 second webhook timeout, so the webhook answers
  straight away and the reply goes out separately through the REST API.
- If Twilio refuses a message (for example because the recipient opted out) the error is logged
  with its Twilio error code. The conversation carries on and the message stays in the database.
- Carriers can deliver texts sent close together in the wrong order. So a text to a phone that was texted in the
  last minute waits until Twilio reports the earlier one delivered (or failed), for at most a minute.
- Replies longer than 1600 characters (Twilio's limit for one message) are split at word breaks.
  Shorter replies are sent whole and Twilio joins the segments on the phone.

## 1. Twilio account

1. Sign up at twilio.com and verify your email and phone.
2. Upgrade from the trial by adding billing. A trial account can only text numbers you have verified
   in the console, and every message starts with a trial notice, so it is only good for a first test.
3. From the console home page note the Account SID and Auth Token. Keep the token secret.

## 2. Buy a number

In the console go to Phone Numbers, Manage, Buy a number. Pick a US local number with SMS
capability, ideally in the bakery's area code.

## 3. A2P 10DLC registration (US local numbers)

US carriers block or filter texts from local (10 digit) numbers that are not registered for A2P 10DLC.
Register before going live. In the console go to Messaging, Regulatory Compliance (or Trust Hub):

1. Create a brand. A small home bakery without an EIN fits the Sole Proprietor brand type: it needs
   the owner's name, address, email and a mobile number that receives a verification text. Sole
   Proprietor brands are limited to one campaign and one number, and to modest daily volumes,
   which is plenty for a home bakery. With an EIN, a Low Volume Standard brand is the alternative.
2. Create a campaign (use case: customer care or mixed). Describe the messages honestly, for example
   "Order confirmations, pickup reminders and answers to customer questions for a home bakery.
   Customers text us first." Include sample messages and explain how customers opt in (they text the
   number first) and opt out (reply STOP).
3. Create a Messaging Service and add the number to it, then attach the campaign to that service.

Brand and campaign vetting usually takes from a few days to a few weeks, and there are one-time and
monthly registration fees. Check Twilio's current pricing. A verified toll-free number is the other
route if 10DLC is not a fit.

## 4. Environment variables

Set these in `.env` locally or in the hosting provider's settings. Never commit them.

| Variable | Value |
| --- | --- |
| `ENABLE_SMS_TWILIO` | `true` (`false` or blank keeps the simulator; also accepts 1, 0, yes, no) |
| `TWILIO_ACCOUNT_SID` | Account SID from the console |
| `TWILIO_AUTH_TOKEN` | Auth Token from the console; also used to check webhook signatures |
| `TWILIO_PHONE_NUMBER` | The number you bought, in E.164 form (`+1` and ten digits) |
| `PUBLIC_BASE_URL` | The public URL Twilio calls, with no trailing slash, for example the ngrok or Render URL |
| `JUNIPER_BAKER_PHONE` | The baker's personal number, as before |

`PUBLIC_BASE_URL` matters because Twilio signs the exact URL it calls. Behind ngrok or a hosting
proxy the app sees a different URL (often `http://` and an internal host), and without this setting
every request would fail the signature check with a 403.

Install the extra that brings in Twilio, FastAPI and Uvicorn:

```bash
pip install -e ".[twilio]"
```

## 5. Local testing with ngrok

1. Start Juniper's web server (port 8000 by default):

   ```bash
   juniper serve
   ```

2. In another terminal, expose it:

   ```bash
   ngrok http 8000
   ```

3. Copy the https forwarding URL ngrok prints, set `PUBLIC_BASE_URL` to it in `.env`, and restart
   `juniper serve`. The free ngrok URL changes on every start, so repeat this step and the next one
   each time.
4. In the Twilio console open the number (Phone Numbers, Manage, Active numbers). Under Messaging
   Configuration, set "A message comes in" to Webhook, `https://<your-ngrok-host>/webhooks/twilio/sms`,
   HTTP POST, and save. If the number belongs to a Messaging Service, set the same URL in the
   service's Integration settings instead (or choose "Defer to sender's webhook" there).
5. Text the number from your phone. `juniper -v serve` logs each request, each agent tool call and
   the Twilio message SID of every reply. `GET /healthz` reports whether texts go to Twilio or the simulator.

To try the baker side, set `JUNIPER_BAKER_PHONE` to your own number and text from it.

## 6. Hosted deployment

Any host that runs a Python web process works. On Render, for example:

1. Create a Web Service from the repository.
2. Build command: `pip install -e ".[twilio,postgres]"`.
3. Start command: `juniper serve --port $PORT`.
4. Add the environment variables above, with `PUBLIC_BASE_URL` set to the service URL
   (for example `https://juniper.onrender.com`), plus `ANTHROPIC_API_KEY` and a Postgres
   `DATABASE_URL` (a hosted service's disk is usually not kept between deploys, so SQLite will lose data).
5. Point the number's (or Messaging Service's) incoming webhook at
   `https://<service-host>/webhooks/twilio/sms`, HTTP POST.

Free hosting tiers often sleep when idle. The first text after a sleep may take longer, but the
webhook answers Twilio as soon as the app is awake and dedupes Twilio's retries by MessageSid.

## Opt-out and help keywords

Twilio answers STOP, HELP and START itself and blocks texts to numbers that opted out, so Juniper never
replies to those words. It records them in the conversation, and for opt-outs it texts the baker so she
knows. The words are set in the Messaging Service under Opt-Out Management, and the lists in
`src/juniper/services/keywords.py` must match them:

- Opt-out: stop, quit, optout, unsubscribe, stopall, revoke, end
- Opt-in: start, unstop
- Help: help, info

"cancel" and "yes" are left out in Twilio on purpose. "yes" confirms orders. When a whole text is "cancel",
Juniper asks whether the customer wants to cancel an order or stop getting texts. ORDER goes on to
cancelling the order, and STOP is Twilio's opt-out. A customer who asks to stop texts in other words
("stop texting me") is told to reply STOP, because only Twilio can record the opt-out. Put "cancel" in
Twilio's list only together with adding it to `OPT_OUT`.

"end" opts a phone out, so the baker ends a handoff with "end handshake".

In the simulator Twilio is not involved, so Juniper shows copies of Twilio's replies from
`business.twilio_replies` in `config.yaml`. It does not block later texts after STOP the way Twilio does.

The reply to a new customer's first text ends with the notice from the A2P campaign registration
("Msg frequency varies. Msg & data rates may apply. Reply STOP to opt out, HELP for help."),
set as `business.sms_opt_in_notice` in `config.yaml`. Later replies leave it out.

## Going back to the simulator

Set `ENABLE_SMS_TWILIO=false` (or leave it blank). The Streamlit demo and `juniper chat` work as before,
and the test suite always uses the simulator whatever `.env` says.
