"""Sample data for the demo. Run with: python -m juniper.seed"""

from __future__ import annotations

from datetime import timedelta

from . import clock, rules, services
from .config import get_settings
from .db import session_scope
from .models import OrderSource, OrderStatus

SAMPLE_CUSTOMERS = [
    ("+15552010001", "Maya Thompson", "maya@example.com"),
    ("+15552010002", "Luis Ortega", "luis@example.com"),
    ("+15552010003", "Priya Shah", "priya@example.com"),
]


def seed() -> None:
    settings = get_settings()
    now = clock.now()
    open_days = rules.next_pickup_dates(settings, now, 4)
    today = rules.local_today(settings, now)

    with session_scope() as session:
        customers = []
        for phone, name, email in SAMPLE_CUSTOMERS:
            c = services.get_or_create_customer(session, phone)
            services.update_customer_details(session, c, "system", name=name, email=email)
            customers.append(c)

        services.create_order(session, customers[0], [{"item_key": "white_sandwich", "quantity": 2}],
                              open_days[0], actor="system", payment_method="venmo")
        services.create_order(session, customers[1], [
            {"item_key": "chilli_oil_cheddar", "quantity": 1, "variant": "Hot"},
            {"item_key": "garlic_rosemary_cheese", "quantity": 1},
        ], open_days[1], actor="system", notes="Extra crispy crust if possible")
        services.create_order(session, customers[2], [
            {"item_key": "chilli_oil_cheddar", "quantity": 2, "variant": "Mild"},
        ], open_days[2], actor="system", payment_method="zelle")

        # A past order, picked up and paid.
        last_week = today - timedelta(days=7)
        while rules.window_for_date(settings, last_week) is None:
            last_week -= timedelta(days=1)
        past = services.create_order(session, customers[0], [{"item_key": "garlic_rosemary_cheese", "quantity": 1}],
                                     last_week, actor="system", enforce_schedule=False)
        services.set_status(session, past, OrderStatus.IN_PROGRESS, actor="baker")
        services.set_status(session, past, OrderStatus.COMPLETED, actor="baker")
        services.mark_paid(session, past, actor="baker", method="cash")

        # A market sale entered by hand.
        walkup = services.Customer(name="Farmers market")
        session.add(walkup)
        session.flush()
        sale = services.create_order(session, walkup, [{"item_key": "white_sandwich", "quantity": 4}],
                                     today - timedelta(days=1), actor="baker", source=OrderSource.manual,
                                     enforce_schedule=False, payment_method="cash")
        services.set_status(session, sale, OrderStatus.IN_PROGRESS, actor="baker")
        services.set_status(session, sale, OrderStatus.COMPLETED, actor="baker")
        services.mark_paid(session, sale, actor="baker", method="cash")


if __name__ == "__main__":
    seed()
    print("Sample data loaded.")
