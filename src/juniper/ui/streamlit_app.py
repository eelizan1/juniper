"""Juniper demo UI: the baker's Admin assistant chat, a text-message simulator and the baker's views.

A thin client over the juniper package. Run with: juniper demo
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from datetime import date, timedelta

import pandas as pd
import streamlit as st
from sqlalchemy import func, select

from juniper.config import get_secrets, get_settings
from juniper.models import (
    AuditLog,
    AvailabilitySetting,
    Conversation,
    ConversationRole,
    Customer,
    Direction,
    EmailOutbox,
    Message,
    OrderSource,
    OrderStatus,
    PaymentStatus,
)
from juniper.models.database import reset_database, session_scope
from juniper.services import availability, conversations, orders, router, rules
from juniper.services import handoff as handoffs
from juniper.services.rules import RuleError
from juniper.utils import clock, formatting
from juniper.utils.phone import format_phone, normalize_phone

secrets = get_secrets()
with session_scope() as _s:
    availability.refresh(_s)  # pickup hours the baker set through the assistant
settings = get_settings()

st.set_page_config(page_title="Juniper", layout="wide")

# ---------------------------------------------------------------- password gate

password_problem = secrets.app_password_problem()
if password_problem:
    st.title(settings.business_name)
    st.error(f"{password_problem} Set it in the app's secrets, then reboot the app.")
    st.stop()

# A reload starts a new Streamlit session, which forgets st.session_state. To stay signed in across
# reloads, a successful login also sets a browser cookie holding an expiry time and an HMAC of it keyed
# by the demo password. Changing JUNIPER_APP_PASSWORD signs everyone out.
#
# The cookie is read and written in the browser by a small component, not through st.context.cookies:
# Streamlit Community Cloud's proxy drops custom cookies before they reach the app, so the server never
# sees them there.
AUTH_COOKIE = "juniper_auth"
AUTH_DAYS = 7

AUTH_COOKIE_JS = """
export default function ({ data, setStateValue }) {
    if (!data) return;
    if (data.write) {
        const secure = window.location.protocol === "https:" ? "; Secure" : "";
        document.cookie = `${data.name}=${data.write.value}; Max-Age=${data.write.max_age}; Path=/; SameSite=Strict${secure}`;
    }
    if (data.read) {
        const entry = document.cookie.split("; ").find((c) => c.startsWith(`${data.name}=`));
        setStateValue("token", entry ? entry.slice(data.name.length + 1) : "");
    }
}
"""

_auth_cookie = st.components.v2.component("juniper_auth_cookie", js=AUTH_COOKIE_JS)

# The cookie component has nothing to show, so its slot is hidden to keep it from adding a gap.
st.html("<style>.st-key-auth_cookie_reader, .st-key-auth_cookie_writer { display: none; }</style>")


def _auth_signature(expires: int) -> str:
    return hmac.new(secrets.app_password.encode(), f"juniper-login:{expires}".encode(), hashlib.sha256).hexdigest()


def _auth_token() -> str:
    expires = int(time.time()) + AUTH_DAYS * 86400
    return f"{expires}.{_auth_signature(expires)}"


def _auth_token_valid(token: str | None) -> bool:
    try:
        expires_text, signature = (token or "").split(".", 1)
        expires = int(expires_text)
    except ValueError:
        return False
    return expires > time.time() and hmac.compare_digest(signature, _auth_signature(expires))


def _set_auth_cookie(value: str, max_age: int) -> None:
    _auth_cookie(key="auth_cookie_writer", data={"name": AUTH_COOKIE, "write": {"value": value, "max_age": max_age}})


# Until the first full run of a session has finished (after typing the password or after a reload with the
# login cookie), the main area shows only a spinner: the CSS hides the tabs and headers next to it while the
# sidebar stays usable. The overlay has no background of its own, so it shows the app's background in
# light and dark themes. It is removed at the very end of the script, once every tab has loaded.
LOADING_OVERLAY = """
<style>
[data-testid="stMain"]:has(.juniper-loading)
    [data-testid="stMainBlockContainer"] > [data-testid="stVerticalBlock"] > :not(:has(.juniper-loading)) {
    display: none;
}
.juniper-loading {
    min-height: 70vh;
    display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 1rem;
    font-size: 1.1rem;
}
.juniper-loading-ring {
    width: 48px; height: 48px; border-radius: 50%;
    border: 4px solid rgba(128, 128, 128, 0.25); border-top-color: #ff4b4b;
    animation: juniper-spin 0.8s linear infinite;
}
@keyframes juniper-spin { to { transform: rotate(360deg); } }
</style>
<div class="juniper-loading"><div class="juniper-loading-ring"></div><div>Loading the dashboard...</div></div>
"""

# A new session asks the browser for the login cookie. The first run has no answer yet, so it shows the
# loading spinner instead of a login screen that would flash by; the component's answer starts the next
# run. After "Log out" the logged_out flag keeps a cookie the browser has not cleared yet from signing the
# user straight back in.
if not st.session_state.get("authed"):
    cookie = _auth_cookie(
        key="auth_cookie_reader", data={"name": AUTH_COOKIE, "read": True}, on_token_change=lambda: None
    )
    if not st.session_state.get("logged_out"):
        if cookie.token is None:
            st.html(LOADING_OVERLAY)
            st.stop()
        if _auth_token_valid(cookie.token):
            st.session_state.authed = True

# Right after login the first dashboard run queries the database for every tab, which can take a few
# seconds on a remote database. Streamlit keeps the previous run's elements on the page, faded, until a
# run replaces them, so a rerun after login left the login screen showing during that wait. Instead the
# dashboard is drawn in the same run as the accepted password: the login screen is cleared at once and the
# loading overlay below covers the page until the run finishes.
just_logged_in = False
if not st.session_state.get("authed"):
    if st.session_state.get("logged_out") and not st.session_state.get("auth_cookie_cleared"):
        _set_auth_cookie("", 0)
        st.session_state.auth_cookie_cleared = True
    login_slot = st.empty()
    with login_slot.container():
        st.title(settings.business_name)
        st.caption("Juniper demo. Enter the shared password to continue.")
        with st.form("login"):
            password = st.text_input("Password", type="password")
            if st.form_submit_button("Enter"):
                if hmac.compare_digest(password.encode(), secrets.app_password.encode()):
                    st.session_state.authed = True
                    just_logged_in = True
                else:
                    st.error("Wrong password.")
    if not just_logged_in:
        st.stop()
    login_slot.empty()
    st.session_state.logged_out = False
    st.session_state.auth_cookie_cleared = False
    _set_auth_cookie(_auth_token(), AUTH_DAYS * 86400)

loading_slot = st.empty()
if not st.session_state.get("dashboard_loaded"):
    with loading_slot.container():
        st.html(LOADING_OVERLAY)

# ---------------------------------------------------------------- helpers

STATUS_LABEL = {
    "PENDING_APPROVAL": "Needs approval",
    "CREATED": "Created",
    "IN_PROGRESS": "In progress",
    "COMPLETED": "Completed",
    "CANCELLED": "Cancelled",
}


def local_time(moment) -> str:
    return moment.astimezone(settings.timezone).strftime("%b %d, %I:%M %p")


def window_label(key: str | None) -> str:
    return settings.windows[key].label if key in settings.windows else "-"


def location_cell(order) -> str:
    """The Location column: where the order is picked up, plus a request still waiting for the baker."""
    place = orders.location_text(settings, order)
    if order.location_pending:
        place += f" (requested: {order.location_request})"
    return place


def flash(kind: str, text: str) -> None:
    st.session_state.flash = (kind, text)


def show_flash() -> None:
    if "flash" in st.session_state:
        kind, text = st.session_state.pop("flash")
        getattr(st, kind)(text)


def render_messages(phone: str) -> None:
    with session_scope() as s:
        conv = conversations.get_conversation(s, phone)
        msgs = conversations.recent_messages(s, conv, limit=200) if conv else []
        rows = [(m.direction, m.author, m.body, m.sent_at) for m in msgs]
    if not rows:
        st.caption("No messages yet.")
    for direction, author, body, sent_at in rows:
        if direction == Direction.inbound:
            with st.chat_message("user"):
                st.markdown(formatting.sms_as_markdown(body))
                st.caption(local_time(sent_at))
        else:
            label = {"agent": "Juniper", "system": "Juniper (automatic)", "baker": "Baker via Juniper"}.get(
                author, "Juniper"
            )
            with st.chat_message("assistant"):
                st.markdown(formatting.sms_as_markdown(body))
                st.caption(f"{label}, {local_time(sent_at)}")


# ---------------------------------------------------------------- sidebar

# Streamlit's sidebar already collapses, but its collapse arrow only shows while the mouse is over the
# sidebar, so it is easy to miss. This keeps the arrow visible at all times. Once collapsed, the arrow to
# open it again sits at the top left of the page.
st.html('<style>[data-testid="stSidebarCollapseButton"] { visibility: visible !important; }</style>')

with st.sidebar:
    st.header(settings.business_name)
    st.caption(f"Clock: {formatting.format_datetime(clock.now(), settings)}")
    if os.environ.get("JUNIPER_NOW"):
        st.caption("Demo clock is set by JUNIPER_NOW.")
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        st.warning("ANTHROPIC_API_KEY is not set. Chat replies will fail and hand off to the baker.")
    st.caption(f"Model: {secrets.model}, effort {secrets.effort}")
    if settings.juniper_phone:
        st.caption(f"Juniper number: {format_phone(settings.juniper_phone)}")
    if settings.baker_display_phone:
        st.caption(f"Baker number: {format_phone(settings.baker_display_phone)}")
    if st.button("Log out"):
        st.session_state.authed = False
        st.session_state.logged_out = True
        st.session_state.dashboard_loaded = False
        st.rerun()

    st.divider()
    if st.button("Load sample data"):
        from juniper.services.seed import seed

        seed()
        flash("success", "Sample data loaded.")
        st.rerun()
    with st.expander("Reset database"):
        st.caption("Deletes every customer, order, message and email.")
        if st.button("Delete everything", type="primary"):
            reset_database()
            flash("success", "Database reset.")
            st.rerun()

show_flash()

# The key gives the tabs a stable identity across reruns. Without it, a rerun that changes what a tab
# shows (picking "New customer number" in the simulator adds a phone field) sent the page back to the
# first tab.
tab_assistant, tab_chat, tab_orders, tab_calendar, tab_availability, tab_convos, tab_email, tab_audit = st.tabs(
    [
        "Admin assistant",
        "Text simulator",
        "Orders",
        "Calendar",
        "Availability",
        "Conversations",
        "Emails sent",
        "Audit log",
    ],
    key="main_tabs",
)

# ---------------------------------------------------------------- admin assistant

# Quick asks shown as buttons above the chat. Each one is sent to Juniper as if the baker typed it.
ASSISTANT_SHORTCUTS = {
    "Today's pickups": "What pickups do I have today?",
    "What to bake": "What do I need to bake this week?",
    "Unpaid orders": "Which open orders are still unpaid?",
    "New orders": "List the orders that are still in CREATED.",
}


def render_admin_messages() -> None:
    """The Admin assistant chat, labeled from the baker's side."""
    with session_scope() as s:
        conv = conversations.get_admin_conversation(s)
        msgs = conversations.recent_messages(s, conv, limit=200) if conv else []
        rows = [(m.direction, m.body, m.sent_at) for m in msgs]
    if not rows:
        st.caption(
            "No messages yet. Ask Juniper about your orders, record a payment, enter a walk-up sale, "
            "message a customer, or try one of the buttons above."
        )
    for direction, body, sent_at in rows:
        if direction == Direction.inbound:
            with st.chat_message("user"):
                st.markdown(formatting.sms_as_markdown(body))
                st.caption(f"You, {local_time(sent_at)}")
        else:
            with st.chat_message("assistant"):
                st.markdown(formatting.sms_as_markdown(body))
                st.caption(f"Juniper, {local_time(sent_at)}")


