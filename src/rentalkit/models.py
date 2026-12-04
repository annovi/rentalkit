"""Platform-neutral models. Nothing here knows about a backend's JSON."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from .countries import to_alpha3


class ReservationStatus(StrEnum):
    confirmed = "confirmed"
    cancelled = "cancelled"
    request = "request"
    blocked = "blocked"


# Id prefix of a message that was sent and is not in the platform's conversation yet.
PENDING_PREFIX = "sent-"


class Sender(StrEnum):
    guest = "guest"
    host = "host"
    system = "system"
    # Sent to the guest in the host's name by an automation (a scheduled message, an
    # automatic reply): part of the conversation, but not the host's own answer.
    automatic = "automatic"


class InvoiceKind(StrEnum):
    accommodation = "accommodation"
    cleaning = "cleaning"
    host_fee = "host_fee"
    tax = "tax"
    payout = "payout"
    # Money received against the charges (a card payment, a transfer): shown, never
    # added to them.
    payment = "payment"
    other = "other"


class DocumentType(StrEnum):
    passport = "passport"
    id_card = "id_card"
    driving_licence = "driving_licence"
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
    # Ids this same message was stored under by an earlier version of the adapter. The
    # store moves what it holds under one of them to `id`, so nothing shows up twice.
    previous_ids: list[str] = Field(default_factory=list, exclude=True, repr=False)
    # The previous id was shared with another message, so a picture stored under it may
    # belong to either: such pictures are fetched again and matched by their content.
    previous_shared: bool = Field(default=False, exclude=True, repr=False)
    raw: dict[str, Any] = Field(default_factory=dict, repr=False)

    @property
    def pending(self) -> bool:
        """Sent from here, and no reading of the conversation has shown it yet."""
        return self.id.startswith(PENDING_PREFIX)

    @property
    def unconfirmed(self) -> bool:
        """Pending, and a reading of the conversation minutes after it was sent did not
        show it, or the conversation could not be read since (see `unchecked`): it may
        not have reached the guest."""
        return self.pending and bool(self.raw.get("unconfirmed"))

    @property
    def unchecked(self) -> bool:
        """Not confirmed because its conversation could not be read at all since it was
        sent: nothing is known about it, not even that the conversation lacks it."""
        return self.unconfirmed and bool(self.raw.get("unread"))


class InvoiceLine(BaseModel):
    kind: InvoiceKind
    description: str
    amount: Decimal
    currency: str


class CleaningLine(BaseModel):
    """One line of the cleaner's statement: a day of cleaning and what is charged for it."""

    day: date
    amount: Decimal
    guests: int | None = None  # the number of guests the statement itself gives, if any
    note: str = ""
    # An amount written as a sum ("60+15": a fixed part and a part for the guests), as it
    # was written, so that the statement goes out the way it came in.
    parts: str | None = None


class CleaningStatement(BaseModel):
    """The lines of one month, as they were handed in."""

    month: str  # YYYY-MM
    currency: str
    lines: list[CleaningLine] = Field(default_factory=list)
    stated_total: Decimal | None = None  # the total the statement itself gives, if any
    source: str = "csv"  # csv, picture or typed
    imported_at: datetime | None = None

    @property
    def total(self) -> Decimal:
        """What the lines add up to."""
        return sum((line.amount for line in self.lines), Decimal("0"))


class PriceRange(BaseModel):
    start: date
    end: date  # inclusive: the last night at this price
    price: Decimal
    min_stay: int | None = None  # None = leave unchanged


# The fields a price file can have a column for (see `services.prices.read_price_file`).
PRICE_FILE_FIELDS = ("start_date", "end_date", "date", "price", "weekend_price", "min_stay",
                     "name", "moves")
# How a period moves to another year: with its dates, with Easter, or to the weekday its
# first night had (see `services.periods.move`).
MOVES = ("date", "easter", "weekday")
PERIOD_NAME_LIMIT = 80
# The minimum stays a price file can say, the smallest and the largest.
MIN_STAY_LIMITS = (1, 30)


def weekend_night(day: date) -> bool:
    """Whether the night that begins on this date is one of the two that take the weekend
    price: the night of Friday and the night of Saturday."""
    return day.weekday() in (4, 5)


def name_key(name: str) -> str:
    """What the names of periods are compared by: no regard to case and surrounding
    blanks."""
    return name.strip().casefold()


