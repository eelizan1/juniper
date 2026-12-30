"""Watches over the texts in the background while `juniper serve` runs.

Every few seconds it stores what Twilio did with the texts sent, asks Twilio whether they arrived, looks for
incoming texts that nobody answered, and emails new problems (see juniper.services.activity).
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta

from sqlalchemy import select, update

from juniper.config import get_secrets, get_settings
from juniper.models import Problem, TextDelivery, Turn
from juniper.models.database import session_scope
from juniper.services import activity, messaging
from juniper.utils import clock

log = logging.getLogger("juniper.monitor")

INTERVAL_SECONDS = 15
UNANSWERED_AFTER = timedelta(minutes=3)
# A text still waiting at Twilio after this long is reported. Its status is asked for often until then, and
# every so often for a day after, because a phone that was off can take hours to be given up on.
SLOW_AFTER = timedelta(minutes=15)
STOP_CHECKING_AFTER = timedelta(hours=24)
CHECK_SOON = timedelta(seconds=30)
CHECK_LATER = timedelta(minutes=15)
NOT_SENT_YET = {"accepted", "scheduled", "queued", "sending"}
# After an email about one kind of problem, more of that kind wait this long and then go out together.
EMAIL_GAP = timedelta(minutes=30)
EMAIL_WITHIN = timedelta(hours=24)
EMAIL_RETRY_SECONDS = 300


class Monitor:
    def __init__(self) -> None:
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name="monitor", daemon=True)
        self._email_after = 0.0  # time.monotonic() before which a failed alert email is not tried again

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._thread.join(timeout=10)
        self._try(self.store_outcomes)

    def _run(self) -> None:
        while not self._stopping.wait(INTERVAL_SECONDS):
            self.check()

    def check(self) -> None:
        """One round. Each step runs even if the one before it failed."""
        for step in (self.store_outcomes, self.check_deliveries, self.find_unanswered, self.send_alerts):
            self._try(step)

    def _try(self, step) -> None:
        try:
            step()
        except Exception:
            log.exception("Monitor step %s failed", step.__name__)

    def store_outcomes(self) -> None:
        """Move what the Twilio transport noted in memory into the database."""
        taken = []
        while messaging.outcomes:
            taken.append(messaging.outcomes.popleft())
        if not taken:
            return
        now = clock.now()
        try:
            with session_scope() as session:
                for o in taken:
                    session.add(
                        TextDelivery(
                            message_id=o.message_id,
                            phone=o.phone,
                            sid=o.sid,
                            status="sent" if o.sid else "refused",
                            error=o.error,
                            next_check_at=now if o.sid else None,
                        )
                    )
                    if not o.sid:
                        _undelivered(session, o.phone, o.error)
        except Exception:
            messaging.outcomes.extendleft(reversed(taken))  # try again next round
            raise

    def check_deliveries(self) -> None:
        transport = messaging.sms()
        if not isinstance(transport, messaging.TwilioSmsTransport):
            return
        with session_scope() as session:
            due = session.execute(
                select(TextDelivery.id, TextDelivery.sid)
                .where(TextDelivery.next_check_at <= clock.now())
                .order_by(TextDelivery.next_check_at)
                .limit(50)
            ).all()
        for row_id, sid in due:
            try:
                status, error = transport.status(sid)
            except Exception as exc:
                log.warning("Could not check SMS %s: %s", sid, exc)
                status, error = None, None
            with session_scope() as session:
                row = session.get(TextDelivery, row_id)
                if row:
                    self._update_delivery(session, row, status, error)

    def _update_delivery(self, session, row: TextDelivery, status: str | None, error: str | None) -> None:
        now = clock.now()
        age = now - row.created_at
        was_slow = row.error is not None
        row.status = status or row.status
        if status in messaging.FINISHED_STATUSES:
            row.next_check_at, row.error = None, error
            if status in messaging.FAILED_STATUSES:
                _undelivered(session, row.phone, error)
            return
        if status in NOT_SENT_YET and age >= SLOW_AFTER and not was_slow:
            row.error = "still waiting at Twilio after 15 minutes"
            _undelivered(session, row.phone, row.error)
        elif status == "sent":
            row.error = None  # with the carrier; not every carrier says when it arrives
        wait = CHECK_SOON if age < SLOW_AFTER else CHECK_LATER
        row.next_check_at = now + wait if age < STOP_CHECKING_AFTER else None

    def find_unanswered(self) -> None:
        """Texts that arrived and were never finished, for example because the server stopped halfway."""
        with session_scope() as session:
            late = session.scalars(
                select(Turn).where(Turn.status == "received", Turn.received_at <= clock.now() - UNANSWERED_AFTER)
            ).all()
            for row in late:
                row.status = "unanswered"
                row.note = "Juniper started on it but had not finished after 3 minutes. The server may have restarted."
                activity.add_problem(
                    session,
                    "unanswered",
                    f"A text from {activity.who(row.phone)} had no reply after 3 minutes.",
                    phone=row.phone,
                    detail=row.note,
                )

    def send_alerts(self) -> None:
        secrets = get_secrets()
        to = secrets.alert_email or get_settings().baker_email
        if not secrets.resend_email_enabled or not to or time.monotonic() < self._email_after:
            return
        now = clock.now()
        problems = self._claim(now)
        if not problems:
            return
        first = problems[0].summary
        subject = first if len(problems) == 1 else f"{len(problems)} problems with Juniper's texts"
        try:
            messaging.email().deliver(to, f"Juniper alert: {subject}", _alert_body(problems))
        except Exception as exc:
            self._email_after = time.monotonic() + EMAIL_RETRY_SECONDS
            with session_scope() as session:
                ids = [p.id for p in problems]
                session.execute(update(Problem).where(Problem.id.in_(ids)).values(emailed_at=None))
            activity.record_problem("email", "An alert email could not be sent.", detail=activity.describe(exc))

    def _claim(self, now: datetime) -> list[Problem]:
        """Take the problems to email now. Marked first, so two servers never both send one during a deploy."""
        with session_scope() as session:
            recent = set(session.scalars(select(Problem.kind).where(Problem.emailed_at > now - EMAIL_GAP)))
            waiting = session.scalars(
                select(Problem)
                .where(Problem.emailed_at.is_(None), Problem.last_at >= now - EMAIL_WITHIN)
                .order_by(Problem.first_at)
            ).all()
            claimed = []
            for p in waiting:
                if p.kind in recent:
                    continue
                mine = update(Problem).where(Problem.id == p.id, Problem.emailed_at.is_(None)).values(emailed_at=now)
                if session.execute(mine).rowcount:
                    claimed.append(p)
            return claimed


def _undelivered(session, phone: str, error: str | None) -> None:
    activity.add_problem(
        session, "delivery", f"A text to {activity.who(phone)} was not delivered.", phone=phone, detail=error
    )


def _alert_body(problems: list[Problem]) -> str:
    settings = get_settings()
    lines = []
    for p in problems:
        when = p.last_at.astimezone(settings.timezone).strftime("%a %b %-d, %-I:%M %p")
        times = f" ({p.count} times)" if p.count > 1 else ""
        lines.append(f"{when}: {p.summary}{times}\n{p.detail or ''}".rstrip())
    return "\n\n".join([*lines, "Open the Activity page in the dashboard to see what happened."])