def ask_assistant(text: str) -> None:
    with st.spinner("Juniper is working on it..."):
        router.handle_admin(text)
    st.rerun()


with tab_assistant:
    chat_col, glance_col = st.columns([3, 1])

    with glance_col:
        st.markdown("#### At a glance")
        today = rules.local_today(settings, clock.now())
        with session_scope() as s:
            open_orders = orders.list_orders(s, statuses=[OrderStatus.CREATED, OrderStatus.IN_PROGRESS])
            todays = [o for o in open_orders if o.pickup_date == today]
            week = orders.bake_summary(s, today, today + timedelta(days=6))
            unpaid = sum(float(o.total) for o in open_orders if o.payment_status == PaymentStatus.unpaid)
            open_count = len(open_orders)
            approvals_count = len(orders.pending_approvals(s))
        st.metric("Pickups today", len(todays))
        st.metric("Open orders", open_count)
        if approvals_count:
            st.metric("Orders needing your approval", approvals_count)
        st.metric("Loaves next 7 days", sum(d["total"] for d in week))
        st.metric("Unpaid (open orders)", f"${unpaid:,.2f}")
        st.caption("Changes you make here also show in the Orders, Calendar and Audit log tabs.")

    with chat_col:
        st.subheader("Admin assistant")
        st.caption(
            "Your back-office assistant for admin work. It can do everything Juniper does when you text it, "
            "in its own chat, separate from your texts. Juniper reads back every change and waits for your yes "
            "before saving it. Alerts about new orders still go to your phone."
        )

        clicked = None
        shortcut_cols = st.columns(len(ASSISTANT_SHORTCUTS))
        for col, (label, ask) in zip(shortcut_cols, ASSISTANT_SHORTCUTS.items(), strict=True):
            if col.button(label, key=f"assistant_shortcut_{label}", use_container_width=True):
                clicked = ask

        with session_scope() as s:
            conv = conversations.get_admin_conversation(s)
            pending = conv.pending_action if conv else None
        if pending:
            with st.container(border=True):
                st.markdown("**Waiting for your OK**")
                st.write(pending["summary"])
                y, n, _ = st.columns([1, 1, 3])
                if y.button("Confirm", type="primary", key="assistant_confirm"):
                    clicked = "Yes"
                if n.button("Discard", key="assistant_discard"):
                    clicked = "No"

        with st.container(height=520):
            render_admin_messages()

        typed = st.chat_input("Message Juniper", key="assistant_input")
        request = typed or clicked
        if request:
            ask_assistant(request)

