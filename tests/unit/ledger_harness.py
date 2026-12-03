"""Stays, money lines and cleaner's statements for the ledger tests.

Plain functions and one backend: each test file stores what it needs. All data here is
synthetic.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from rentalkit.errors import BackendError
from rentalkit.models import (
    CleaningLine,
    CleaningStatement,
    InvoiceKind,
    InvoiceLine,
    Reservation,
    ReservationStatus,
)
from rentalkit.store import Store
from tests.fakes import FakeBackend, make_reservation

TODAY = date(2026, 12, 3)
NAMES = ("Alex Example", "Blake Sample", "Casey Specimen", "Devon Placeholder")


def stay(number: int, arrival: date, departure: date, *, guests: int = 2,
         status: ReservationStatus = ReservationStatus.confirmed, currency: str = "EUR",
         backend: str = "fake", money: dict[str, str] | None = None,
         name: str | None = None) -> Reservation:
    """A booking HMSYNTH00n. `money` is what the listing of `ListingBackend` carries for
    it: amounts by kind, and "guest" for what the guest paid."""
    made = make_reservation(
        str(number), f"HMSYNTH{number:03d}", arrival=arrival, departure=departure,
        adults=guests, status=status, backend=backend,
        name=name or NAMES[number % len(NAMES)])
    return made.model_copy(update={
        "currency": currency, "raw": {"money": money} if money is not None else {}})


def line(kind: str, amount: str, currency: str = "EUR") -> InvoiceLine:
    return InvoiceLine(kind=InvoiceKind(kind), description=kind, amount=Decimal(amount),
                       currency=currency)


def full(payout: str = "601.40", currency: str = "EUR") -> list[InvoiceLine]:
    """The lines of a stay as a platform that names every part gives them."""
    return [line("accommodation", "500.00", currency), line("cleaning", "120.00", currency),
            line("other", "-10.00", currency), line("tax", "10.00", currency),
            line("host_fee", "-18.60", currency), line("payout", payout, currency)]


def statement(store: Store, month: str, *lines: tuple[date, str], currency: str = "EUR",
              replace: bool = False) -> None:
    store.save_cleaning_statement(
        CleaningStatement(month=month, currency=currency, lines=[
            CleaningLine(day=day, amount=Decimal(amount)) for day, amount in lines]),
        replace=replace)


class ListingBackend(FakeBackend):
    """A backend whose listing carries the money of a stay (the optional way of
    `backends.base.ListsInvoices`), and that keeps count of what it was asked."""

    def __init__(self, **caps: bool | float | None) -> None:
        super().__init__(**caps)
        self.asked: list[str] = []  # the ids `get_invoice` was called with
        self.failing: set[str] = set()  # the ids that answer an error
        self.silent: set[str] = set()  # the ids for which the platform gives no line
        self.stops_at: dict[str, Exception] = {}  # the ids that end the run

    def get_invoice(self, reservation_id: str) -> list[InvoiceLine]:
        self.asked.append(reservation_id)
        if reservation_id in self.stops_at:
            raise self.stops_at[reservation_id]
        if reservation_id in self.failing:
            raise BackendError("the platform answered 500")
        if reservation_id in self.silent:
            return []
        return super().get_invoice(reservation_id)

    def invoice_from_listing(self, reservation: Reservation) -> list[InvoiceLine]:
        money = reservation.raw.get("money") or {}
        return [line(kind, amount, reservation.currency) for kind, amount in money.items()
                if kind != "guest"]

    def guest_total(self, reservation: Reservation) -> Decimal | None:
        paid = (reservation.raw.get("money") or {}).get("guest")
        return None if paid is None else Decimal(paid)
