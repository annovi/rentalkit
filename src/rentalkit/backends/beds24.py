"""Beds24 API V2 adapter.

Field names follow the published OpenAPI spec (api.beds24.com/v2/apiV2.yaml, read on
2 Dec 2026). Not live-tested: see the README for what the spikes still have to confirm
(which field holds the Airbnb code, whether attachment content is really delivered).
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import time
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from ..config import Beds24Config
from ..errors import (
    AttachmentUnavailableError,
    AuthError,
    BackendError,
    ConfigError,
    NotSupportedError,
    WriteError,
    quoting,
)
from ..models import (
    Attachment,
    AuthStatus,
    CalendarDay,
    InvoiceKind,
    InvoiceLine,
    Message,
    PriceRange,
    RateLimitInfo,
    Reservation,
    ReservationStatus,
    Sender,
    Unit,
)
from ..secrets import BEDS24_REFRESH, BEDS24_TOKEN, SecretStore
from .base import CalendarDefaults, Capabilities, CredentialField
from .http import ApiClient
from .util import chunks, classify_line, daterange, dec, num, parse_date, parse_dt, to_int

log = logging.getLogger("rentalkit.beds24")

NEW_INVITE_HELP = (
    "Create a new invite code in Beds24 (Settings > Marketplace > API) with the scopes "
    "all:bookings, all:bookings-personal, all:bookings-financial, all:inventory, "
    "read:properties, then run `rentalkit auth setup --backend beds24`."
)
ALL_STATUSES = ["confirmed", "request", "new", "cancelled", "black", "inquiry"]
_STATUS = {
    "confirmed": ReservationStatus.confirmed,
    "new": ReservationStatus.confirmed,
    "request": ReservationStatus.request,
    "inquiry": ReservationStatus.request,
    "cancelled": ReservationStatus.cancelled,
    "black": ReservationStatus.blocked,
}
_SENDER = {"guest": Sender.guest, "host": Sender.host}
MAX_PAGES = 200
CALENDAR_CHUNK = 200
INVOICE_FROM = "2000-01-01"
# The oldest messages the API hands out: `maxAge` is documented as 1 to 999 days, and what
# happens without it is not.
MESSAGE_MAX_AGE_DAYS = 999
TOKEN_MARGIN_SECONDS = 300


def _decode_content(content: str) -> bytes | None:
    """An attachment sent inline as base64, or None when it is not that.

    Decoding is strict: a lenient decoder turns any text (a path, an error message) into
    a few bytes of junk that would then be filed as a document.
    """
    text = content.strip()
    if text.startswith("data:"):
        head, _, text = text.partition(",")
        if not head.endswith(";base64"):
            return None
    text = "".join(text.split()).replace("-", "+").replace("_", "/")
    text += "=" * (-len(text) % 4)
    try:
        return base64.b64decode(text, validate=True) or None
    except (binascii.Error, ValueError):
        return None


def _header(headers: httpx.Headers, *names: str) -> str | None:
    for name in names:
        value = headers.get(name)
        if value is not None:
            return value
    return None


def _parse_rate_limit(headers: httpx.Headers) -> RateLimitInfo | None:
    # The spec and the wiki name these headers differently; accept both.
    remaining = _header(headers, "x-fivemincreditlimit-remaining", "x-five-min-limit-remaining")
    if remaining is None:
        return None
    limit = _header(headers, "x-fivemincreditlimit", "x-five-min-limit")
    resets = _header(headers, "x-fivemincreditlimit-resetsin", "x-five-min-limit-resets-in")
    return RateLimitInfo(
        limit=to_int(float(limit)) if limit else None,
        remaining=to_int(float(remaining)),
        resets_in_seconds=to_int(float(resets)) if resets else None,
        window="credits per 5 minutes",
    )


def _retry_after(response: httpx.Response) -> float | None:
    resets = _header(
        response.headers, "x-fivemincreditlimit-resetsin", "x-five-min-limit-resets-in",
        "retry-after",
    )
    try:
        return float(resets) if resets is not None else None
    except ValueError:
        return None


class Beds24Backend:
    name = "beds24"

    def __init__(
        self,
        config: Beds24Config,
        *,
        currency: str,
        secrets: SecretStore,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cfg = config
        self._currency = currency
        self._secrets = secrets
        self._clock = clock
        self.client = ApiClient(
            backend=self.name,
            base_url=config.base_url,
            sleep=sleep,
            rate_limit_parser=_parse_rate_limit,
            retry_after=_retry_after,
        )

    # ------------------------------------------------------------------------ auth

    def capabilities(self) -> Capabilities:
        return Capabilities(
            set_prices=True,
            set_min_stay=True,
            read_messages=True,
            send_messages=True,
            mark_read=True,
            attachments=True,
            invoices=True,
            guest_country=True,
            notes={
                "set_prices": f"Writes slot {self._cfg.price_slot}; Airbnb picks the change up "
                "at the next price/availability update or within 24 hours.",
                "send_messages": "Works for OTA (Airbnb) bookings only.",
                "attachments": "The API spec delivers attachments inline on messages. Beds24's "
                "UI docs say Airbnb keeps one for about an hour. Not live-verified (spike S1).",
                "invoices": "The Airbnb expected payout is imported only when Channel Manager > "
                "Airbnb > Invoice is enabled in the control panel.",
                "auth": "Refresh tokens expire after 30 days unused: run a sync at least monthly.",
            },
        )

    def credential_fields(self) -> list[CredentialField]:
        return [CredentialField("invite_code", "Beds24 invite code (valid 24 hours)")]

    def login(self, values: dict[str, str]) -> None:
        response = self.client.request(
            "GET", "/authentication/setup", headers={"code": values["invite_code"].strip()}
        )
        if 400 <= response.status_code < 500:  # a fault of Beds24 says nothing about the code
            raise AuthError(
                "Beds24 rejected the invite code (codes expire after 24 hours and work once). "
                + NEW_INVITE_HELP
            )
        data = self.client.decode(response, "GET /authentication/setup") or {}
        if not data.get("refreshToken") or not data.get("token"):
            raise AuthError("Beds24 did not return a refresh token. " + NEW_INVITE_HELP)
        self._secrets.set(BEDS24_REFRESH, data["refreshToken"])
        self._save_token(data["token"], data.get("expiresIn"))

    def _save_token(self, token: str, expires_in: Any) -> None:
        expires_at = self._clock() + float(expires_in or 3600)
        self._secrets.set(BEDS24_TOKEN, json.dumps({"token": token, "expires_at": expires_at}))

    def _token(self, *, force: bool = False) -> str:
        """A valid access token. Getting one costs credits, so it is cached with its expiry."""
        if not force:
            cached = self._secrets.get(BEDS24_TOKEN)
            if cached:
                try:
                    data = json.loads(cached)
                    if float(data["expires_at"]) - self._clock() > TOKEN_MARGIN_SECONDS:
                        return str(data["token"])
                except (ValueError, KeyError, TypeError):
                    pass
        refresh = self._secrets.get(BEDS24_REFRESH)
        if not refresh:
            raise AuthError("No Beds24 credentials stored. " + NEW_INVITE_HELP)
        response = self.client.request(
            "GET", "/authentication/token", headers={"refreshToken": refresh}
        )
        if 400 <= response.status_code < 500:
            raise AuthError(
                "Beds24 refused the stored refresh token (they expire after 30 days unused). "
                + NEW_INVITE_HELP
            )
        data = self.client.decode(response, "GET /authentication/token") or {}
        if not data.get("token"):
            raise AuthError("Beds24 did not return an access token. " + NEW_INVITE_HELP)
        self._save_token(data["token"], data.get("expiresIn"))
        return str(data["token"])

    def _call(
        self, method: str, path: str, *, params: dict[str, Any] | None = None, json: Any = None
    ) -> Any:
        response = self.client.request(
            method, path, params=params, json=json, headers={"token": self._token()}
        )
        if response.status_code == 401:
            response = self.client.request(
                method, path, params=params, json=json, headers={"token": self._token(force=True)}
            )
        body = self.client.decode(response, f"{method} {path}")
        if isinstance(body, dict) and body.get("success") is False:
            # Beds24's own words, marked as a quote like those the shared client keeps.
            raise quoting(BackendError, f"beds24 API error on {method} {path}",
                          f": {body.get('error', '?')}")
        return body

    def _paged(self, path: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
        page = 1
        while True:
            query = dict(params)
            if page > 1:
                query["page"] = page
            body = self._call("GET", path, params=query) or {}
            yield from body.get("data") or []
            if not (body.get("pages") or {}).get("nextPageExists"):
                return
            page += 1
            if page > MAX_PAGES:
                raise BackendError(f"beds24 returned more than {MAX_PAGES} pages for {path}")

    def check_auth(self) -> AuthStatus:
        try:
            body = self._call("GET", "/authentication/details") or {}
        except AuthError as exc:
            return AuthStatus(backend=self.name, ok=False, detail=str(exc))
        token = body.get("token") or {}
        ok = bool(body.get("validToken"))
        return AuthStatus(
            backend=self.name,
            ok=ok,
            detail="token valid" if ok else "Beds24 reports the token as invalid. "
            + NEW_INVITE_HELP,
            scopes=[str(s) for s in token.get("scopes") or []],
            token_expires_in_seconds=to_int(token.get("expiresIn"), 0) or None,
            rate_limit=self.client.rate_limit,
        )

    # ----------------------------------------------------------------------- reads

    def list_units(self) -> list[Unit]:
        units: list[Unit] = []
        for prop in self._paged("/properties", {"includeAllRooms": True}):
            for room in prop.get("roomTypes") or []:
                units.append(
                    Unit(
                        backend=self.name,
                        id=str(room.get("id")),
                        name=f"{prop.get('name', '')} / {room.get('name', '')}".strip(" /"),
                        property_id=str(prop.get("id")),
                        currency=prop.get("currency"),
                    )
                )
        return units

    def _scope_params(self) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if self._cfg.property_id:
            params["propertyId"] = self._cfg.property_id
        if self._cfg.room_id:
            params["roomId"] = self._cfg.room_id
        return params

    def list_reservations(
        self, start: date, end: date, *, modified_since: datetime | None = None
    ) -> list[Reservation]:
        # The description says "arrival date before this" and "departure date after
        # this" without saying whether the day itself counts, so one more day is asked
        # for on each side and the stays that do not touch the window are dropped here.
        params: dict[str, Any] = {
            **self._scope_params(),
            "arrivalTo": (end + timedelta(days=1)).isoformat(),
            "departureFrom": (start - timedelta(days=1)).isoformat(),
            "status": ALL_STATUSES,
            "includeInvoiceItems": True,
        }
        if modified_since is not None:
            if modified_since.tzinfo is not None:
                modified_since = modified_since.astimezone(UTC)  # a naive value counts as UTC
            params["modifiedFrom"] = modified_since.strftime("%Y-%m-%dT%H:%M:%SZ")
        found = [self._map_booking(b) for b in self._paged("/bookings", params)]
        return [r for r in found if r.arrival <= end and r.departure >= start]

    def _map_booking(self, b: dict[str, Any]) -> Reservation:
        raw_status = str(b.get("status") or "").lower()
        status = _STATUS.get(raw_status)
        if status is None:
            log.warning("beds24 booking %s has unknown status %r; treated as request",
                        b.get("id"), raw_status)
            status = ReservationStatus.request
        first = (b.get("firstName") or "").strip()
        last = (b.get("lastName") or "").strip()
        country = (b.get("country2") or "").strip().upper() or None
        return Reservation(
            backend=self.name,
            backend_id=str(b.get("id")),
            # Unverified until spike S2: the spec does not say which field holds the code.
            airbnb_code=(b.get("apiReference") or b.get("reference") or None),
            status=status,
            arrival=parse_date(b.get("arrival")),
            departure=parse_date(b.get("departure")),
            adults=to_int(b.get("numAdult")),
            children=to_int(b.get("numChild")),
            guest_name=f"{first} {last}".strip(),  # `title` is the form of address
            guest_first_name=first or None,
            guest_last_name=last or None,
            guest_country=country,
            channel=str(b.get("channel") or b.get("apiSource") or ""),
            total_price=dec(b.get("price")),
            currency=self._currency,  # bookings carry no currency; it is the property's
            created_at=parse_dt(b.get("bookingTime")),
            modified_at=parse_dt(b.get("modifiedTime")),
            raw=b,
        )

    def _room_id(self) -> int:
        if not self._cfg.room_id:
            raise ConfigError(
                "[beds24] room_id is not set. Run `rentalkit auth setup` to list the units "
                "and copy the id into the config file."
            )
        return self._cfg.room_id

    def get_calendar(self, start: date, end: date) -> list[CalendarDay]:
        room_id = self._room_id()
        params = {
            "roomId": room_id,
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            # Without at least one include flag the calendar comes back empty.
            "includePrices": True,
            "includeMinStay": True,
            "includeNumAvail": True,
        }
        days: dict[date, CalendarDay] = {}
        for room in self._paged("/inventory/rooms/calendar", params):
            if to_int(room.get("roomId")) != room_id:
                continue
            for item in room.get("calendar") or []:
                avail = item.get("numAvail")
                for day in daterange(parse_date(item["from"]), parse_date(item["to"])):
                    if start <= day <= end:
                        days[day] = CalendarDay(
                            day=day,
                            price=dec(item.get(self._cfg.price_slot)),
                            min_stay=to_int(item["minStay"]) if item.get("minStay") else None,
                            available=None if avail is None else to_int(avail) > 0,
                        )
        return [days[day] for day in sorted(days)]

    # ---------------------------------------------------------------------- writes

    @staticmethod
    def _check_write(results: Any, what: str) -> None:
        """Each item of a POST answers separately; `success: false` may be partial."""
        items = results if isinstance(results, list) else [results]
        problems: list[str] = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            errors = item.get("errors") or []
            if item.get("success") is False or errors:
                texts = [
                    f"{e.get('field', '?')}: {e.get('message', '?')}" if isinstance(e, dict)
                    else str(e)
                    for e in errors
                ]
                problems.append(f"item {index + 1}: {'; '.join(texts) or 'no detail given'}")
        if problems:
            raise WriteError(
                f"beds24 reported problems for {len(problems)} of {len(items)} {what}: "
                + " | ".join(problems[:5])
                + ". Some changes may still have been applied; re-read before retrying."
            )

    def price_step(self) -> Decimal | None:
        return None  # the published description names no smallest amount

    def calendar_defaults(self) -> CalendarDefaults:
        raise NotSupportedError(self.name, "reading the default prices of the platform")

    def set_prices(self, ranges: list[PriceRange]) -> None:
        room_id = self._room_id()
        entries: list[dict[str, Any]] = []
        for r in ranges:
            entry: dict[str, Any] = {
                "from": r.start.isoformat(),
                "to": r.end.isoformat(),
                self._cfg.price_slot: num(r.price),
            }
            if r.min_stay is not None:
                entry["minStay"] = r.min_stay
            entries.append(entry)
        for part in chunks(entries, CALENDAR_CHUNK):
            body = [{"roomId": room_id, "calendar": part}]
            results = self._call("POST", "/inventory/rooms/calendar", json=body)
            self._check_write(results, "calendar writes")

    # -------------------------------------------------------------------- messages

    def _map_message(self, m: dict[str, Any]) -> Message:
        raw = dict(m)
        message_id = str(m.get("id"))
        attachments: list[Attachment] = []
        content = raw.pop("attachment", None)
        name = m.get("attachmentName")
        mime_type = m.get("attachmentMimeType")
        if content or name:
            attachment = Attachment(
                backend=self.name,
                message_id=message_id,
                index=0,
                name=name if isinstance(name, str) else None,
                mime_type=mime_type if isinstance(mime_type, str) else None,
            )
            if isinstance(content, str) and content.startswith(("http://", "https://")):
                # The API description calls this field base64 content; the control panel
                # shows attachments as links. Both are accepted.
                attachment.url = content
                raw["attachment"] = "<stripped: a link>"
            elif isinstance(content, str) and content:
                # Keep the document out of the raw JSON that goes to SQLite.
                attachment.inline_data = _decode_content(content)
                state = "" if attachment.inline_data is not None else ", not readable"
                raw["attachment"] = f"<stripped: {len(content)} base64 characters{state}>"
            elif content:
                raw["attachment"] = f"<stripped: {type(content).__name__}>"
            attachments.append(attachment)
        source = str(m.get("source") or "").lower()
        return Message(
            backend=self.name,
            id=message_id,
            reservation_id=str(m.get("bookingId")),
            sent_at=parse_dt(m.get("time")),
            sender=_SENDER.get(source, Sender.system),
            body=str(m.get("message") or ""),
            read=m.get("read") if isinstance(m.get("read"), bool) else None,
            attachments=attachments,
            raw=raw,
        )

    def list_messages(self, reservation_id: str) -> list[Message]:
        params = {"bookingId": to_int(reservation_id), "maxAge": MESSAGE_MAX_AGE_DAYS}
        return [self._map_message(m) for m in self._paged("/bookings/messages", params)]

    def send_message(self, reservation_id: str, body: str) -> None:
        results = self._call(
            "POST",
            "/bookings/messages",
            json=[{"bookingId": to_int(reservation_id), "message": body}],
        )
        self._check_write(results, "messages")

    def mark_read(self, message_ids: list[str]) -> None:
        if not message_ids:
            return
        results = self._call(
            "POST",
            "/bookings/messages",
            json=[{"id": to_int(message_id), "read": True} for message_id in message_ids],
        )
        self._check_write(results, "read markers")

    def fetch_attachment(self, attachment: Attachment) -> bytes:
        if attachment.inline_data:
            return attachment.inline_data
        if attachment.url:
            return self._download(attachment)
        # No content at hand (a stored row): ask for that one message again.
        params = {"id": to_int(attachment.message_id), "maxAge": MESSAGE_MAX_AGE_DAYS}
        for m in self._paged("/bookings/messages", params):
            mapped = self._map_message(m)
            if mapped.id != attachment.message_id:
                continue  # never file another message's picture under this one
            for candidate in mapped.attachments:
                if candidate.index != attachment.index:
                    continue
                if candidate.inline_data:
                    return candidate.inline_data
                if candidate.url:
                    return self._download(candidate)
                raise AttachmentUnavailableError(
                    f"beds24 names an attachment for message {attachment.message_id} but "
                    "sends no readable content for it")
        raise AttachmentUnavailableError(
            f"beds24 no longer returns the attachment of message {attachment.message_id}"
        )

    def _download(self, attachment: Attachment) -> bytes:
        response = self.client.download(attachment.url or "")
        status = response.status_code
        if status in (401, 403, 404, 410):
            raise AttachmentUnavailableError(
                f"the link of message {attachment.message_id} answered HTTP {status}: it has "
                "expired or was withdrawn"
            )
        if status >= 400:
            raise BackendError(
                f"attachment download failed with HTTP {status} (message {attachment.message_id})"
            )
        return response.content

    # -------------------------------------------------------------------- invoices

    def get_invoice(self, reservation_id: str) -> list[InvoiceLine]:
        # "By default only upcoming bookings will be returned": whether asking by id
        # lifts that is not said, so a date far in the past is given as well.
        params = {
            "id": to_int(reservation_id),
            "departureFrom": INVOICE_FROM,
            "includeInvoiceItems": True,
            "status": ALL_STATUSES,
        }
        lines: list[InvoiceLine] = []
        found = False
        for booking in self._paged("/bookings", params):
            if str(booking.get("id")) != str(to_int(reservation_id)):
                continue
            found = True
            for item in booking.get("invoiceItems") or []:
                description = str(item.get("description") or "")
                amount = dec(item.get("lineTotal"))
                if amount is None:
                    quantity = dec(item.get("qty"))  # may be 0 or negative; 1 when missing
                    amount = (dec(item.get("amount")) or 0) * (1 if quantity is None
                                                               else quantity)
                # The `type` of an item says whether it is a charge or a payment; its
                # wording only decides what kind of charge, or which payment is the payout.
                kind = classify_line(description, default=InvoiceKind.other)
                if str(item.get("type") or "").lower() == "payment":
                    kind = kind if kind is InvoiceKind.payout else InvoiceKind.payment
                elif kind is InvoiceKind.payout:
                    kind = InvoiceKind.other
                lines.append(
                    InvoiceLine(kind=kind, description=description, amount=amount,
                                currency=self._currency)
                )
        if not found:
            raise BackendError(
                f"beds24 did not return booking {reservation_id}: it may have been deleted "
                "there"
            )
        return lines