# ---------------------------------------------------------------- text simulator

with tab_chat:
    st.subheader("Text Juniper")
    st.caption(
        "Pretend to be a customer or the baker. The sender's phone number decides who Juniper talks to. "
        "For admin work the baker can use the Admin assistant tab, which has its own chat."
    )

    with session_scope() as s:
        known = s.execute(
            select(Customer.phone, Customer.name).where(Customer.phone.is_not(None)).order_by(Customer.created_at)
        ).all()
    # Options are keys (phone numbers), shown as labels, so a customer stays selected when their name
    # is saved and their label changes.
    labels = {"baker": "Baker"}
    labels.update({phone: f"{name or 'New customer'} ({phone})" for phone, name in known})
    labels["new"] = "New customer number"
    # "sender" holds who is texting. The picker's key changes whenever a label does: the browser keeps
    # showing a selected option's old label ("New customer") after a name is saved, so a fresh widget
    # is the reliable way to show "Bob Ross".
    if st.session_state.get("sender") not in labels:
        st.session_state["sender"] = "baker"
    picker_key = "sender_choice_" + hashlib.sha256(repr(sorted(labels.items())).encode()).hexdigest()[:12]

    def _pick_sender() -> None:
        st.session_state["sender"] = st.session_state[picker_key]

    col_a, col_b = st.columns([2, 1])
    with col_a:
        choice = st.selectbox(
            "Texting as",
            list(labels),
            index=list(labels).index(st.session_state["sender"]),
            format_func=labels.get,
            key=picker_key,
            on_change=_pick_sender,
        )
    st.session_state["sender"] = choice
    if choice == "baker":
        phone = secrets.baker_phone
    elif choice == "new":
        with col_b:
            raw = st.text_input("Phone number", value="+1 555 300 0001")
        phone = normalize_phone(raw)
    else:
        phone = choice

    with session_scope() as s:
        conv = conversations.get_conversation(s, phone)
        handoff = bool(conv and handoffs.is_connected(conv))
        requested = bool(conv and handoffs.is_requested(conv))
        pending = conv.pending_action if conv else None
    if handoff:
        st.info("Connected to the baker. Juniper forwards texts to her and stays quiet until she ends the chat.")
    elif requested:
        st.info("Waiting for the baker to accept the handoff. Juniper keeps helping in the meantime.")
    if pending:
        st.caption(f"Waiting for confirmation: {pending['summary']}")

    chat_box = st.container(height=520)
    with chat_box:
        render_messages(phone)

    prompt = st.chat_input(f"Text from {phone}", key="simulator_input")
    if prompt:
        with st.spinner("Juniper is typing..."):
            router.handle_inbound(phone, prompt)
        if choice == "new":
            st.session_state["sender"] = phone  # keep texting as this customer
        st.rerun()

