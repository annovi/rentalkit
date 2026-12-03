"""An in-memory backend for service, CLI and web tests."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from rentalkit.backends.base import CalendarDefaults, Capabilities, CredentialField
from rentalkit.backends.util import daterange
from rentalkit.errors import AttachmentUnavailableError, NotSupportedError
from rentalkit.models import (
    PENDING_PREFIX,
    Attachment,
    AuthStatus,
    CalendarDay,
    InvoiceKind,
    InvoiceLine,
    Message,
    PriceRange,
    Reservation,
    ReservationStatus,
    Sender,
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

    def __init__(self, **caps: bool | float | None) -> None:
        flags = dict(set_prices=True, set_min_stay=True, read_messages=True, send_messages=True,
                     mark_read=True, attachments=True, invoices=True, guest_country=True)
        flags.update(caps)
        self._caps = Capabilities(notes={"general": "fake"}, **flags)
        # Readings that still show the old calendar after a write (a platform that
        # applies writes in the background).
        self.stale_reads = 0
        self._stale: dict[date, CalendarDay] | None = None
        self.reservations: list[Reservation] = []
        self.calendar: dict[date, CalendarDay] = {}
        self.threads: dict[str, list[Message]] = {}
        self.blobs: dict[tuple[str, int], bytes] = {}
        self.sent: list[tuple[str, str]] = []
        # A platform that only takes a message and delivers it in the background answers
        # a send with the message as it was sent, under a reference.
        self.delivers_later = False
        self.now = lambda: datetime.now(UTC)
        self.read: list[str] = []
        self.price_writes: list[list[PriceRange]] = []
        # What the platform says about nights without a price of their own; handed out
        # only by a backend made with `calendar_defaults=True`.
        self.defaults = CalendarDefaults()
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
        source = self.calendar
        if self._stale is not None:
            if self.stale_reads > 0:
                self.stale_reads -= 1
                source = self._stale
            else:
                self._stale = None
        return [source[d] for d in daterange(start, end) if d in source]

    def price_step(self) -> Decimal | None:
        return None  # a test that needs a smallest amount overrides this

    def calendar_defaults(self) -> CalendarDefaults:
        if not self._caps.calendar_defaults:
            raise NotSupportedError(self.name, "reading the default prices of the platform")
        return self.defaults

    def set_prices(self, ranges: list[PriceRange]) -> None:
        if not self._caps.set_prices:
            raise NotSupportedError(self.name, "writing prices")
        self.price_writes.append(ranges)
        if self.ignore_writes:
            return
        if self.stale_reads:
            self._stale = dict(self.calendar)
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

    def send_message(self, reservation_id: str, body: str) -> Message | None:
        self.sent.append((reservation_id, body))
        if not self.delivers_later:
            return None
        return Message(backend=self.name, id=f"{PENDING_PREFIX}ref{len(self.sent)}",
                       reservation_id=reservation_id, sent_at=self.now(),
                       sender=Sender.host, body=body)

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
