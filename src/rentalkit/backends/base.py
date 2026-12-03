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
    notes: dict[str, str] = field(default_factory=dict)  # caveats shown by `backend info`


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


def require(backend: RentalBackend, capability: str, feature: str) -> None:
    """Raise a clear 'not supported by <backend>' error when a capability is missing."""
    if not getattr(backend.capabilities(), capability):
        raise NotSupportedError(backend.name, feature)
