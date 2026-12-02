"""Platform-neutral models. Nothing here knows about a backend's JSON."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class ReservationStatus(StrEnum):
    confirmed = "confirmed"
    cancelled = "cancelled"
    request = "request"
    blocked = "blocked"


class Sender(StrEnum):
    guest = "guest"
    host = "host"
    system = "system"


class InvoiceKind(StrEnum):
    accommodation = "accommodation"
    cleaning = "cleaning"
    host_fee = "host_fee"
    tax = "tax"
    payout = "payout"
    other = "other"


class Unit(BaseModel):
    backend: str
    id: str
    name: str
    property_id: str | None = None
    currency: str | None = None


class RateLimitInfo(BaseModel):
    limit: int | None = None
    remaining: int | None = None
    resets_in_seconds: int | None = None
    window: str = ""


class AuthStatus(BaseModel):
    backend: str
    ok: bool
    detail: str = ""
    scopes: list[str] = Field(default_factory=list)
    token_expires_in_seconds: int | None = None
    rate_limit: RateLimitInfo | None = None


class Reservation(BaseModel):
    backend: str
    backend_id: str
    airbnb_code: str | None = None
    status: ReservationStatus
    arrival: date
    departure: date
    adults: int = 0
    children: int = 0
    infants: int | None = None
    guest_name: str = ""
    guest_first_name: str | None = None
    guest_last_name: str | None = None
    guest_country: str | None = None
    channel: str = ""
    total_price: Decimal | None = None
    currency: str = "EUR"
    created_at: datetime | None = None
    modified_at: datetime | None = None
    raw: dict[str, Any] = Field(default_factory=dict, repr=False)

    @property
    def key(self) -> str:
        """Stable long-term key: the Airbnb code when there is one."""
        return self.airbnb_code or f"{self.backend}:{self.backend_id}"

    @property
    def nights(self) -> int:
        return max((self.departure - self.arrival).days, 0)

    @property
    def guests(self) -> int:
        """Adults plus children. Infants are not counted."""
        return self.adults + self.children

    @property
    def first_name(self) -> str:
        if self.guest_first_name:
            return self.guest_first_name
        return self.guest_name.split()[0] if self.guest_name.split() else ""

    @property
    def last_name(self) -> str:
        if self.guest_last_name:
            return self.guest_last_name
        return self.guest_name.split()[-1] if self.guest_name.split() else ""


class Attachment(BaseModel):
    backend: str
    message_id: str
    index: int = 0
    name: str | None = None
    mime_type: str | None = None
    url: str | None = None
    # Content delivered inline by the backend. Never serialised, never stored in SQLite.
    inline_data: bytes | None = Field(default=None, exclude=True, repr=False)


class Message(BaseModel):
    backend: str
    id: str
    reservation_id: str
    sent_at: datetime | None = None
    sender: Sender
    body: str = Field(default="", repr=False)
    read: bool | None = None  # read state on the platform; None when it is not exposed
    local_read: bool = False  # read state kept in SQLite
    attachments: list[Attachment] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict, repr=False)


class InvoiceLine(BaseModel):
    kind: InvoiceKind
    description: str
    amount: Decimal
    currency: str


class PriceRange(BaseModel):
    start: date
    end: date  # inclusive: the last night at this price
    price: Decimal
    min_stay: int | None = None  # None = leave unchanged


class CalendarDay(BaseModel):
    day: date
    price: Decimal | None = None
    min_stay: int | None = None
    available: bool | None = None