# ---------------------------------------------------------------- orders

with tab_orders:
    st.subheader("Orders")
    f1, f2, f3, f4 = st.columns([2, 1, 2, 2])
    with f1:
        status_filter = st.multiselect(
            "Status",
            [s.value for s in OrderStatus],
            default=["PENDING_APPROVAL", "CREATED", "IN_PROGRESS"],
            format_func=STATUS_LABEL.get,
        )
    with f2:
        pay_filter = st.selectbox("Payment", ["any", "unpaid", "paid"])
    with f3:
        today = rules.local_today(settings, clock.now())
        date_range = st.date_input("Pickup between", value=(today - timedelta(days=14), today + timedelta(days=28)))
    with f4:
        search = st.text_input("Search", placeholder="Name, phone, reference, notes, location")

    start, end = date_range if isinstance(date_range, tuple) and len(date_range) == 2 else (None, None)
    with session_scope() as s:
        shown = orders.list_orders(
            s,
            statuses=[OrderStatus(v) for v in status_filter] or None,
            pickup_from=start,
            pickup_to=end,
            payment_status=PaymentStatus(pay_filter) if pay_filter != "any" else None,
            search=search or None,
        )
        rows = [
            {
                "Ref": o.ref,
                # Local time without the zone, so the browser shows the bakery's time as is.
                "Created": o.created_at.astimezone(settings.timezone).replace(tzinfo=None),
                "Pickup": o.pickup_date,
                "Window": window_label(o.pickup_window),
                "Time": formatting.format_time(o.pickup_time) if o.pickup_time else "",
                "Customer": o.customer.name if o.customer else "",
                "Phone": o.customer.phone if o.customer else "",
                "Items": orders.describe_items(o),
                "Loaves": o.loaf_count,
                "Total": float(o.total),
                "Status": STATUS_LABEL[o.status.value],
                "Payment": o.payment_status.value,
                "Method": o.payment_method or "",
                "Source": o.source.value,
                "Location": location_cell(o),
                "Notes": o.notes or "",
            }
            for o in shown
        ]
        waiting = [
            (o.ref, o.customer.name if o.customer and o.customer.name else "walk-up", o.location_request)
            for o in orders.pending_location_requests(s)
        ]
        big = [
            (
                o.ref,
                o.customer.name if o.customer and o.customer.name else "walk-up",
                ", ".join(orders.approval_reasons(settings, o)),
            )
            for o in orders.pending_approvals(s)
        ]
    open_value = sum(r["Total"] for r in rows if r["Status"] != "Cancelled")
    unpaid_value = sum(r["Total"] for r in rows if r["Payment"] == "unpaid" and r["Status"] != "Cancelled")
    m1, m2, m3 = st.columns(3)
    m1.metric("Orders shown", len(rows))
    m2.metric("Value", f"${open_value:,.2f}")
    m3.metric("Unpaid", f"${unpaid_value:,.2f}")
    if big:
        st.warning(
            "Orders waiting for your approval: "
            + "; ".join(f"{ref} ({who}: {why})" for ref, who, why in big)
            + ". Pick the order below to approve or decline."
        )
    if waiting:
        st.warning(
            "Pickup location requests waiting for you: "
            + "; ".join(f"{ref} ({who}) wants {place}" for ref, who, place in waiting)
            + ". Pick the order below to approve or decline."
        )
    if rows:
        st.dataframe(
            pd.DataFrame(rows),
            hide_index=True,
            use_container_width=True,
            column_config={
                "Created": st.column_config.DatetimeColumn(format="YYYY-MM-DD h:mm a"),
                "Total": st.column_config.NumberColumn(format="$%.2f"),
            },
        )
    else:
        st.caption("No orders match.")

    st.markdown("#### Update an order")
    ref = st.selectbox("Order", [""] + [r["Ref"] for r in rows], key="order_pick")
    if ref:
        with session_scope() as s:
            order = orders.find_order(s, ref)
            status = order.status
            pay = order.payment_status
            allowed = sorted(rules.ALLOWED_TRANSITIONS[status], key=lambda x: list(OrderStatus).index(x))
            summary = (
                f"{order.ref}: {orders.describe_items(order)}, {formatting.format_money(order.total)}, "
                f"pickup {orders.pickup_text(settings, order.pickup_date, window_label(order.pickup_window) if order.pickup_window else None, order.pickup_time)}"
                f" at {orders.location_text(settings, order)}"
            )
            requested = order.location_request if order.location_pending and not order.awaiting_approval else None
            needs_ok = order.awaiting_approval
            why = ", ".join(orders.approval_reasons(settings, order))
            if_declined = "puts it back to its earlier pickup" if order.pickup_before_request else "cancels it"
        st.write(summary)
        if needs_ok:
            st.info(
                f"This order needs your approval ({why}). It is not confirmed until you approve it. "
                f"Declining {if_declined}. The customer gets a text either way."
            )
            ok_note = st.text_input("Note for the customer (optional)", key=f"ok_note_{ref}")
            b1, b2, _ = st.columns([1, 1, 4])
            for col, approve, label in ((b1, True, "Approve order"), (b2, False, "Decline order")):
                if col.button(label, key=f"ok_{'yes' if approve else 'no'}_{ref}"):
                    try:
                        with session_scope() as s:
                            orders.decide_order_approval(
                                s, orders.find_order(s, ref), approve=approve, actor="baker", note=ok_note or None
                            )
                        flash("success", f"{ref}: order {'approved' if approve else 'declined'}, customer texted.")
                    except RuleError as exc:
                        flash("error", str(exc))
                    st.rerun()
        if requested:
            st.info(f"The customer asked to pick up at {requested} instead. They get a text with your answer.")
            note = st.text_input("Note for the customer (optional)", key=f"loc_note_{ref}")
            a1, a2, _ = st.columns([1, 1, 4])
            for col, approve, label in ((a1, True, "Approve location"), (a2, False, "Decline location")):
                if col.button(label, key=f"loc_{'yes' if approve else 'no'}_{ref}"):
                    try:
                        with session_scope() as s:
                            orders.decide_location_request(
                                s, orders.find_order(s, ref), approve=approve, actor="baker", note=note or None
                            )
                        flash("success", f"{ref}: location {'approved' if approve else 'declined'}, customer texted.")
                    except RuleError as exc:
                        flash("error", str(exc))
                    st.rerun()
        c1, c2, c3 = st.columns(3)
        with c1:
            new_status = st.selectbox(
                "Move to", [""] + [a.value for a in allowed], format_func=lambda v: STATUS_LABEL.get(v, "Choose")
            )
            if st.button("Update status", disabled=not new_status):
                try:
                    with session_scope() as s:
                        orders.set_status(s, orders.find_order(s, ref), OrderStatus(new_status), actor="baker")
                    flash("success", f"{ref} is now {STATUS_LABEL[new_status]}.")
                except RuleError as exc:
                    flash("error", str(exc))
                st.rerun()
        with c2:
            method = st.selectbox("Paid by", list(settings.payment_methods))
            if st.button("Mark paid", disabled=pay == PaymentStatus.paid or status == OrderStatus.CANCELLED):
                try:
                    with session_scope() as s:
                        orders.mark_paid(s, orders.find_order(s, ref), actor="baker", method=method)
                    flash("success", f"{ref} marked paid.")
                except RuleError as exc:
                    flash("error", str(exc))
                st.rerun()
        with c3:
            if st.button("Mark unpaid", disabled=pay == PaymentStatus.unpaid):
                with session_scope() as s:
                    orders.mark_unpaid(s, orders.find_order(s, ref), actor="baker")
                flash("success", f"{ref} marked unpaid.")
                st.rerun()

    with st.expander("Enter an order by hand (phone call, walk-up, market)"):
        with st.form("manual_order", clear_on_submit=True):
            n1, n2, n3 = st.columns(3)
            name = n1.text_input("Customer name")
            m_phone = n2.text_input("Phone (optional)")
            m_email = n3.text_input("Email (optional)")
            quantities = {}
            menu_items = settings.active_menu(today)
            for i, item in enumerate(menu_items):
                if i % 3 == 0:  # three items per row
                    item_cols = st.columns(3)
                with item_cols[i % 3]:
                    st.markdown(f"**{item.name}** ({formatting.format_money(item.price)})")
                    if item.variants:
                        for v in item.variants:
                            quantities[(item.key, v)] = st.number_input(v, min_value=0, step=1, key=f"q_{item.key}_{v}")
                    else:
                        quantities[(item.key, None)] = st.number_input(
                            "Quantity", min_value=0, step=1, key=f"q_{item.key}"
                        )
            d1, d2, d3, d4 = st.columns(4)
            m_date = d1.date_input("Pickup or sale date", value=today)
            m_method = d2.selectbox("Payment method", [""] + list(settings.payment_methods))
            m_paid = d3.checkbox("Already paid")
            m_done = d4.checkbox("Already handed over")
            m_notes = st.text_input("Notes")
            if st.form_submit_button("Save order"):
                items = [{"item_key": k, "variant": v, "quantity": q} for (k, v), q in quantities.items() if q]
                try:
                    with session_scope() as s:
                        if m_phone.strip():
                            cust = orders.get_or_create_customer(s, m_phone)
                        else:
                            cust = Customer()
                            s.add(cust)
                            s.flush()
                        if name.strip() or m_email.strip():
                            orders.update_customer_details(
                                s, cust, "baker", name=name.strip() or None, email=m_email.strip() or None
                            )
                        order = orders.create_order(
                            s,
                            cust,
                            items,
                            m_date,
                            actor="baker",
                            notes=m_notes or None,
                            payment_method=m_method or None,
                            source=OrderSource.manual,
                            enforce_schedule=False,
                        )
                        if m_paid:
                            orders.mark_paid(s, order, actor="baker", method=m_method or None)
                        if m_done:
                            orders.set_status(s, order, OrderStatus.IN_PROGRESS, actor="baker")
                            orders.set_status(s, order, OrderStatus.COMPLETED, actor="baker")
                        new_ref = order.ref
                    flash("success", f"Saved order {new_ref}.")
                except RuleError as exc:
                    flash("error", str(exc))
                st.rerun()