class PricePeriod(BaseModel):
    """A run of nights the owner prices as one: a name, a price for the nights from Sunday
    to Thursday and, where it differs, one for the nights of Friday and Saturday."""

    start: date
    end: date  # inclusive: the last night of the period
    price: Decimal  # per night; with a weekend price: the nights from Sunday to Thursday
    weekend_price: Decimal | None = None  # the nights of Friday and Saturday; None = `price`
    min_stay: int | None = None  # None = leave unchanged
    name: str = ""
    moves: str = "date"  # one of MOVES

    @field_validator("moves")
    @classmethod
    def _moves(cls, value: str) -> str:
        if value not in MOVES:
            raise ValueError(f"moves must be one of {', '.join(MOVES)}")
        return value

    @model_validator(mode="after")
    def _ordered(self) -> PricePeriod:
        if self.end < self.start:
            raise ValueError("the last night is before the first")
        return self

    @property
    def nights(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def year(self) -> int:
        """The year a period is listed under: the year of its first night."""
        return self.start.year

    def price_on(self, day: date) -> Decimal:
        """What the night that begins on `day` costs in this period."""
        if self.weekend_price is not None and weekend_night(day):
            return self.weekend_price
        return self.price


class SavedPeriod(PricePeriod):
    """A period as the store keeps it."""

    id: int
    origin: str  # how it got there: push | file | calendar
    saved_at: datetime

    def period(self) -> PricePeriod:
        """The period alone, without what the store adds to it."""
        return PricePeriod(start=self.start, end=self.end, price=self.price,
                           weekend_price=self.weekend_price, min_stay=self.min_stay,
                           name=self.name, moves=self.moves)


class PriceVersion(BaseModel):
    """What a night cost from one moment on, as the price history keeps it: a row is
    added whenever a night is seen or written with another price or minimum stay."""

    id: int
    backend: str
    night: date
    price: Decimal
    min_stay: int | None = None
    seen_at: datetime  # when the night was first seen or written with these values
    source: str  # "calendar" (read from the platform) or the origin of a write
    audit_id: int | None = None  # the audit record of the write it belongs to


class CalendarDay(BaseModel):
    day: date
    price: Decimal | None = None
    min_stay: int | None = None
    available: bool | None = None
    # Why the night cannot be booked, where the platform says so: "reserved" or
    # "blocked". None for a night that can be booked and for a platform that only says
    # whether it can.
    reason: str | None = None


class Guest(BaseModel):
    """One person staying. Personal data: stored encrypted, never logged."""

    surname: str = Field(default="", repr=False)
    given_names: str = Field(default="", repr=False)
    sex: str = ""  # "M", "F" or ""
    birth_date: date | None = Field(default=None, repr=False)
    birth_country: str = ""  # ISO 3166-1 alpha-3
    birth_place: str = Field(default="", repr=False)  # town
    nationality: str = ""  # ISO 3166-1 alpha-3
    # Sub-national code (province, state...) for residents of the property's own country.
    residence_region: str = ""
    document_type: str = ""  # a DocumentType value, or ""
    document_number: str = Field(default="", repr=False)
    document_country: str = ""  # issuing state, ISO 3166-1 alpha-3
    document_place: str = Field(default="", repr=False)  # issuing town, where one is asked for
    document_expiry: date | None = None

    @field_validator("surname", "given_names", "birth_place", "document_place",
                     "document_number", mode="before")
    @classmethod
    def _text(cls, value: Any) -> str:
        return " ".join(str(value or "").split())

    @field_validator("birth_date", "document_expiry", mode="before")
    @classmethod
    def _blank_date(cls, value: Any) -> Any:
        return None if value == "" else value

    @field_validator("sex", mode="before")
    @classmethod
    def _sex(cls, value: Any) -> str:
        text = str(value or "").strip().upper()
        if text not in ("", "M", "F"):
            raise ValueError("sex must be M, F or empty")
        return text

    @field_validator("birth_country", "nationality", "document_country", mode="before")
    @classmethod
    def _country(cls, value: Any) -> str:
        return to_alpha3(str(value or ""))

    @field_validator("residence_region", mode="before")
    @classmethod
    def _region(cls, value: Any) -> str:
        return str(value or "").strip().upper()

    @field_validator("document_type", mode="before")
    @classmethod
    def _document_type(cls, value: Any) -> str:
        text = str(value or "").strip()
        return DocumentType(text).value if text else ""

    @property
    def anonymous(self) -> bool:
        """True when no identifying field is left (only what statistics need)."""
        return not (self.surname or self.given_names or self.birth_date
                    or self.document_number)

    def statistics_only(self) -> Guest:
        """A copy that keeps only the fields a head count by origin needs."""
        return Guest(nationality=self.nationality, residence_region=self.residence_region)
