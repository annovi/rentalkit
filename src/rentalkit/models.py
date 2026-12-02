"""Platform-neutral models. Nothing here knows about a backend's JSON."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator

from .countries import to_alpha3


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
