"""FastAPI app: the Twilio inbound SMS webhook, and the baker dashboard's API (juniper.web.dashboard).

Twilio posts each inbound text to POST /webhooks/twilio/sms as a form. The handler checks the
X-Twilio-Signature header, drops retries of a MessageSid it has already accepted, and answers
with empty TwiML straight away. The message then goes through router.handle_inbound, the same
path the simulator and `juniper chat` use, in a background task, and replies go out through the
SMS transport (the Twilio REST API when ENABLE_SMS_TWILIO=true). Agent turns can take longer than
Twilio's 15 second webhook timeout, which is why nothing is answered inline.

Run it with `juniper serve`.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, Request, Response
from sqlalchemy.exc import IntegrityError
from twilio.request_validator import RequestValidator

from juniper.config import Secrets, get_secrets
from juniper.models import InboundSms
from juniper.models.database import session_scope
from juniper.services import conversations, messaging, orders, router
from juniper.utils.phone import normalize_phone
from juniper.web.dashboard import add_dashboard

log = logging.getLogger("juniper.web")

WEBHOOK_PATH = "/webhooks/twilio/sms"
EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response/>'

# Keywords Twilio's default opt-out handling acts on. Twilio answers these itself and blocks texts to
# numbers that opted out, so Juniper records them for the baker but does not run an agent on them.
OPT_OUT_KEYWORDS = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE", "OPTOUT"}
OPT_IN_KEYWORDS = {"START", "UNSTOP"}
HELP_KEYWORDS = {"HELP", "INFO"}


def carrier_keyword(body: str) -> str | None:
    """The opt-out, opt-in or help keyword a whole message consists of, if any."""
    word = (body or "").strip().strip(".!").upper()
    if word in OPT_OUT_KEYWORDS | OPT_IN_KEYWORDS | HELP_KEYWORDS:
        return word
    return None


def process_inbound(phone: str, body: str) -> None:
    """Hand one inbound text to Juniper. Runs after the webhook has answered Twilio."""
    keyword = carrier_keyword(body)
    try:
        if keyword is None:
            router.handle_inbound(phone, body)
            return
        with session_scope() as session:
            conversations.record_inbound(session, phone, body)
            if keyword in OPT_OUT_KEYWORDS and phone != get_secrets().baker_phone:
                customer = orders.get_or_create_customer(session, phone)
                orders.alert_baker(
                    session,
                    f"{customer.name or phone} ({phone}) texted {keyword} and has opted out of texts from this number.",
                )
        log.info("Carrier keyword %s from %s left to Twilio", keyword, phone)
    except Exception:  # the request has already been answered; log and move on
        log.exception("Could not handle inbound SMS from %s", phone)


def _public_url(request: Request, base_url: str) -> str:
    """The URL Twilio signed: PUBLIC_BASE_URL plus the request path, or the URL as received."""
    if not base_url:
        return str(request.url)
    url = base_url + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    return url


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    messaging.close()  # a deploy stops this process: send the texts still waiting for an earlier one to arrive


def create_app(secrets: Secrets | None = None) -> FastAPI:
    secrets = secrets or get_secrets()
    if not secrets.twilio_auth_token:
        log.warning("TWILIO_AUTH_TOKEN is not set: every webhook request will be rejected")
    validator = RequestValidator(secrets.twilio_auth_token)
    app = FastAPI(title="Juniper", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {
            "status": "ok",
            "sms": "twilio" if secrets.twilio_sms_enabled else "simulator",
            "email": "resend" if secrets.resend_email_enabled else "outbox",
        }

    @app.post(WEBHOOK_PATH)
    async def twilio_sms(request: Request, background: BackgroundTasks) -> Response:
        form = await request.form()
        params = {key: str(value) for key, value in form.items()}
        signature = request.headers.get("X-Twilio-Signature", "")
        url = _public_url(request, secrets.public_base_url)
        if not secrets.twilio_auth_token or not validator.validate(url, params, signature):
            log.warning("Rejected webhook request with a bad or missing signature (checked against %s)", url)
            return Response("Invalid signature", status_code=403, media_type="text/plain")

        sid = params.get("MessageSid") or params.get("SmsSid") or ""
        phone = normalize_phone(params.get("From", ""))
        body = params.get("Body", "")
        to = params.get("To", "")
        if secrets.twilio_phone_number and to and normalize_phone(to) != secrets.twilio_phone_number:
            log.warning("Inbound SMS %s was sent to %s, not TWILIO_PHONE_NUMBER", sid, to)

        if sid:
            try:
                with session_scope() as session:
                    session.add(InboundSms(message_sid=sid, from_phone=phone))
            except IntegrityError:
                log.info("Ignoring repeated delivery of SMS %s", sid)
                return Response(EMPTY_TWIML, media_type="application/xml")

        background.add_task(process_inbound, phone, body)
        return Response(EMPTY_TWIML, media_type="application/xml")

    if secrets.dashboard_enabled:
        add_dashboard(app, secrets)
    return app
