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
from uuid import UUID

from fastapi import BackgroundTasks, FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from twilio.request_validator import RequestValidator

from juniper.config import Secrets, get_secrets
from juniper.models import InboundSms
from juniper.models.database import session_scope
from juniper.services import activity, keywords, messaging, monitor, router
from juniper.utils.phone import normalize_phone
from juniper.web.dashboard import add_dashboard

log = logging.getLogger("juniper.web")

WEBHOOK_PATH = "/webhooks/twilio/sms"
EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response/>'


def process_inbound(phone: str, body: str, turn_id: UUID | None = None) -> None:
    """Hand one inbound text to Juniper. Runs after the webhook has answered Twilio."""
    keyword = keywords.carrier_keyword(body)
    try:
        if keyword is None:
            router.handle_inbound(phone, body, turn_id)
            return
        with activity.turn(phone, body, turn_id) as trace, session_scope() as session:
            keywords.record(session, phone, body, keyword)
            trace.note = "Twilio answers this word itself."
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
    watcher = monitor.Monitor()
    watcher.start()
    yield
    messaging.close()  # a deploy stops this process: send the texts still waiting for an earlier one to arrive
    watcher.stop()


def create_app(secrets: Secrets | None = None) -> FastAPI:
    secrets = secrets or get_secrets()
    if not secrets.twilio_auth_token:
        log.warning("TWILIO_AUTH_TOKEN is not set: every webhook request will be rejected")
    validator = RequestValidator(secrets.twilio_auth_token)
    app = FastAPI(title="Juniper", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)

    @app.get("/healthz")
    def healthz(response: Response) -> dict[str, str]:
        """For Railway's deploys and the outside uptime check: no text can be answered without the database."""
        try:
            with session_scope() as session:
                session.execute(select(1))
        except Exception:
            log.exception("The health check could not reach the database")
            response.status_code = 503
            return {"status": "database unavailable"}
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

        turn_id = None
        if sid:
            try:
                # Stored before Twilio is answered, so a text is known about even if the server stops right after.
                with session_scope() as session:
                    session.add(InboundSms(message_sid=sid, from_phone=phone))
                    session.flush()
                    turn_id = activity.start(session, phone, body)
            except IntegrityError:
                log.info("Ignoring repeated delivery of SMS %s", sid)
                return Response(EMPTY_TWIML, media_type="application/xml")

        background.add_task(process_inbound, phone, body, turn_id)
        return Response(EMPTY_TWIML, media_type="application/xml")

    @app.exception_handler(Exception)
    async def server_error(request: Request, exc: Exception) -> JSONResponse:
        """A bug or a database problem. FastAPI logs it; this also puts it where someone will see it."""
        what = f"{request.method} {request.url.path}"
        await run_in_threadpool(
            activity.record_problem, "server", f"The server failed on {what}.", detail=activity.describe(exc)
        )
        return JSONResponse({"error": "server_error"}, status_code=500, headers={"Cache-Control": "no-store"})

    if secrets.dashboard_enabled:
        add_dashboard(app, secrets)
    return app