# ---------------------------------------------------------------- calendar

with tab_calendar:
    st.subheader("Pickups by date")
    today = rules.local_today(settings, clock.now())
    week_start = st.date_input("Week of", value=today - timedelta(days=today.weekday()), key="cal_week")
    week_start = week_start - timedelta(days=week_start.weekday())
    weeks = st.slider("Weeks to show", 1, 4, 2)
    end_day = week_start + timedelta(days=7 * weeks - 1)

    with session_scope() as s:
        cal_orders = orders.list_orders(
            s,
            statuses=[OrderStatus.CREATED, OrderStatus.IN_PROGRESS, OrderStatus.COMPLETED],
            pickup_from=week_start,
            pickup_to=end_day,
        )
        by_day: dict[date, list[str]] = {}
        loaves: dict[date, int] = {}
        for o in cal_orders:
            who = o.customer.name if o.customer and o.customer.name else "Walk-up"
            paid = "paid" if o.payment_status == PaymentStatus.paid else "unpaid"
            by_day.setdefault(o.pickup_date, []).append(
                f"{o.ref} {who}: {orders.describe_items(o)} ({STATUS_LABEL[o.status.value].lower()}, {paid})"
            )
            loaves[o.pickup_date] = loaves.get(o.pickup_date, 0) + o.loaf_count

    now = clock.now()
    for w in range(weeks):
        cols = st.columns(7)
        for i, col in enumerate(cols):
            day = week_start + timedelta(days=7 * w + i)
            window = rules.window_for_date(settings, day)
            with col:
                with st.container(border=True):
                    marker = " (today)" if day == today else ""
                    st.markdown(f"**{day.strftime('%a %b')} {day.day}**{marker}")
                    if window:
                        check = rules.check_pickup_date(settings, day, now)
                        st.caption(f"{window.label}. " + ("Open for orders" if check.ok else "Orders closed"))
                    elif rules.closed_note(settings, day) is not None:
                        note = rules.closed_note(settings, day)
                        st.caption("Closed" + (f" ({note})" if note else ""))
                    else:
                        st.caption("No pickup")
                    if day in by_day:
                        st.markdown(f"{loaves[day]} loaves")
                        for line in by_day[day]:
                            st.caption(line)

