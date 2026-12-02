"""An in-memory backend for service, CLI and web tests."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from rentalkit.backends.base import Capabilities, CredentialField
from rentalkit.backends.util import daterange
from rentalkit.errors import AttachmentUnavailableError, NotSupportedError
from rentalkit.models import (
    Attachment,
    AuthStatus,
    CalendarDay,
    InvoiceKind,
    InvoiceLine,
    Message,
    PriceRange,
    Reservation,
    ReservationStatus,
    Unit,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-png-bytes"
JPG = b"\xff\xd8\xff" + b"synthetic-jpg-bytes"


def make_reservation(
    backend_id: str = "1",
    code: str | None = "HMSYNTH001",
    *,
    arrival: date = date(2027, 3, 10),
    departure: date = date(2027, 3, 14),
    adults: int = 2,
    children: int = 0,
    status: ReservationStatus = ReservationStatus.confirmed,
    country: str | None = "DE",
    name: str = "Ada Example",
    backend: str = "fake",
    price: str = "620.00",
) -> Reservation:
    return Reservation(
        backend=backend, backend_id=backend_id, airbnb_code=code, status=status,
        arrival=arrival, departure=departure, adults=adults, children=children,
        guest_name=name, guest_country=country, channel="airbnb",
        total_price=Decimal(price), currency="EUR",
    )


class FakeBackend:
    name = "fake"

    def __init__(self, **caps: bool) -> None:
        flags = dict(set_prices=True, set_min_stay=True, read_messages=True, send_messages=True,
                     mark_read=True, attachments=True, invoices=True, guest_country=True)
        flags.update(caps)
        self._caps = Capabilities(notes={"general": "fake"}, **flags)
        self.reservations: list[Reservation] = []
        self.calendar: dict[date, CalendarDay] = {}
        self.threads: dict[str, list[Message]] = {}
        self.blobs: dict[tuple[str, int], bytes] = {}
        self.sent: list[tuple[str, str]] = []
        self.read: list[str] = []
        self.price_writes: list[list[PriceRange]] = []
        self.ignore_writes = False  # simulate a write the platform silently drops
        self.logged_in: dict[str, str] | None = None

    def capabilities(self) -> Capabilities:
        return self._caps

    def credential_fields(self) -> list[CredentialField]:
        return [CredentialField("token", "Fake token")]

    def login(self, values: dict[str, str]) -> None:
        self.logged_in = values

    def check_auth(self) -> AuthStatus:
        return AuthStatus(backend=self.name, ok=True, detail="fake")

    def list_units(self) -> list[Unit]:
        return [Unit(backend=self.name, id="7", name="Fake flat", property_id="1")]

    def list_reservations(
        self, start: date, end: date, *, modified_since: datetime | None = None
    ) -> list[Reservation]:
        return [r for r in self.reservations if r.arrival <= end and r.departure >= start]

    def set_calendar(self, start: date, end: date, price: str, min_stay: int = 2) -> None:
        for day in daterange(start, end):
            self.calendar[day] = CalendarDay(day=day, price=Decimal(price), min_stay=min_stay,
                                             available=True)

    def get_calendar(self, start: date, end: date) -> list[CalendarDay]:
        return [self.calendar[d] for d in daterange(start, end) if d in self.calendar]

    def set_prices(self, ranges: list[PriceRange]) -> None:
        if not self._caps.set_prices:
            raise NotSupportedError(self.name, "writing prices")
        self.price_writes.append(ranges)
        if self.ignore_writes:
            return
        for r in ranges:
            for day in daterange(r.start, r.end):
                old = self.calendar.get(day)
                self.calendar[day] = CalendarDay(
                    day=day, price=r.price,
                    min_stay=r.min_stay if r.min_stay is not None else (old.min_stay if old
                                                                        else None),
                    available=True,
                )

    def list_messages(self, reservation_id: str) -> list[Message]:
        return list(self.threads.get(reservation_id, []))

    def send_message(self, reservation_id: str, body: str) -> None:
        self.sent.append((reservation_id, body))

    def mark_read(self, message_ids: list[str]) -> None:
        if not self._caps.mark_read:
            raise NotSupportedError(self.name, "marking messages read")
        self.read.extend(message_ids)

    def get_invoice(self, reservation_id: str) -> list[InvoiceLine]:
        return [
            InvoiceLine(kind=InvoiceKind.accommodation, description="Accommodation",
                        amount=Decimal("500"), currency="EUR"),
            InvoiceLine(kind=InvoiceKind.cleaning, description="Cleaning fee",
                        amount=Decimal("120"), currency="EUR"),
            InvoiceLine(kind=InvoiceKind.payout, description="Payout",
                        amount=Decimal("601.40"), currency="EUR"),
        ]

    def fetch_attachment(self, attachment: Attachment) -> bytes:
        if attachment.inline_data:
            return attachment.inline_data
        try:
            return self.blobs[(attachment.message_id, attachment.index)]
        except KeyError:
            raise AttachmentUnavailableError("expired") from None
