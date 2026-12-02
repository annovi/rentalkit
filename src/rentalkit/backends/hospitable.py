"""Hospitable Public API v2 adapter.

NOT VERIFIED against the official reference: developer.hospitable.com could not be read
when this was written. Every field name comes from "reported" shapes (community SDKs,
third-party OpenAPI descriptions). The mapping is deliberately tolerant
and must be checked with the spikes before it is trusted.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Generator, Iterator
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..config import HospitableConfig
from ..errors import (
    AttachmentUnavailableError,
    AuthError,
    BackendError,
    ConfigError,
    NotSupportedError,
)
from ..models import (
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
from ..secrets import HOSPITABLE_PAT, SecretStore
from .base import Capabilities, CredentialField
from .http import ApiClient, Throttle
from .util import chunks, classify_line, daterange, dec, parse_date, parse_dt, to_int

PAT_HELP = (
    "Create a Personal Access Token with read and write permissions in Hospitable "
    "(Apps > API access > Access tokens), then run `rentalkit auth setup --backend hospitable`."
)
_STATUS = {
    "accepted": ReservationStatus.confirmed,
    "confirmed": ReservationStatus.confirmed,
    "checkpoint": ReservationStatus.confirmed,
    "booking": ReservationStatus.confirmed,
    "request": ReservationStatus.request,
    "pending": ReservationStatus.request,
    "inquiry": ReservationStatus.request,
    "cancelled": ReservationStatus.cancelled,
    "canceled": ReservationStatus.cancelled,
    "declined": ReservationStatus.cancelled,
    "not accepted": ReservationStatus.cancelled,
    "expired": ReservationStatus.cancelled,
    "withdrawn": ReservationStatus.cancelled,
}
MAX_PAGES = 200
CALENDAR_CHUNK = 60
# A community SDK reports 2 messages per minute per reservation.
SEND_INTERVAL_SECONDS = 31.0
CENT = Decimal("0.01")


class _Bearer(httpx.Auth):
    def __init__(self, secrets: SecretStore) -> None:
        self._secrets = secrets

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        token = self._secrets.get(HOSPITABLE_PAT)
        if not token:
            raise AuthError("No Hospitable token stored. " + PAT_HELP)
        request.headers["Authorization"] = f"Bearer {token}"
        yield request


def _minor(value: Any) -> Decimal | None:
    """Money object {"amount": 15000, ...} in minor units -> Decimal euros."""
    if isinstance(value, dict):
        value = value.get("amount")
    amount = dec(value)
    return None if amount is None else (amount * CENT).quantize(CENT)


def _to_minor(value: Decimal) -> int:
    return int((value / CENT).to_integral_value())


class HospitableBackend:
    name = "hospitable"

    def __init__(
        self,
        config: HospitableConfig,
        *,
        currency: str,
        secrets: SecretStore,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._cfg = config
        self._currency = currency
        self._secrets = secrets
        self._send_throttle = Throttle(SEND_INTERVAL_SECONDS, sleep=sleep)
        self.client = ApiClient(
            backend=self.name, base_url=config.base_url, auth=_Bearer(secrets), sleep=sleep
        )

    def capabilities(self) -> Capabilities:
        unverified = "Field names are reported, not verified against the official reference."
        return Capabilities(
            set_prices=True,
            set_min_stay=False,
            read_messages=True,
            send_messages=True,
            mark_read=False,
            attachments=True,
            invoices=True,
            guest_country=False,
            notes={
                "general": "Adapter not live-tested. " + unverified,
                "set_prices": "Amounts are sent in cents (unverified). Hospitable's own dynamic "
                "pricing can overwrite pushed prices if it is enabled.",
                "set_min_stay": "Writing min stay is unverified, so it is disabled.",
                "mark_read": "No mark-read endpoint known; read state is kept locally.",
                "attachments": "Reported as a list with type and url on each message.",
                "guest_country": "No country field is known on the guest object.",
                "send_messages": "Sends are throttled to one per 31 s per reservation.",
            },
        )

    def credential_fields(self) -> list[CredentialField]:
        return [CredentialField("pat", "Hospitable Personal Access Token")]

    def login(self, values: dict[str, str]) -> None:
        self._secrets.set(HOSPITABLE_PAT, values["pat"].strip())
        status = self.check_auth()
        if not status.ok:
            self._secrets.delete(HOSPITABLE_PAT)
            raise AuthError("Hospitable rejected the token. " + PAT_HELP)

    def check_auth(self) -> AuthStatus:
        try:
            self.client.call("GET", "/properties", params={"per_page": 1})
        except AuthError as exc:
            return AuthStatus(backend=self.name, ok=False, detail=str(exc))
        return AuthStatus(backend=self.name, ok=True, detail="token accepted",
                          rate_limit=self.client.rate_limit)

    # ----------------------------------------------------------------------- reads

    def _paged(self, path: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
        page = 1
        while True:
            body = self.client.call("GET", path, params={**params, "page": page}) or {}
            data = body.get("data") or []
            if isinstance(data, dict):
                data = [data]
            yield from data
            meta = body.get("meta") or {}
            last_page = to_int(meta.get("last_page"), 0)
            has_next = bool((body.get("links") or {}).get("next"))
            if not data or (last_page and page >= last_page) or (not last_page and not has_next):
                return
            page += 1
            if page > MAX_PAGES:
                raise BackendError(f"hospitable returned more than {MAX_PAGES} pages for {path}")

    def _property(self) -> str:
        if not self._cfg.property_uuid:
            raise ConfigError(
                "[hospitable] property_uuid is not set. Run `rentalkit auth setup` to list the "
                "units and copy the id into the config file."
            )
        return self._cfg.property_uuid

    def list_units(self) -> list[Unit]:
        return [
            Unit(
                backend=self.name,
                id=str(p.get("id")),
                name=str(p.get("name") or p.get("public_name") or ""),
                property_id=str(p.get("id")),
                currency=p.get("currency"),
            )
            for p in self._paged("/properties", {"per_page": 100})
        ]

    def list_reservations(
        self, start: date, end: date, *, modified_since: datetime | None = None
    ) -> list[Reservation]:
        params = {
            "properties[]": self._property(),
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "include": "guest,financials",
            "per_page": 100,
        }
        result = [self._map_reservation(r) for r in self._paged("/reservations", params)]
        result = [r for r in result if r.arrival <= end and r.departure >= start]
        if modified_since is not None:
            # No server-side filter is known; filter on what the platform reports.
            result = [r for r in result if r.modified_at is None or r.modified_at >= modified_since]
        return result

    def _map_reservation(self, r: dict[str, Any]) -> Reservation:
        guests = r.get("guests") or {}
        guest = r.get("guest") or {}
        financials = r.get("financials") or {}
        current = (r.get("reservation_status") or {}).get("current") or {}
        raw_status = str(current.get("category") or r.get("status") or "").lower()
        first = (guest.get("first_name") or "").strip()
        last = (guest.get("last_name") or "").strip()
        total = _minor((financials.get("guest") or {}).get("total_price"))
        if total is None:
            total = _minor((financials.get("host") or {}).get("revenue"))
        country = guest.get("country_code") or guest.get("country")
        return Reservation(
            backend=self.name,
            backend_id=str(r.get("id")),
            airbnb_code=r.get("code") or r.get("platform_id") or None,
            status=_STATUS.get(raw_status, ReservationStatus.request),
            arrival=parse_date(r.get("arrival_date") or r.get("check_in")),
            departure=parse_date(r.get("departure_date") or r.get("check_out")),
            adults=to_int(guests.get("adult_count")),
            children=to_int(guests.get("child_count")),
            infants=to_int(guests["infant_count"]) if "infant_count" in guests else None,
            guest_name=f"{first} {last}".strip(),
            guest_first_name=first or None,
            guest_last_name=last or None,
            guest_country=str(country).upper() if country and len(str(country)) == 2 else None,
            channel=str(r.get("platform") or ""),
            total_price=total,
            currency=str(financials.get("currency") or self._currency),
            created_at=parse_dt(r.get("booking_date")),
            modified_at=parse_dt(r.get("updated_at")),
            raw=r,
        )

    def get_calendar(self, start: date, end: date) -> list[CalendarDay]:
        body = self.client.call(
            "GET",
            f"/properties/{self._property()}/calendar",
            params={"start_date": start.isoformat(), "end_date": end.isoformat()},
        ) or {}
        data = body.get("data") or {}
        days = data.get("days") if isinstance(data, dict) else data
        result: list[CalendarDay] = []
        for item in days or []:
            day = parse_date(item.get("date"))
            if not start <= day <= end:
                continue
            status = item.get("status") or {}
            available = status.get("available") if isinstance(status, dict) else None
            result.append(
                CalendarDay(
                    day=day,
                    price=_minor(item.get("price")),
                    min_stay=to_int(item["min_stay"]) if item.get("min_stay") else None,
                    available=available if isinstance(available, bool) else None,
                )
            )
        return sorted(result, key=lambda d: d.day)

    # ---------------------------------------------------------------------- writes

    def set_prices(self, ranges: list[PriceRange]) -> None:
        if any(r.min_stay is not None for r in ranges):
            raise NotSupportedError(self.name, "writing min stay")
        # `available` is left out on purpose: sending it could reopen blocked dates.
        dates = [
            {"date": day.isoformat(), "price": {"amount": _to_minor(r.price)}}
            for r in ranges
            for day in daterange(r.start, r.end)
        ]
        path = f"/properties/{self._property()}/calendar"
        for part in chunks(dates, CALENDAR_CHUNK):
            self.client.call("PUT", path, json={"dates": part})

    # -------------------------------------------------------------------- messages

    def _map_message(self, reservation_id: str, m: dict[str, Any]) -> Message:
        sender_type = str(m.get("sender_type") or "").lower()
        sender = {"guest": Sender.guest, "host": Sender.host}.get(sender_type, Sender.system)
        body = str(m.get("body") or "")
        created = m.get("created_at")
        # No message id is known in the API; derive a stable one.
        message_id = str(m.get("id") or "") or hashlib.sha1(
            f"{reservation_id}|{created}|{sender_type}|{body}".encode()
        ).hexdigest()[:16]
        attachments = [
            Attachment(
                backend=self.name,
                message_id=message_id,
                index=index,
                name=a.get("name"),
                mime_type=a.get("mime_type"),
                url=a.get("url"),
            )
            for index, a in enumerate(m.get("attachments") or [])
            if isinstance(a, dict)
        ]
        return Message(
            backend=self.name,
            id=message_id,
            reservation_id=reservation_id,
            sent_at=parse_dt(created),
            sender=sender,
            body=body,
            read=None,
            attachments=attachments,
            raw=m,
        )

    def list_messages(self, reservation_id: str) -> list[Message]:
        path = f"/reservations/{reservation_id}/messages"
        return [self._map_message(reservation_id, m) for m in self._paged(path, {})]

    def send_message(self, reservation_id: str, body: str) -> None:
        self._send_throttle.wait(reservation_id)
        self.client.call("POST", f"/reservations/{reservation_id}/messages", json={"body": body})

    def mark_read(self, message_ids: list[str]) -> None:
        raise NotSupportedError(self.name, "marking messages read")

    def fetch_attachment(self, attachment: Attachment) -> bytes:
        if not attachment.url:
            raise AttachmentUnavailableError(
                f"message {attachment.message_id} has no attachment link"
            )
        response = self.client.download(attachment.url)
        api_host = urlsplit(self._cfg.base_url).hostname
        if response.status_code in (401, 403) and urlsplit(attachment.url).hostname == api_host:
            # Only send the token to Hospitable's own API host, never to a CDN.
            token = self._secrets.get(HOSPITABLE_PAT) or ""
            response = self.client.download(
                attachment.url, headers={"Authorization": f"Bearer {token}"}
            )
        if response.status_code in (401, 403, 404, 410):
            raise AttachmentUnavailableError(
                f"attachment of message {attachment.message_id} is no longer downloadable "
                f"(HTTP {response.status_code})"
            )
        if response.status_code >= 400:
            raise BackendError(
                f"attachment download failed with HTTP {response.status_code} "
                f"(message {attachment.message_id})"
            )
        return response.content

    # -------------------------------------------------------------------- invoices

    def get_invoice(self, reservation_id: str) -> list[InvoiceLine]:
        body = self.client.call(
            "GET", f"/reservations/{reservation_id}", params={"include": "financials"}
        ) or {}
        financials = (body.get("data") or {}).get("financials") or {}
        currency = str(financials.get("currency") or self._currency)
        host = financials.get("host") or {}
        lines: list[InvoiceLine] = []

        def add(kind: InvoiceKind, description: str, value: Any) -> None:
            amount = _minor(value)
            if amount is not None:
                lines.append(InvoiceLine(kind=kind, description=description, amount=amount,
                                         currency=currency))

        add(InvoiceKind.accommodation, "Accommodation", host.get("accommodation"))
        for fee in host.get("guest_fees") or []:
            label = str(fee.get("label") or "Guest fee")
            add(classify_line(label, default=InvoiceKind.other), label, fee)
        for fee in host.get("host_fees") or []:
            add(InvoiceKind.host_fee, str(fee.get("label") or "Host fee"), fee)
        for tax in host.get("taxes") or []:
            add(InvoiceKind.tax, str(tax.get("label") or "Tax"), tax)
        add(InvoiceKind.payout, "Host revenue", host.get("revenue"))
        return lines