# ---------------------------------------------------------------- availability

with tab_availability:
    st.subheader("Pickup availability")
    st.caption(
        "What customers can book right now. To change it, ask the Admin assistant, for example "
        '"Mondays 1 to 6 pm", "closed Dec 25 for Christmas" or "make the notice 72 hours".'
    )
    now = clock.now()
    with session_scope() as s:
        av = availability.load(s)
        row = s.get(AvailabilitySetting, availability.ROW_ID)
        last_change = (row.updated_by, row.updated_at) if row else (None, None)

    left, right = st.columns(2)
    with left:
        st.markdown("**Weekly pickup hours**")
        st.dataframe(
            pd.DataFrame(
                [
                    {"Day": name, "Hours": av.windows[av.schedule[i]].label if i in av.schedule else "Closed"}
                    for i, name in enumerate(availability.DAY_NAMES)
                ]
            ),
            hide_index=True,
            width="stretch",
        )
        same_day = "same-day orders allowed" if settings.same_day_orders else "no same-day orders"
        st.markdown(f"**Order notice:** {av.order_cutoff_hours} hours before the pickup window starts ({same_day}).")
        for line in rules.order_deadline_lines(settings):
            st.caption(f"Order before {line}.")
    with right:
        st.markdown("**Closed dates**")
        closed = rules.upcoming_closed_dates(settings, now, days=366)
        if closed:
            st.dataframe(
                pd.DataFrame([{"Date": formatting.format_date(d), "Note": note or "-"} for d, note in closed]),
                hide_index=True,
                width="stretch",
            )
        else:
            st.caption("No upcoming closed dates.")
        st.markdown("**Next dates open for orders**")
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Date": formatting.format_date(d),
                        "Hours": rules.window_for_date(settings, d).label,
                        "Order by": formatting.format_datetime(rules.order_cutoff(settings, d), settings),
                    }
                    for d in rules.next_pickup_dates(settings, now, count=6)
                ]
            ),
            hide_index=True,
            width="stretch",
        )

    who, when = last_change
    if who and who != "config.yaml" and when:
        st.caption(f"Last changed by {who} on {local_time(when)}.")
    else:
        st.caption("Using the starting values from config.yaml.")

