"""Smoobu adapter.

Authentication (HMAC signing) follows docs.smoobu.com as read on 2 Dec 2026; the legacy
`Api-Key` header is past its sunset date and is not implemented. Endpoint shapes are
partly from a summary of the docs and are not live-tested.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import re
import time
import uuid
from collections.abc import Callable, Generator, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, quote

import httpx

from ..config import SmoobuConfig
from ..errors import AuthError, BackendError, ConfigError, NotSupportedError, WriteError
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
from ..secrets import SMOOBU_KEY, SMOOBU_SECRET, SecretStore
from .base import CalendarDefaults, Capabilities, CredentialField
from .http import ApiClient
from .util import classify_line, dec, num, parse_date, parse_dt, to_int

KEY_HELP = (
    "Create an API key and secret in Smoobu (Settings > Advanced > API Keys) with the "
    "Guest Data (PII) option ticked, then run `rentalkit auth setup --backend smoobu`. "
    "The secret is shown only once."
)
# What a read may answer when it is worth trying again. A plain 500 is not among them:
# the reference uses it for a wrong request ("Apartment not found for this user").
RETRY_STATUSES = frozenset({502, 503, 504})
MAX_PAGES = 200
# Smoobu's `from`/`to` filter semantics are not documented precisely; fetch a wider
# window and filter on the stay dates here.
WINDOW_PAD_DAYS = 45
_PRICE_KINDS = {
    "baseprice": InvoiceKind.accommodation,
    "additionalguestfee": InvoiceKind.accommodation,
    "additionalchildfee": InvoiceKind.accommodation,
    "cleaningfee": InvoiceKind.cleaning,
    "citytax": InvoiceKind.tax,
    "tax": InvoiceKind.tax,
    "commission": InvoiceKind.host_fee,
    "channelcommission": InvoiceKind.host_fee,
}


# ----------------------------------------------------------------------- signing


def _plain_text(markup: Any) -> str:
    """The text of an HTML message body: tags dropped, line breaks kept."""
    if not isinstance(markup, str) or not markup:
        return ""
    text = re.sub(r"(?i)<\s*(br|/p|/div|/li|/tr|/h[1-6])\b[^>]*>", "\n", markup)
    text = html.unescape(re.sub(r"<[^>]*>", "", text))
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def canonical_query(query: str) -> str:
    """Sort parameters alphabetically and percent-encode per RFC 3986.

    A space becomes %20 (not +) and [] becomes %5B%5D, as the Smoobu docs require.
    """
    pairs = parse_qsl(query, keep_blank_values=True)
    encoded = sorted((quote(k, safe=""), quote(v, safe="")) for k, v in pairs)
    return "&".join(f"{k}={v}" for k, v in encoded)


def build_query(params: list[tuple[str, Any]]) -> str:
    encoded = sorted((quote(str(k), safe=""), quote(str(v), safe="")) for k, v in params)
    return "&".join(f"{k}={v}" for k, v in encoded)


def canonical_string(
    method: str, path: str, query: str, timestamp: str, nonce: str, body: bytes, api_key: str
) -> str:
    body_hash = hashlib.sha256(body).hexdigest()
    return "\n".join(
        [method.upper(), path, canonical_query(query), timestamp, nonce, body_hash, api_key]
    )


def sign(secret: str, canonical: str) -> str:
    digest = hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


class SmoobuAuth(httpx.Auth):
    requires_request_body = True

    def __init__(
        self,
        secrets: SecretStore,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        nonce: Callable[[], str] = lambda: str(uuid.uuid4()),
    ) -> None:
        self._secrets = secrets
        self._now = now
        self._nonce = nonce

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        key = self._secrets.get(SMOOBU_KEY)
        secret = self._secrets.get(SMOOBU_SECRET)
        if not key or not secret:
            raise AuthError("No Smoobu API key and secret stored. " + KEY_HELP)
        timestamp = self._now().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        nonce = self._nonce()
        path = request.url.raw_path.split(b"?", 1)[0].decode()
        canonical = canonical_string(
            request.method, path, request.url.query.decode(), timestamp, nonce,
            request.content, key,
        )
        request.headers["X-API-Key"] = key
        request.headers["X-Timestamp"] = timestamp
        request.headers["X-Nonce"] = nonce
        request.headers["X-Signature"] = sign(secret, canonical)
        yield request


# ----------------------------------------------------------------------- adapter


def _parse_rate_limit(headers: httpx.Headers) -> RateLimitInfo | None:
    remaining = headers.get("x-ratelimit-remaining")
    if remaining is None:
        return None
    limit = headers.get("x-ratelimit-limit")
    return RateLimitInfo(
        limit=to_int(limit) if limit else None,
        remaining=to_int(remaining),
        window="requests per minute",
    )


def _retry_after(response: httpx.Response) -> float | None:
    # Documented as the window expiry given as a Unix timestamp, not as seconds.
    value = response.headers.get("x-ratelimit-retry-after") or response.headers.get("retry-after")
    try:
        number = float(value) if value is not None else None
    except ValueError:
        return None
    if number is None:
        return None
    return max(number - time.time(), 1.0) if number > 1_000_000_000 else number


class SmoobuBackend:
    name = "smoobu"

    def __init__(
        self,
        config: SmoobuConfig,
        *,
        currency: str,
        secrets: SecretStore,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._cfg = config
        self._currency = currency
        self._secrets = secrets
        self.client = ApiClient(
            backend=self.name,
            base_url=config.base_url,
            auth=SmoobuAuth(secrets),
            sleep=sleep,
            rate_limit_parser=_parse_rate_limit,
            retry_after=_retry_after,
            retry_statuses=RETRY_STATUSES,
        )

    def capabilities(self) -> Capabilities:
        return Capabilities(
            set_prices=True,
            set_min_stay=True,
            read_messages=True,
            send_messages=True,
            mark_read=False,
            attachments=False,
            invoices=True,
            guest_country=False,
            notes={
                "general": "Adapter not live-tested; request signing follows the Smoobu docs.",
                "attachments": "No attachment field is documented on Smoobu messages.",
                "read_messages": "No time is documented on a message: where none comes, "
                "the order of the conversation decides what is unanswered.",
                "send_messages": "The text is sent as it is; the reference takes HTML or "
                "plain text and does not say how it tells them apart.",
                "mark_read": "No mark-read endpoint is documented; read state is kept locally.",
                "invoices": "Partial: price elements only (base price, cleaning fee, ...). "
                "An element that is included in another one is taken off that one.",
                "guest_country": "Not in the reservation list; would need the guest endpoint.",
                "auth": "Keys unused for more than 90 days are switched off.",
            },
        )

    def credential_fields(self) -> list[CredentialField]:
        return [
            CredentialField("api_key", "Smoobu API key"),
            CredentialField("api_secret", "Smoobu API secret"),
        ]

    def login(self, values: dict[str, str]) -> None:
        self._secrets.set(SMOOBU_KEY, values["api_key"].strip())
        self._secrets.set(SMOOBU_SECRET, values["api_secret"].strip())
        status = self.check_auth()
        if not status.ok:
            self._secrets.delete(SMOOBU_KEY)
            self._secrets.delete(SMOOBU_SECRET)
            raise AuthError(
                "Smoobu rejected the key and secret (a 401 can also mean the clock of this "
                "machine is more than 5 minutes off). " + KEY_HELP
            )

    def _call(self, method: str, path: str, *, query: list[tuple[str, Any]] | None = None,
              json: Any = None) -> Any:
        # The query string is built here, already in canonical form, so what is signed is
        # exactly what is sent.
        url = f"{path}?{build_query(query)}" if query else path
        return self.client.call(method, url, json=json)

    def check_auth(self) -> AuthStatus:
        try:
            body = self._call("GET", "/api/me") or {}
        except AuthError as exc:
            return AuthStatus(backend=self.name, ok=False, detail=str(exc))
        return AuthStatus(
            backend=self.name,
            ok=True,
            detail=f"signed request accepted (account id {body.get('id', '?')})",
            rate_limit=self.client.rate_limit,
        )

    # ----------------------------------------------------------------------- reads

    def _apartment(self) -> int:
        if not self._cfg.apartment_id:
            raise ConfigError(
                "[smoobu] apartment_id is not set. Run `rentalkit auth setup` to list the "
                "units and copy the id into the config file."
            )
        return self._cfg.apartment_id

    def list_units(self) -> list[Unit]:
        body = self._call("GET", "/api/apartments") or {}
        return [
            Unit(backend=self.name, id=str(a.get("id")), name=str(a.get("name") or ""),
                 property_id=str(a.get("id")))
            for a in body.get("apartments") or []
        ]

    def _paged(self, path: str, query: list[tuple[str, Any]], key: str) -> Iterator[dict[str, Any]]:
        page = 1
        while True:
            body = self._call("GET", path, query=[*query, ("page", page)]) or {}
            yield from body.get(key) or []
            if page >= to_int(body.get("page_count"), 1):
                return
            page += 1
            if page > MAX_PAGES:
                raise BackendError(f"smoobu returned more than {MAX_PAGES} pages for {path}")

    def list_reservations(
        self, start: date, end: date, *, modified_since: datetime | None = None
    ) -> list[Reservation]:
        query: list[tuple[str, Any]] = [
            ("from", (start - timedelta(days=WINDOW_PAD_DAYS)).isoformat()),
            ("to", end.isoformat()),
            ("showCancellation", "true"),
            ("excludeBlocked", "false"),
            ("pageSize", 100),
        ]
        if self._cfg.apartment_id:
            query.append(("apartmentId", self._cfg.apartment_id))
        result = [self._map_booking(b) for b in self._paged("/api/reservations", query, "bookings")]
        result = [r for r in result if r.arrival <= end and r.departure >= start]
        if modified_since is not None:
            result = [r for r in result if r.modified_at is None or r.modified_at >= modified_since]
        return result

    def _map_booking(self, b: dict[str, Any]) -> Reservation:
        kind = str(b.get("type") or "").lower()
        if b.get("is-blocked-booking"):
            status = ReservationStatus.blocked
        elif "cancel" in kind:
            status = ReservationStatus.cancelled
        else:
            status = ReservationStatus.confirmed
        first = (b.get("firstname") or "").strip()
        last = (b.get("lastname") or "").strip()
        name = (b.get("guest-name") or f"{first} {last}").strip()
        channel = b.get("channel") or {}
        return Reservation(
            backend=self.name,
            backend_id=str(b.get("id")),
            airbnb_code=b.get("reference-id") or None,
            status=status,
            arrival=parse_date(b.get("arrival")),
            departure=parse_date(b.get("departure")),
            adults=to_int(b.get("adults")),
            children=to_int(b.get("children")),
            guest_name=name,
            guest_first_name=first or None,
            guest_last_name=last or None,
            guest_country=None,
            channel=str(channel.get("name") or "") if isinstance(channel, dict) else "",
            total_price=dec(b.get("price")),
            currency=self._currency,
            created_at=parse_dt(b.get("created-at")),
            modified_at=parse_dt(b.get("modifiedAt") or b.get("modified-at")),
            raw=b,
        )

    def get_calendar(self, start: date, end: date) -> list[CalendarDay]:
        apartment = self._apartment()
        body = self._call(
            "GET",
            "/api/rates",
            query=[("start_date", start.isoformat()), ("end_date", end.isoformat()),
                   ("apartments[]", apartment)],
        ) or {}
        per_date = (body.get("data") or {}).get(str(apartment)) or {}
        result: list[CalendarDay] = []
        for text, item in per_date.items():
            day = parse_date(text)
            if not start <= day <= end:
                continue
            available = item.get("available")
            result.append(
                CalendarDay(
                    day=day,
                    price=dec(item.get("price")),
                    min_stay=to_int(item["min_length_of_stay"])
                    if item.get("min_length_of_stay") else None,
                    available=None if available is None else bool(to_int(available)),
                )
            )
        return sorted(result, key=lambda d: d.day)

    # ---------------------------------------------------------------------- writes

    def price_step(self) -> Decimal | None:
        return None  # the documentation names no smallest amount

    def calendar_defaults(self) -> CalendarDefaults:
        raise NotSupportedError(self.name, "reading the default prices of the platform")

    def set_prices(self, ranges: list[PriceRange]) -> None:
        operations: list[dict[str, Any]] = []
        for r in ranges:
            operation: dict[str, Any] = {
                "dates": [f"{r.start.isoformat()}:{r.end.isoformat()}"],
                "daily_price": num(r.price),
            }
            if r.min_stay is not None:
                operation["min_length_of_stay"] = r.min_stay
            operations.append(operation)
        body = self._call(
            "POST", "/api/rates", json={"apartments": [self._apartment()], "operations": operations}
        )
        if isinstance(body, dict) and body.get("success") is False:
            raise WriteError("smoobu did not accept the rate update; re-read before retrying.")

    # -------------------------------------------------------------------- messages

    def _map_message(self, reservation_id: str, m: dict[str, Any]) -> Message:
        kind = to_int(m.get("type"), 0)
        sender = {1: Sender.guest, 2: Sender.host}.get(kind, Sender.system)
        sent = m.get("createdAt") or m.get("created-at") or m.get("created_at") or m.get("date")
        message_id = str(m.get("id"))
        attachments = [
            Attachment(backend=self.name, message_id=message_id, index=index,
                       name=a.get("name"), url=a.get("url"))
            for index, a in enumerate(m.get("attachments") or [])
            if isinstance(a, dict)
        ]
        return Message(
            backend=self.name,
            id=message_id,
            reservation_id=reservation_id,
            sent_at=parse_dt(sent),
            sender=sender,
            # The reference names the HTML field both ways, and its own sample has a
            # message whose plain text is empty.
            body=(str(m.get("message") or "").strip() and str(m["message"]))
            or _plain_text(m.get("messageHtml") or m.get("htmlMessage")),
            read=None,
            attachments=attachments,
            raw=m,
        )

    def list_messages(self, reservation_id: str) -> list[Message]:
        path = f"/api/reservations/{reservation_id}/messages"
        query: list[tuple[str, Any]] = [("onlyRelatedToGuest", "true")]
        return [self._map_message(reservation_id, m) for m in self._paged(path, query, "messages")]

    def send_message(self, reservation_id: str, body: str) -> None:
        self._call(
            "POST",
            f"/api/reservations/{reservation_id}/messages/send-message-to-guest",
            json={"subject": "", "messageBody": body},
        )

    def mark_read(self, message_ids: list[str]) -> None:
        raise NotSupportedError(self.name, "marking messages read")

    def fetch_attachment(self, attachment: Attachment) -> bytes:
        raise NotSupportedError(self.name, "downloading guest attachments")

    # -------------------------------------------------------------------- invoices

    def get_invoice(self, reservation_id: str) -> list[InvoiceLine]:
        body = self._call("GET", f"/api/reservations/{reservation_id}/price-elements") or {}
        elements = [e for e in body.get("priceElements") or [] if isinstance(e, dict)]
        # `priceIncludedInId` names the element whose amount already holds this one:
        # that much is taken off the holder, so the lines add up to what was charged.
        ids = {str(e["id"]) for e in elements if e.get("id") is not None}
        held: dict[str, Decimal] = {}
        for element in elements:
            holder = element.get("priceIncludedInId")
            amount = dec(element.get("amount"))
            if holder is None or amount is None or str(holder) == str(element.get("id")):
                continue
            if str(holder) in ids:
                held[str(holder)] = held.get(str(holder), Decimal(0)) + amount
        lines: list[InvoiceLine] = []
        for element in elements:
            name = str(element.get("name") or element.get("type") or "")
            kind = _PRICE_KINDS.get(str(element.get("type") or "").lower())
            if kind is None:
                kind = classify_line(name)
            amount = dec(element.get("amount"))
            if amount is None:
                continue
            amount -= held.get(str(element.get("id")), Decimal(0))
            lines.append(
                InvoiceLine(kind=kind, description=name, amount=amount,
                            currency=str(element.get("currencyCode") or self._currency))
            )
        return lines
