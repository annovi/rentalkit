"""The one interface every channel manager is used through."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from ..errors import NotSupportedError
from ..models import (
    Attachment,
    AuthStatus,
    CalendarDay,
    InvoiceLine,
    Message,
    PriceRange,
    Reservation,
    Unit,
)


@dataclass(frozen=True)
class Capabilities:
    set_prices: bool
    set_min_stay: bool
    read_messages: bool
    send_messages: bool
    mark_read: bool
    attachments: bool  # can list and download guest attachments
    invoices: bool
    guest_country: bool
    # A calendar write is applied in the background: for how many seconds a reading may
    # still show the old values. 0 = a write shows at once.
    write_settle_seconds: int = 0
    # How many days ahead of today the calendar can be written. None = no known limit.
    price_horizon_days: int | None = None
    # The platform says what a night costs when no price was set for it, and its default
    # minimum stay (`calendar_defaults`).
    calendar_defaults: bool = False
    # Caveats shown by `backend info`, by capability. Under "price_rules": what changes a
    # price on the platform and cannot be seen through its API; the check of the saved
    # periods against the calendar says it too.
    notes: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CalendarDefaults:
    """What the platform falls back on for a night that has no price of its own. Every
    part may be unknown."""

    nightly: Decimal | None = None  # the ordinary price of a night
    weekend: Decimal | None = None  # its price for the nights of the weekend, if it has one
    # The default minimum stay for a night by its weekday: seven values, Monday first.
    min_stay: tuple[int, ...] | None = None
    # Channels with a minimum stay of their own, which the default does not say.
    own_min_stay: tuple[str, ...] = ()
    # What could not be read, one sentence each; of an answer only its status code.
    problems: tuple[str, ...] = ()
    # The sentence of `problems` about the rates and the one about the minimum stay, ""
    # where that part was read: a message about one of the two gives this one as its
    # reason, and never the other. They repeat `problems` and so are not compared.
    price_problem: str = field(default="", compare=False)
    min_stay_problem: str = field(default="", compare=False)


@dataclass(frozen=True)
class CredentialField:
    key: str
    label: str
    secret: bool = True


@runtime_checkable
class RentalBackend(Protocol):
    name: str

    def capabilities(self) -> Capabilities: ...

    def credential_fields(self) -> list[CredentialField]:
        """What `auth setup` must ask for."""
        ...

    def login(self, values: dict[str, str]) -> None:
        """Validate the entered credentials and store them in the secret store."""
        ...

    def check_auth(self) -> AuthStatus: ...

    def list_units(self) -> list[Unit]: ...

    def list_reservations(
        self, start: date, end: date, *, modified_since: datetime | None = None
    ) -> list[Reservation]:
        """Reservations whose stay touches [start, end], every status included."""
        ...

    def get_calendar(self, start: date, end: date) -> list[CalendarDay]:
        """One entry per date in [start, end] that the platform knows about."""
        ...

    def price_step(self) -> Decimal | None:
        """The smallest amount a price can be a whole number of (0.01 where the calendar
        holds cents), or None where the platform names none.

        Asked after a reading of the calendar, so that a price the write would refuse is
        refused in the dry run already.
        """
        ...

    def set_prices(self, ranges: list[PriceRange]) -> None:
        """Write the prices. A refusal made here, before anything was sent, is raised as
        NotSentError; a WriteError says that the platform may hold part of the write."""
        ...

    def calendar_defaults(self) -> CalendarDefaults:
        """The ordinary nightly rate, the weekend rate and the default minimum stay.

        A part that cannot be read is left unknown and named in `problems` (and under
        `price_problem` or `min_stay_problem`, by what it is about): that is not an
        error. NotSupportedError where the platform publishes none of this
        (`Capabilities.calendar_defaults`).
        """
        ...

    def list_messages(self, reservation_id: str) -> list[Message]: ...

    def send_message(self, reservation_id: str, body: str) -> Message | None:
        """Send a message to the guest.

        A platform that only accepts the message and delivers it in the background
        returns it as it was sent (with an id starting with `PENDING_PREFIX`), so that
        it can be shown at once; its own copy replaces that one when a reading of the
        conversation brings it. Where the message is in the conversation right after the
        call, nothing is returned.
        """
        ...

    def mark_read(self, message_ids: list[str]) -> None: ...

    def get_invoice(self, reservation_id: str) -> list[InvoiceLine]: ...

    def fetch_attachment(self, attachment: Attachment) -> bytes: ...


@runtime_checkable
class ListsInvoices(Protocol):
    """Optional, next to `RentalBackend`: a backend whose reservation listing already
    carries the money of a stay. Today: Hospitable, whose listing is asked with the
    financials. An adapter without this method is asked for the money of a stay with
    `get_invoice`, one call for each stay, and only when the owner asks for it."""

    def invoice_from_listing(self, reservation: Reservation) -> list[InvoiceLine]:
        """The money lines of a reservation of this backend, built from what the listing
        returned for it (`Reservation.raw`) and with no further call: the same lines
        `get_invoice` gives for the same data. Empty when the listing gave no money."""
        ...

    def guest_total(self, reservation: Reservation) -> Decimal | None:
        """What the guest paid in total for a reservation of this backend, in the
        reservation's currency, when the listing said so; None when it did not.
        `Reservation.total_price` is no substitute: an adapter may fill it with another
        amount where the platform names no guest total."""
        ...


@dataclass(frozen=True)
class MoneyGroup:
    """One heading of a money breakdown: its amount, and the parts the platform names
    under it as (label, amount). A group can have a total and no parts."""

    title: str
    total: Decimal | None
    parts: tuple[tuple[str, Decimal], ...] = ()


@dataclass(frozen=True)
class MoneySide:
    """The money of a stay seen from one side: what the guest was charged, or what is
    left for the host."""

    total_label: str
    total: Decimal | None
    groups: tuple[MoneyGroup, ...] = ()


@dataclass(frozen=True)
class MoneyDetails:
    """The money of a stay as the platform breaks it down. A side it does not give is
    None."""

    currency: str
    host: MoneySide | None = None
    guest: MoneySide | None = None


@runtime_checkable
class ListsMoneyDetails(Protocol):
    """Optional, next to `RentalBackend`: a backend whose reservation listing says how
    the money of a stay is made up beyond the money lines: what the guest was charged,
    and the price of each night. Today: Hospitable."""

    def money_details(self, reservation: Reservation) -> MoneyDetails | None:
        """The breakdown of a reservation of this backend, from what the listing
        returned for it (`Reservation.raw`) and with no further call. None when the
        listing gave no money."""
        ...


@runtime_checkable
class SetsAvailability(Protocol):
    """Optional, next to `RentalBackend`: a backend on which a night can be closed by
    hand (blocked) and opened again. Today: Hospitable and Hostex."""

    def get_availability(self, start: date, end: date) -> list[CalendarDay]:
        """The nights of [start, end] on the calendar that `set_availability` writes
        to: of an entry only `day`, `available` and `reason` are used. Where that is
        the calendar of the prices, this is `get_calendar`."""
        ...

    def set_availability(self, days: list[date], available: bool) -> None:
        """Make these nights bookable (`available`) or close them. Only the
        availability is written: the price and the minimum stay of a night stay as
        they are. Errors as in `set_prices`."""
        ...


def money_details(backend: RentalBackend | None, reservation: Reservation) -> MoneyDetails | None:
    """The breakdown the listing gave for a reservation. None for a backend that has no
    such way, for a reservation another backend listed, and when the listing gave no
    money. No platform is asked."""
    if not isinstance(backend, ListsMoneyDetails) or reservation.backend != backend.name:
        return None
    return backend.money_details(reservation)


def invoice_from_listing(backend: RentalBackend, reservation: Reservation) -> list[InvoiceLine]:
    """The money lines the listing already gave for a reservation. Empty for a backend
    that has no such way, for a reservation another backend listed, and when the
    listing gave no money. No platform is asked."""
    if not isinstance(backend, ListsInvoices) or reservation.backend != backend.name:
        return []
    return list(backend.invoice_from_listing(reservation))


def guest_total(backend: RentalBackend | None, reservation: Reservation) -> Decimal | None:
    """What the guest paid in total, when the listing said so. None for a backend that
    has no such way, for a reservation another backend listed, and when the listing did
    not say. No platform is asked."""
    if not isinstance(backend, ListsInvoices) or reservation.backend != backend.name:
        return None
    return backend.guest_total(reservation)


def require(backend: RentalBackend, capability: str, feature: str) -> None:
    """Raise a clear 'not supported by <backend>' error when a capability is missing."""
    if not getattr(backend.capabilities(), capability):
        raise NotSupportedError(backend.name, feature)