# ---------------------------------------------------------------- conversations

# How often the Conversations panel checks the database for new texts. Only that panel reruns, not the page.
CONVERSATIONS_REFRESH_SECONDS = 5


def _toggle_handoff(phone: str, key: str) -> None:
    """Runs only when the baker flips the toggle herself. Both directions tell the customer."""
    try:
        with session_scope() as s:
            if st.session_state[key]:
                handoffs.connect(s, phone, actor="baker")
            else:
                handoffs.end(s, phone, actor="baker")
    except RuleError as exc:
        flash("error", str(exc))


@st.fragment(run_every=CONVERSATIONS_REFRESH_SECONDS)
def render_conversations() -> None:
    st.subheader("Conversations")
    st.caption(
        f"New texts show up on their own. This panel checks for them every {CONVERSATIONS_REFRESH_SECONDS} seconds."
    )
    with session_scope() as s:
        last = (
            select(Message.conversation_id, func.max(Message.sent_at).label("last"), func.count().label("n"))
            .group_by(Message.conversation_id)
            .subquery()
        )
        convs = s.execute(
            select(Conversation, last.c.last, last.c.n)
            .join(last, last.c.conversation_id == Conversation.id)
            .order_by(last.c.last.desc())
        ).all()
        names = {c.phone: c.name for c in s.scalars(select(Customer).where(Customer.phone.is_not(None)))}
        listing = [
            {
                "phone": c.phone,
                "role": c.role.value,
                "name": "Baker" if c.role == ConversationRole.baker else (names.get(c.phone) or "Unknown"),
                "handoff": c.handoff,
                "last": last_at,
                "count": n,
            }
            for c, last_at, n in convs
            if not conversations.is_admin(c)  # it has its own tab
        ]
    if not listing:
        st.caption("No conversations yet.")
    else:
        left, right = st.columns([1, 2])
        with left:
            labels = {
                r["phone"]: f"{r['name']} ({r['phone']})" + (" - connected to the baker" if r["handoff"] else "")
                for r in listing
            }
            # Keyed by phone, not by position, so a new conversation jumping to the top of the list on a
            # refresh does not move the selection to a different customer.
            phone = st.radio("Conversation", list(labels), format_func=labels.get, key="conv_pick_phone")
        sel = next(r for r in listing if r["phone"] == phone)
        with right:
            if sel["role"] == "customer":
                t1, t2 = st.columns([1, 1])
                with t1:
                    key = f"handoff_{sel['phone']}"
                    # Show the database's state on every run. Comparing the widget's remembered value with
                    # the database instead read a handoff accepted by text as a click and ended it.
                    st.session_state[key] = sel["handoff"]
                    st.toggle("Connected to the baker", key=key, on_change=_toggle_handoff, args=(sel["phone"], key))
            with st.container(height=480):
                render_messages(sel["phone"])
            if sel["role"] == "customer":
                with st.form(f"reply_{sel['phone']}", clear_on_submit=True):
                    text = st.text_area(
                        "Reply as the baker (sent from the Juniper number, signed with her name)", height=80
                    )
                    if st.form_submit_button("Send"):
                        try:
                            with session_scope() as s:
                                if sel["handoff"]:  # also counts as activity, keeping it open
                                    handoffs.reply(s, sel["phone"], text, actor="baker")
                                else:
                                    orders.message_customer(s, sel["phone"], text, actor="baker")
                            flash("success", "Sent.")
                        except RuleError as exc:
                            flash("error", str(exc))
                        st.rerun()


