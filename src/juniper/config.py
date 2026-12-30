"""Load business configuration (config.yaml) and secrets (environment variables)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from datetime import date, time
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from juniper.utils.phone import normalize_phone

try:  # Optional: load a local .env file during development.
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

# Repository root (src/juniper/config.py -> repo). Set JUNIPER_CONFIG to load config.yaml from elsewhere.
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = ROOT / "config.yaml"

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


@dataclass(frozen=True)
class MenuItem:
    key: str
    name: str
    price: Decimal
    active: bool = True
    description: str = ""
    variants: tuple[str, ...] = ()
    # Last pickup day for a limited-time item. None means no end date.
    available_until: date | None = None

    def available_on(self, day: date) -> bool:
        return self.available_until is None or day <= self.available_until


@dataclass(frozen=True)
class PickupWindow:
    key: str
    start: time
    end: time
    label: str


@dataclass(frozen=True)
class Settings:
    business_name: str
    timezone: ZoneInfo
    greeting: str
    pickup_location_note: str
    payment_instructions: str
    menu: dict[str, MenuItem]
    windows: dict[str, PickupWindow]
    schedule: dict[int, str]  # weekday number (Monday=0) -> window key
    order_cutoff_hours: int
    same_day_orders: bool
    weekly_loaf_limit: int | None
    max_items_per_order: int | None
    payment_methods: tuple[str, ...]
    allow_customizations: bool
    confirmation_channels: tuple[str, ...] = field(default=("text", "email"))
    # How each payment method is written in texts, for example venmo -> "Venmo (@handle)".
    payment_method_labels: dict[str, str] = field(default_factory=dict)
    # Where order emails for the baker go. Blank turns them off.
    baker_email: str = ""
    # The baker's first name: it signs her replies to customers and is how Juniper refers to her.
    baker_name: str = ""
    # Juniper's texting number and the baker's number, shown in the web app's sidebar (E.164).
    juniper_phone: str = ""
    baker_display_phone: str = ""
    # The web dashboard's address. The baker assistant texts it when she asks. Never given to customers.
    dashboard_url: str = ""
    # Fixed reply when a customer's text is not about bread or orders.
    off_topic_reply: str = ""
    # Added once, to the end of the first reply a new customer gets.
    sms_opt_in_notice: str = ""
    # Twilio's own replies to STOP, START and HELP, shown in the simulator only.
    twilio_replies: dict[str, str] = field(default_factory=dict)
    templates: dict[str, str] = field(default_factory=dict)
    # One-off days with no pickup (holidays, time off), with an optional note such as "Christmas".
    closed_dates: dict[date, str] = field(default_factory=dict)
    # The usual pickup place. Customers may request another one, which the baker approves or declines.
    pickup_location_name: str = ""
    pickup_location_address: str = ""
    # A customer order with more loaves than this waits for the baker's approval. None turns it off.
    approval_loaf_threshold: int | None = None

    @property
    def pickup_location(self) -> str:
        """The usual pickup place as one line, for example 'Ace Pickleball Club, 1425 Market Blvd ...'."""
        return ", ".join(x for x in (self.pickup_location_name, self.pickup_location_address) if x)

    @property
    def customer_email_required(self) -> bool:
        """New customers are asked for an email only when they get confirmations by email."""
        return "email" in self.confirmation_channels

    @property
    def baker_label(self) -> str:
        """How customers hear about the baker: her name, or "the baker" when none is set."""
        return self.baker_name or "the baker"

    def payment_label(self, method: str) -> str:
        return self.payment_method_labels.get(method, method)

    def payment_line(self, method: str | None) -> str:
        """The payment sentence for a text: only the chosen method when there is one."""
        if method:
            return f"Pay at pickup by {self.payment_label(method)}."
        return self.payment_instructions

    def active_menu(self, day: date) -> list[MenuItem]:
        """Items on the menu for a pickup on this day. Limited-time items drop off after their last day."""
        return [m for m in self.menu.values() if m.active and m.available_on(day)]


@dataclass(frozen=True)
class Availability:
    """When customers can pick up: the part of Settings the baker can change from the assistant.

    config.yaml holds the defaults. The live values are stored in the database (see
    juniper.services.availability) so a change survives a redeploy.
    """

    windows: dict[str, PickupWindow]
    schedule: dict[int, str]  # weekday number (Monday=0) -> window key
    order_cutoff_hours: int
    closed_dates: dict[date, str] = field(default_factory=dict)

    @classmethod
    def from_settings(cls, settings: Settings) -> Availability:
        return cls(
            windows=dict(settings.windows),
            schedule=dict(settings.schedule),
            order_cutoff_hours=settings.order_cutoff_hours,
            closed_dates=dict(settings.closed_dates),
        )


DEFAULT_EMAIL_FROM = "Juniper Sourdough <onboarding@resend.dev>"


@dataclass(frozen=True)
class Secrets:
    baker_phone: str
    app_password: str
    database_url: str
    model: str
    effort: str
    # Real SMS through Twilio. Off by default: texts stay in the simulator.
    twilio_sms_enabled: bool = False
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_phone_number: str = ""
    # Public URL the webhook is reached at (for example an ngrok or Render URL), used to check
    # Twilio's request signature when the app runs behind a proxy. Blank means the request URL.
    public_base_url: str = ""
    # Real email through Resend. Off by default: emails stay in the outbox table.
    resend_email_enabled: bool = False
    resend_api_key: str = ""
    # Sender address. Resend's test sender works without a domain, but only delivers to the
    # email address the Resend account was created with.
    email_from: str = DEFAULT_EMAIL_FROM
    # Where alerts about failures go. Blank means baker_email in config.yaml.
    alert_email: str = ""
    # The /api routes for the React dashboard. On for local SQLite, off on a hosted database unless asked for.
    dashboard_enabled: bool = False
    # The dashboard's text simulator, sample data and clear data buttons. Same defaults.
    test_tools_enabled: bool = False
    # The clear data button on its own, which also works with real texting on. For testing before real orders.
    clear_data_enabled: bool = False

    @property
    def test_tools_allowed(self) -> bool:
        """Never next to real texting: they would text real people and could delete real orders."""
        return self.test_tools_enabled and not self.twilio_sms_enabled

    @property
    def clear_data_allowed(self) -> bool:
        return self.test_tools_allowed or self.clear_data_enabled

    @property
    def hosted(self) -> bool:
        """True when the app runs on a shared database (Postgres), as a hosted demo does, not a local SQLite file."""
        return not self.database_url.startswith("sqlite")

    def app_password_problem(self) -> str | None:
        """Why the demo password is not safe to put on the internet, or None. Only checked when hosted."""
        if not self.hosted:
            return None
        if self.app_password == DEFAULT_APP_PASSWORD:
            return "JUNIPER_APP_PASSWORD is not set, so the demo would use the default password."
        if len(self.app_password) < MIN_HOSTED_PASSWORD_LENGTH:
            return f"JUNIPER_APP_PASSWORD must be at least {MIN_HOSTED_PASSWORD_LENGTH} characters on a hosted demo."
        return None


DEFAULT_APP_PASSWORD = "juniper"
DEFAULT_SMS_OPT_IN_NOTICE = "Msg frequency varies. Msg & data rates may apply. Reply STOP to opt out, HELP for help."
DEFAULT_OFF_TOPIC_REPLY = "Sorry, I can only help with bread orders here."
MIN_HOSTED_PASSWORD_LENGTH = 10

TRUE_VALUES = ("true", "1", "yes", "on")
FALSE_VALUES = ("false", "0", "no", "off")


def _parse_time(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def load_settings(path: str | Path | None = None) -> Settings:
    path = Path(path or os.environ.get("JUNIPER_CONFIG", DEFAULT_CONFIG_PATH))
    raw = yaml.safe_load(path.read_text())

    business = raw["business"]
    menu = {
        m["key"]: MenuItem(
            key=m["key"],
            name=m["name"],
            price=Decimal(str(m["price"])),
            active=bool(m.get("active", True)),
            description=m.get("description", ""),
            variants=tuple(m.get("variants") or ()),
            available_until=_optional_date(m.get("available_until")),
        )
        for m in raw["menu"]
    }
    windows = {
        key: PickupWindow(key=key, start=_parse_time(w["start"]), end=_parse_time(w["end"]), label=w["label"])
        for key, w in raw["pickup_windows"].items()
    }
    schedule = {}
    for day, window_key in raw["pickup_schedule"].items():
        if window_key not in windows:
            raise ValueError(f"pickup_schedule.{day} refers to unknown window {window_key!r}")
        schedule[WEEKDAYS.index(day.lower())] = window_key

    orders = raw["orders"]
    location = business.get("pickup_location") or {}
    numbers = business.get("phone_numbers") or {}
    if isinstance(location, str):  # a single line is fine too
        location = {"address": location}
    return Settings(
        business_name=business["name"],
        timezone=ZoneInfo(business.get("timezone", "America/New_York")),
        greeting=business.get("greeting", ""),
        pickup_location_note=business.get("pickup_location_note", ""),
        payment_instructions=business.get("payment_instructions", ""),
        menu=menu,
        windows=windows,
        schedule=schedule,
        order_cutoff_hours=int(orders.get("order_cutoff_hours", 48)),
        same_day_orders=bool(orders.get("same_day_orders", False)),
        weekly_loaf_limit=orders.get("weekly_loaf_limit"),
        max_items_per_order=orders.get("max_items_per_order"),
        approval_loaf_threshold=_optional_int(orders.get("approval_loaf_threshold")),
        payment_methods=tuple(orders.get("payment_methods", ["cash"])),
        payment_method_labels={str(k): str(v) for k, v in (orders.get("payment_method_labels") or {}).items()},
        allow_customizations=bool(orders.get("allow_customizations", True)),
        confirmation_channels=tuple(orders.get("confirmation_channels", ["text", "email"])),
        baker_email=str(business.get("baker_email") or "").strip(),
        baker_name=str(business.get("baker_name") or "").strip(),
        juniper_phone=_display_phone(numbers.get("juniper")),
        baker_display_phone=_display_phone(numbers.get("baker")),
        dashboard_url=str(business.get("dashboard_url") or "").strip(),
        sms_opt_in_notice=str(business.get("sms_opt_in_notice") or DEFAULT_SMS_OPT_IN_NOTICE).strip(),
        twilio_replies={k: str(v).strip() for k, v in (business.get("twilio_replies") or {}).items()},
        off_topic_reply=" ".join(str(business.get("off_topic_reply") or DEFAULT_OFF_TOPIC_REPLY).split()),
        templates={k: str(v).strip() for k, v in (raw.get("messages") or {}).items()},
        closed_dates=_parse_closed_dates(raw.get("closed_dates")),
        pickup_location_name=str(location.get("name") or "").strip(),
        pickup_location_address=" ".join(str(location.get("address") or "").split()),
    )


def _optional_int(value) -> int | None:
    """A whole number from config.yaml, or None when it is blank or null."""
    if value is None or str(value).strip() == "":
        return None
    return int(value)


def _optional_date(value) -> date | None:
    """A YYYY-MM-DD date from config.yaml, or None when it is blank or null."""
    if value is None or str(value).strip() == "":
        return None
    return value if isinstance(value, date) else date.fromisoformat(str(value).strip())


def _display_phone(value) -> str:
    """A phone number from config.yaml in E.164, or blank when none is set."""
    value = str(value or "").strip()
    return normalize_phone(value) if value else ""


def _parse_closed_dates(entries) -> dict[date, str]:
    """closed_dates entries: a date, or a mapping with date and an optional note."""
    found: dict[date, str] = {}
    for entry in entries or []:
        if isinstance(entry, dict):
            value, note = entry.get("date"), str(entry.get("note") or "")
        else:
            value, note = entry, ""
        day = value if isinstance(value, date) else date.fromisoformat(str(value))
        found[day] = note
    return found


def _env(name: str, default: str) -> str:
    """An environment variable, treating a blank value (as in .env.example) as unset."""
    return os.environ.get(name, "").strip() or default


def _env_flag(name: str, default: bool = False) -> bool:
    """A true/false environment variable (true, false, 1, 0, yes, no, on, off; any case). Blank means default."""
    value = _env(name, "").lower()
    if not value:
        return default
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    raise ValueError(f"{name} must be true or false, not {value!r}")


def load_secrets() -> Secrets:
    twilio_number = _env("TWILIO_PHONE_NUMBER", "")
    database_url = _env("DATABASE_URL", f"sqlite:///{ROOT / 'juniper.db'}")
    local = database_url.startswith("sqlite")
    return Secrets(
        baker_phone=normalize_phone(_env("JUNIPER_BAKER_PHONE", "+15550000001")),
        app_password=_env("JUNIPER_APP_PASSWORD", DEFAULT_APP_PASSWORD),
        database_url=database_url,
        model=_env("JUNIPER_MODEL", "claude-sonnet-5-5"),
        effort=_env("JUNIPER_EFFORT", "medium"),
        twilio_sms_enabled=_env_flag("ENABLE_SMS_TWILIO"),
        twilio_account_sid=_env("TWILIO_ACCOUNT_SID", ""),
        twilio_auth_token=_env("TWILIO_AUTH_TOKEN", ""),
        twilio_phone_number=normalize_phone(twilio_number) if twilio_number else "",
        public_base_url=_env("PUBLIC_BASE_URL", "").rstrip("/"),
        resend_email_enabled=_env_flag("ENABLE_EMAIL_RESEND"),
        resend_api_key=_env("RESEND_API_KEY", ""),
        email_from=_env("EMAIL_FROM", DEFAULT_EMAIL_FROM),
        alert_email=_env("JUNIPER_ALERT_EMAIL", ""),
        dashboard_enabled=_env_flag("ENABLE_DASHBOARD_API", default=local),
        test_tools_enabled=_env_flag("ENABLE_TEST_TOOLS", default=local),
        clear_data_enabled=_env_flag("ENABLE_CLEAR_DATA"),
    )


@lru_cache(maxsize=1)
def base_settings() -> Settings:
    """Settings exactly as config.yaml has them."""
    return load_settings()


# Settings with the live availability from the database laid over config.yaml. Set by
# juniper.services.availability.refresh at the start of each turn; None means config.yaml as is.
_live_settings: Settings | None = None


def use_availability(availability: Availability | None) -> None:
    """Make get_settings() return these pickup hours, closed dates and notice period (None: config.yaml's)."""
    global _live_settings
    if availability is None:
        _live_settings = None
        return
    _live_settings = replace(
        base_settings(),
        windows=dict(availability.windows),
        schedule=dict(availability.schedule),
        order_cutoff_hours=availability.order_cutoff_hours,
        closed_dates=dict(availability.closed_dates),
    )


def get_settings() -> Settings:
    return _live_settings or base_settings()


@lru_cache(maxsize=1)
def get_secrets() -> Secrets:
    return load_secrets()