with tab_convos:
    render_conversations()

# ---------------------------------------------------------------- emails

with tab_email:
    st.subheader("Emails sent")
    st.caption("The demo email sender writes here instead of sending real email.")
    with session_scope() as s:
        emails = s.scalars(select(EmailOutbox).order_by(EmailOutbox.created_at.desc()).limit(100)).all()
        rows = [(e.to_address, e.subject, e.body, e.created_at, e.status) for e in emails]
    if not rows:
        st.caption("No emails yet.")
    for to, subject, body, created, status in rows:
        with st.expander(f"{local_time(created)}  {to}  {subject}" + ("" if status == "sent" else f" ({status})")):
            st.text(body)

# ---------------------------------------------------------------- audit log

with tab_audit:
    st.subheader("Audit log")
    with session_scope() as s:
        entries = s.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(300)).all()
        refs = {o.id: o.ref for o in orders.list_orders(s, limit=10000)}
        rows = [
            {
                "When": local_time(a.created_at),
                "Actor": a.actor,
                "Action": a.action,
                "Order": refs.get(a.order_id, ""),
                "Details": str(a.details or ""),
            }
            for a in entries
        ]
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    else:
        st.caption("Nothing logged yet.")

# ---------------------------------------------------------------- end of run

loading_slot.empty()
st.session_state.dashboard_loaded = True
