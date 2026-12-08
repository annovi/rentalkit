"""Hostex adapter (OpenAPI v3).

Follows the reference at api-doc.hostex.io as read on 3 Dec 2026. Not live-tested.

Three things are particular to this platform:

- Every answer comes with HTTP 200; what became of the request is the `error_code` of
  the body. The client is told to take that code for the status (`_body_status`).
- A calendar belongs to a listing of a property on one channel, not to the property.
  The one that is read and written is the listing on the channel named in the config.
- Messages belong to a conversation, and the reservation names it. The conversations
  of the reservations that were listed are remembered; another one costs one request.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Generator, Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import httpx

from ..config import HostexConfig
from ..errors import (
    AttachmentUnavailableError,
    AuthError,
    BackendError,
    ConfigError,
    NotSentError,
    NotSupportedError,
    WriteError,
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
from ..secrets import HOSTEX_TOKEN, SecretStore
from .base import CalendarDefaults, Capabilities, CredentialField
from .http import MAY_NOT_READ, MAY_NOT_WRITE, STORE_NEW, ApiClient
from .util import dec, parse_date, parse_dt, to_int

TOKEN_HELP = (
    "Create an access token in the Hostex Host Portal (OpenAPI settings > Add new) and "
    "leave its write permission on, then run `rentalkit auth setup --backend hostex`."
)
# A token that may only read is the same token with a switch off.
WRITE_HELP = ("Switch the write permission of this token on in the Hostex Host Portal "
              "(OpenAPI settings); the same token then works, nothing has to be stored again.")
PAGE_SIZE = 100  # the most one request returns
MAX_PAGES = 200
RESERVATION_RANGE_DAYS = 180  # both dates count in the range
# "must be within 3 years from now", for a reading and for a write.
CALENDAR_HORIZON_DAYS = 1095
# A write is only taken: a task applies it in the background.
WRITE_SETTLE_SECONDS = 60
WHOLE = Decimal(1)  # a price is written in whole units of the currency

_STATUS = {
    "accepted": ReservationStatus.confirmed,
    "wait_accept": ReservationStatus.request,
    "wait_pay": ReservationStatus.request,
    "cancelled": ReservationStatus.cancelled,
    "denied": ReservationStatus.cancelled,
    "timeout": ReservationStatus.cancelled,
}
# The types of `rates.details` as the reference lists them. What is not here is `other`.
_RATE_KINDS = {
    "ACCOMMODATION": InvoiceKind.accommodation,
    "HOUSE_EXTENSION_FEE": InvoiceKind.accommodation,
    "OUT_NUMBER_FEE": InvoiceKind.accommodation,  # the fee for extra guests
    "CLEANING_FEE": InvoiceKind.cleaning,
    "HOST_SERVICE_FEE": InvoiceKind.host_fee,
    "TAXES": InvoiceKind.tax,
}
# The shape of a message's `attachment` is not published. These names are tried first;
# after them any value that is a link.
_LINK_KEYS = ("url", "original_url", "fullback_url", "file_url", "download_url", "src",
              "link")
_NAME_KEYS = ("name", "filename", "file_name", "title")
_MIME_KEYS = ("mime_type", "content_type", "mime")
# What a guest or the host wrote, as against a card the platform puts into the thread.
_WRITTEN = frozenset({"text", "fileattachment"})
DOCUMENTS_ID = "checkin-guide:"
DOCUMENTS_TEXT = "Identity documents uploaded through the Hostex check-in guide."


class _Token(httpx.Auth):
    def __init__(self, secrets: SecretStore) -> None:
        self._secrets = secrets

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        token = self._secrets.get(HOSTEX_TOKEN)
        if not token:
            raise AuthError("No Hostex access token stored. " + TOKEN_HELP)
        request.headers["Hostex-Access-Token"] = token
        yield request


def _body_status(response: httpx.Response) -> int | None:
    """The status an answer stands for: Hostex answers HTTP 200 and writes the outcome
    into `error_code`, with the meaning of the HTTP status of the same number. None for
    a success and for an answer that is not this envelope."""
    if response.status_code != 200:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    code = body.get("error_code") if isinstance(body, dict) else None
    if isinstance(code, bool) or not isinstance(code, int) or code == 200:
        return None
    if code == 401 and "not authorized" in str(body.get("error_msg") or "").lower():
        # The token is known and may not do this (one that may only read, at a write):
        # what other platforms answer with 403. A token that is not known says
        # "Invalid access token".
        return 403
    # "Any other value is a failure": a code that is no HTTP error counts as a refusal.
    return code if 400 <= code <= 599 else 400


def _link(value: Any) -> str | None:
    return value if isinstance(value, str) and value.startswith(("https://", "http://")) else None


def _attachment_parts(value: Any) -> list[tuple[str | None, str | None, str]]:
    """(name, mime type, link) of each file in a message's `attachment`."""
    items = value if isinstance(value, list) else [value]
    found: list[tuple[str | None, str | None, str]] = []
    for item in items:
        if isinstance(item, str):
            item = {"url": item}
        if not isinstance(item, dict):
            continue
        link = next((item[key] for key in _LINK_KEYS if _link(item.get(key))), None)
        if link is None:
            link = next((v for v in item.values() if _link(v)), None)
        if link is None:
            continue
        name = next((str(item[k]) for k in _NAME_KEYS if isinstance(item.get(k), str)), None)
        mime = next((str(item[k]) for k in _MIME_KEYS if isinstance(item.get(k), str)), None)
        found.append((name, mime, link))
    return found


def _document_images(stay: dict[str, Any]) -> list[tuple[str, str]]:
    """(id, link) of the identity pictures a reservation carries: those uploaded through
    the check-in guide and those filed under a guest. One picture is listed in both
    places, so each id and each link counts once. In the order of the ids, so that a
    picture added later comes after the ones that were there."""
    images: list[Any] = list(stay.get("checkin_guide_images") or [])
    for guest in stay.get("guests") or []:
        if isinstance(guest, dict):
            images.extend(guest.get("id_images") or [])
    found: dict[str, str] = {}
    for image in images:
        link = _link(image.get("url")) if isinstance(image, dict) else None
        if link is None or link in found.values():
            continue
        found.setdefault(str(image.get("id") if image.get("id") is not None else link), link)
    return sorted(found.items(), key=lambda item: (to_int(item[0], -1), item[0]))


def _reservation_code(stay_code: str) -> str:
    """`0-1234567_1-abcdef`, a stay of a reservation with several, belongs to the
    reservation `0-1234567-abcdef`. A reservation with one stay has one code for both."""
    return re.sub(r"_\d+(?=-)", "", stay_code)


class HostexBackend:
    name = "hostex"

    def __init__(
        self,
        config: HostexConfig,
        *,
        currency: str,
        secrets: SecretStore,
        sleep: Callable[[float], None] = time.sleep,
        today: Callable[[], date] = date.today,
    ) -> None:
        self._cfg = config
        self._currency = currency
        self._secrets = secrets
        self._today = today
        self.page_size = PAGE_SIZE
        # stay code -> the reservation as the listing gave it (its conversation, its
        # identity pictures)
        self._stays: dict[str, dict[str, Any]] = {}
        self._listing_id: str | None = None
        self.client = ApiClient(
            backend=self.name, base_url=config.base_url, auth=_Token(secrets), sleep=sleep,
            body_status=_body_status,
        )

    def capabilities(self) -> Capabilities:
        return Capabilities(
            set_prices=True,
            set_min_stay=True,
            read_messages=True,
            send_messages=True,
            mark_read=False,
            attachments=True,
            invoices=True,
            guest_country=True,
            write_settle_seconds=WRITE_SETTLE_SECONDS,
            price_horizon_days=CALENDAR_HORIZON_DAYS,
            notes={
                "general": "Adapter not live-tested; it follows the Hostex API reference. "
                "Hostex answers every request with HTTP 200 and an error code in the body: "
                "an error names that code as the status.",
                "auth": "The check reads the list of properties, so it cannot tell whether "
                "the token may write. Hostex gives API access with its Pro edition.",
                "set_prices": "Written to one listing: the property's listing on the "
                "channel named under [hostex] in the config file. Listings of the same "
                "property on other channels are not touched. Whole amounts only. Hostex "
                "takes the change and applies it in the background; it says in its Host "
                "Portal, not here, when a channel refuses it.",
                "set_availability": "Written to the calendar of the property, not to one "
                "listing: Hostex passes a block or an opening on to every connected "
                "channel, in the background, and says in its Host Portal, not here, when "
                "a channel did not take it. It does not say why a night is closed: a "
                "night in a reservation counts as reserved, any other closed night as "
                "closed.",
                "set_min_stay": "Written as the minimum stay for an arrival on that day "
                "(min_stay_on_arrival), in a second request after the prices.",
                "read_messages": "A conversation belongs to a guest, not to a stay: where "
                "one guest has two reservations, both show the same messages. An answer "
                "of HostGPT is marked as automatic; a scheduled message cannot be told "
                "from one the host wrote.",
                "send_messages": "Hostex returns no id and does not say whether the "
                "channel delivered the message: after an error look at the conversation "
                "before sending again.",
                "mark_read": "No mark-read endpoint is published; read state is kept locally.",
                "attachments": "The identity pictures of a reservation (uploaded through "
                "the Hostex check-in guide or filed under a guest) are listed as one "
                "entry of its conversation. The shape of a file sent in a message is not "
                "published: a link found in it is used.",
                "invoices": "From the rate details of the reservation; the platform's "
                "commission is counted as a deduction. No payout is named, so it is "
                "worked out from the lines.",
                "guest_country": "The country of the guest who booked, when Hostex has it.",
            },
        )

    def credential_fields(self) -> list[CredentialField]:
        return [CredentialField("token", "Hostex access token")]

    def login(self, values: dict[str, str]) -> None:
        self._secrets.set(HOSTEX_TOKEN, values["token"].strip())
        status = self.check_auth()
        if not status.ok:
            self._secrets.delete(HOSTEX_TOKEN)
            # TOKEN_HELP names the command: the same advice at the end of the detail goes.
            detail = status.detail
            for advice in (STORE_NEW, MAY_NOT_READ):
                detail = detail.removesuffix(advice).rstrip()
            raise AuthError(detail if detail.endswith(TOKEN_HELP) else f"{detail} {TOKEN_HELP}")

    def check_auth(self) -> AuthStatus:
        try:
            data = self._data("GET", "/properties", params={"offset": 0, "limit": 1})
        except AuthError as exc:
            return AuthStatus(backend=self.name, ok=False, detail=str(exc))
        total = data.get("total")
        detail = "token accepted"
        if isinstance(total, int) and not isinstance(total, bool):
            detail += f" ({total} propert{'y' if total == 1 else 'ies'})"
        return AuthStatus(backend=self.name, ok=True, detail=detail)

    # ------------------------------------------------------------------- transport

    def _data(self, method: str, path: str, *, params: dict[str, Any] | None = None,
              json: Any = None) -> dict[str, Any]:
        """The `data` of an answer. A request the token may not make because it may
        only read is answered with what to switch on."""
        try:
            body = self.client.call(method, path, params=params, json=json)
        except AuthError as exc:
            text = str(exc)
            if not text.endswith(MAY_NOT_WRITE):
                raise
            unquoted = exc.unquoted
            error = AuthError(f"{text.removesuffix(MAY_NOT_WRITE)}{WRITE_HELP}")
            if unquoted is not None:
                error.unquoted = f"{unquoted.removesuffix(MAY_NOT_WRITE)}{WRITE_HELP}"
            raise error from exc
        data = body.get("data") if isinstance(body, dict) else None
        return data if isinstance(data, dict) else {}

    def _paged(self, path: str, params: dict[str, Any], key: str) -> Iterator[dict[str, Any]]:
        offset = 0
        for _ in range(MAX_PAGES):
            data = self._data("GET", path,
                              params={**params, "offset": offset, "limit": self.page_size})
            rows = data.get(key)
            rows = rows if isinstance(rows, list) else []
            yield from (row for row in rows if isinstance(row, dict))
            offset += len(rows)
            total = data.get("total")
            # Not every list says how many there are: a page that is not full is the last.
            if len(rows) < self.page_size or (isinstance(total, int) and offset >= total):
                return
        raise BackendError(f"hostex returned more than {MAX_PAGES} pages for {path}")

    # ----------------------------------------------------------------------- reads

    def _property(self) -> int:
        if not self._cfg.property_id:
            raise ConfigError(
                "[hostex] property_id is not set. Run `rentalkit auth setup` to list the "
                "units and copy the id into the config file."
            )
        return self._cfg.property_id

    def list_units(self) -> list[Unit]:
        units: list[Unit] = []
        for p in self._paged("/properties", {}, "properties"):
            channels = [c for c in p.get("channels") or [] if isinstance(c, dict)]
            currency = next((c["currency"] for c in channels if c.get("currency")), None)
            units.append(Unit(backend=self.name, id=str(p.get("id")),
                              name=str(p.get("title") or ""), property_id=str(p.get("id")),
                              currency=currency))
        return units

    def _listing(self) -> str:
        """The id of the listing whose calendar is read and written."""
        if self._listing_id is not None:
            return self._listing_id
        if self._cfg.listing_id:
            self._listing_id = self._cfg.listing_id
            return self._listing_id
        wanted = self._property()
        data = self._data("GET", "/properties", params={"id": wanted, "offset": 0, "limit": 1})
        found = [p for p in data.get("properties") or []
                 if isinstance(p, dict) and str(p.get("id")) == str(wanted)]
        if not found:
            raise ConfigError(
                f"hostex lists no property with the id {wanted} ([hostex] property_id). Run "
                "`rentalkit auth setup` to list the units."
            )
        channels = [c for c in found[0].get("channels") or [] if isinstance(c, dict)]
        ids = [str(c.get("listing_id")) for c in channels
               if str(c.get("channel_type") or "").lower() == self._cfg.channel
               and c.get("listing_id")]
        if not ids:
            has = sorted({str(c.get("channel_type")) for c in channels if c.get("channel_type")})
            raise ConfigError(
                f"the property {wanted} has no listing on {self._cfg.channel} in Hostex"
                + (f" (it has: {', '.join(has)})" if has else "")
                + ". Name the channel whose calendar is to be read and written as `channel` "
                "under [hostex] in the config file."
            )
        if len(ids) > 1:
            raise ConfigError(
                f"the property {wanted} has {len(ids)} listings on {self._cfg.channel} in "
                f"Hostex ({', '.join(ids)}). Name one as `listing_id` under [hostex] in the "
                "config file."
            )
        self._listing_id = ids[0]
        return self._listing_id

    def list_reservations(
        self, start: date, end: date, *, modified_since: datetime | None = None
    ) -> list[Reservation]:
        if start > end:
            return []
        params: dict[str, Any] = {"order_by": "check_in_date"}
        if self._cfg.property_id:
            params["property_id"] = self._cfg.property_id
        # Hostex's default list includes upcoming and recent checkouts. Read past
        # checkouts separately, in paired ranges, to cover the full requested history.
        queries = [params]
        today = self._today()
        checkout_start = start
        while checkout_start < today:
            days = min(RESERVATION_RANGE_DAYS, (today - checkout_start).days)
            checkout_end = checkout_start + timedelta(days=days - 1)
            queries.append({**params, "start_check_out_date": checkout_start.isoformat(),
                            "end_check_out_date": checkout_end.isoformat()})
            checkout_start = checkout_end + timedelta(days=1)

        # Filter by overlap locally so an ongoing stay or one with a later checkout
        # still counts. Hostex does not expose a modification timestamp.
        seen: dict[str, Reservation] = {}
        for query in queries:
            for row in self._paged("/reservations", query, "reservations"):
                reservation = self._map_reservation(row)
                if reservation is None or not (reservation.arrival <= end
                                               and reservation.departure >= start):
                    continue
                seen[reservation.backend_id] = reservation
                self._stays[reservation.backend_id] = row
        return sorted(seen.values(), key=lambda reservation: reservation.arrival, reverse=True)

    def _map_reservation(self, r: dict[str, Any]) -> Reservation | None:
        code = str(r.get("stay_code") or r.get("reservation_code") or "")
        if not code or not r.get("check_in_date") or not r.get("check_out_date"):
            return None
        rates = r.get("rates") if isinstance(r.get("rates"), dict) else {}
        # `rate` is the amount of this stay, `total_rate` that of the whole order.
        rate = rates.get("rate") if isinstance(rates.get("rate"), dict) else None
        rate = rate or (rates.get("total_rate")
                        if isinstance(rates.get("total_rate"), dict) else None) or {}
        children = to_int(r.get("number_of_children"))
        adults = (to_int(r.get("number_of_adults")) if r.get("number_of_adults") is not None
                  else max(to_int(r.get("number_of_guests")) - children, 0))
        guests = [g for g in r.get("guests") or [] if isinstance(g, dict)]
        booker = next((g for g in guests if g.get("is_booker")), None)
        country = (booker or {}).get("country") if booker else None
        if not country and booker is None:
            country = next((g.get("country") for g in guests if g.get("country")), None)
        name = str(r.get("guest_name") or (booker or {}).get("name") or "").strip()
        return Reservation(
            backend=self.name,
            backend_id=code,
            # The id of the reservation on the channel: for Airbnb the code the guest sees.
            airbnb_code=str(r.get("channel_id")).strip() or None if r.get("channel_id") else None,
            status=_STATUS.get(str(r.get("status") or "").lower(), ReservationStatus.request),
            arrival=parse_date(r.get("check_in_date")),
            departure=parse_date(r.get("check_out_date")),
            adults=adults,
            children=children,
            infants=to_int(r["number_of_infants"]) if r.get("number_of_infants") is not None
            else None,
            guest_name=name,
            guest_country=str(country).upper() if country and len(str(country)) == 2 else None,
            channel=str(r.get("channel_type") or ""),
            total_price=dec(rate.get("amount")),
            currency=str(rate.get("currency") or self._currency),
            created_at=parse_dt(r.get("booked_at") or r.get("created_at")),
            modified_at=None,
            raw=r,
        )

    def _stay(self, reservation_id: str, *, fresh: bool = False) -> dict[str, Any]:
        """A reservation as Hostex lists it: from the last listing, or asked for by its
        code. `fresh` asks in any case."""
        if not fresh and reservation_id in self._stays:
            return self._stays[reservation_id]
        data = self._data("GET", "/reservations", params={
            "reservation_code": _reservation_code(reservation_id), "offset": 0,
            "limit": PAGE_SIZE})
        rows = [r for r in data.get("reservations") or [] if isinstance(r, dict)]
        match = [r for r in rows if str(r.get("stay_code") or "") == reservation_id]
        if not match and len(rows) == 1:
            match = rows
        if not match:
            raise BackendError(f"hostex lists no reservation with the code {reservation_id}")
        self._stays[reservation_id] = match[0]
        return match[0]

    def get_calendar(self, start: date, end: date) -> list[CalendarDay]:
        listing = self._listing()
        try:
            # A reading, sent as POST "only to carry its filters".
            data = self._data("POST", "/listings/calendar", json={
                "start_date": start.isoformat(), "end_date": end.isoformat(),
                "listings": [{"channel_type": self._cfg.channel, "listing_id": listing}],
            })
        except WriteError as exc:
            # Nothing was to be written, so nothing is left in doubt.
            raise BackendError("hostex did not answer the reading of the calendar "
                               f"({type(exc.__cause__ or exc).__name__})") from exc
        days: dict[date, CalendarDay] = {}
        for entry in data.get("listings") or []:
            if not isinstance(entry, dict) or str(entry.get("listing_id")) != listing:
                continue
            for item in entry.get("calendar") or []:
                if not isinstance(item, dict) or not item.get("date"):
                    continue
                day = parse_date(item["date"])
                if not start <= day <= end:
                    continue
                rules = item.get("restrictions") if isinstance(item.get("restrictions"), dict) \
                    else {}
                min_stay = to_int(rules.get("min_stay_on_arrival"))
                inventory = item.get("inventory")
                days[day] = CalendarDay(
                    day=day,
                    price=dec(item.get("price")),
                    min_stay=min_stay if min_stay > 0 else None,
                    # How many units of the listing can still be booked for the night.
                    available=None if inventory is None else to_int(inventory) > 0,
                )
        return [days[day] for day in sorted(days)]

    def get_availability(self, start: date, end: date) -> list[CalendarDay]:
        """The calendar of the property (its "master calendar"), which says for each
        night whether it can be booked on any channel. It does not say why not."""
        data = self._data("GET", "/availabilities", params={
            "property_ids": str(self._property()), "start_date": start.isoformat(),
            "end_date": end.isoformat()})
        days: dict[date, CalendarDay] = {}
        for entry in data.get("properties") or []:
            if not isinstance(entry, dict) or str(entry.get("id")) != str(self._property()):
                continue
            for item in entry.get("availabilities") or []:
                if not isinstance(item, dict) or not item.get("date"):
                    continue
                day = parse_date(item["date"])
                available = item.get("available")
                if start <= day <= end:
                    days[day] = CalendarDay(
                        day=day, available=available if isinstance(available, bool) else None)
        return [days[day] for day in sorted(days)]

    # ---------------------------------------------------------------------- writes

    def set_availability(self, days: list[date], available: bool) -> None:
        """Close nights of the property, or open them again, on its master calendar:
        Hostex passes the change on to the listings on every connected channel, in the
        background."""
        nights = sorted(set(days))
        if not nights:
            return
        horizon = self._today() + timedelta(days=CALENDAR_HORIZON_DAYS)
        if nights[-1] > horizon:
            raise NotSentError(
                f"Hostex takes calendar changes up to {CALENDAR_HORIZON_DAYS} days ahead "
                f"(until {horizon}); these go on until {nights[-1]}. Nothing was written."
            )
        self._data("POST", "/availabilities", json={
            "property_ids": [self._property()],
            "dates": [day.isoformat() for day in nights],
            "available": available})

    def price_step(self) -> Decimal | None:
        return WHOLE

    def calendar_defaults(self) -> CalendarDefaults:
        raise NotSupportedError(self.name, "reading the default prices of the platform")

    def set_prices(self, ranges: list[PriceRange]) -> None:
        """Hostex takes the change and applies it in the background: a reading right
        after this call may still show the old values."""
        horizon = self._today() + timedelta(days=CALENDAR_HORIZON_DAYS)
        last = max((r.end for r in ranges), default=horizon)
        if last > horizon:
            raise NotSentError(
                f"Hostex takes calendar changes up to {CALENDAR_HORIZON_DAYS} days ahead "
                f"(until {horizon}); these go on until {last}. Nothing was written."
            )
        for r in ranges:
            if r.price % WHOLE != 0:
                raise NotSentError(
                    f"{r.price} cannot be written: Hostex takes whole amounts only. "
                    "Nothing was written."
                )
        if not ranges:
            return
        target = {"channel_type": self._cfg.channel, "listing_id": self._listing()}
        self._data("POST", "/listings/prices", json={**target, "prices": [
            {"start_date": r.start.isoformat(), "end_date": r.end.isoformat(),
             "price": int(r.price)}
            for r in ranges]})
        rules = [{"start_date": r.start.isoformat(), "end_date": r.end.isoformat(),
                  "min_stay_on_arrival": r.min_stay}
                 for r in ranges if r.min_stay is not None]
        if not rules:
            return
        try:
            self._data("POST", "/listings/restrictions", json={**target, "restrictions": rules})
        except BackendError as exc:
            # Not a refusal of the whole: the prices were taken before it.
            raise WriteError(
                f"{str(exc).rstrip('. ')}. The prices had been taken before that; the "
                "minimum stay was not"
            ) from exc

    # -------------------------------------------------------------------- messages

    def _map_message(self, reservation_id: str, m: dict[str, Any], index: int) -> Message:
        message_id = str(m.get("id") or f"{reservation_id}:{index}")
        body = str(m.get("content") or "")
        attachments = [
            Attachment(backend=self.name, message_id=message_id, index=position, name=name,
                       mime_type=mime, url=link)
            for position, (name, mime, link) in enumerate(_attachment_parts(m.get("attachment")))
        ]
        role = str(m.get("sender_role") or "").lower()
        written = str(m.get("display_type") or "Text").lower() in _WRITTEN
        if not (written or body.strip() or attachments) or role not in ("guest", "host"):
            # A card of the platform (a request to book, an alteration, an offer).
            sender = Sender.system
        elif role == "guest":
            sender = Sender.guest
        elif "hostgpt" in str(m.get("sender_name") or "").lower() or m.get("sources"):
            sender = Sender.automatic
        else:
            sender = Sender.host
        return Message(
            backend=self.name, id=message_id, reservation_id=reservation_id,
            sent_at=parse_dt(m.get("created_at")), sender=sender, body=body, read=None,
            attachments=attachments, raw=m,
        )

    def _documents(self, reservation_id: str, stay: dict[str, Any]) -> Message | None:
        """The identity pictures of a reservation as one entry of its conversation, so
        that they are downloaded and filed like a picture a guest sent."""
        images = _document_images(stay)
        if not images:
            return None
        message_id = f"{DOCUMENTS_ID}{reservation_id}"
        return Message(
            backend=self.name, id=message_id, reservation_id=reservation_id, sent_at=None,
            sender=Sender.system, body=DOCUMENTS_TEXT, read=None,
            attachments=[Attachment(backend=self.name, message_id=message_id, index=index,
                                    name=f"document-{image_id}", url=link)
                         for index, (image_id, link) in enumerate(images)],
            raw={"checkin_guide_images": len(images)},
        )

    def _conversation(self, reservation_id: str) -> str | None:
        return str(self._stay(reservation_id).get("conversation_id") or "") or None

    def list_messages(self, reservation_id: str) -> list[Message]:
        stay = self._stay(reservation_id)
        conversation = str(stay.get("conversation_id") or "")
        messages: list[Message] = []
        if conversation:
            data = self._data("GET", f"/conversations/{quote(conversation, safe='')}")
            rows = [m for m in data.get("messages") or [] if isinstance(m, dict)]
            messages = [self._map_message(reservation_id, m, index)
                        for index, m in enumerate(rows)]
            if all(m.sent_at is not None for m in messages):
                messages.sort(key=lambda m: m.sent_at or datetime.min)
        documents = self._documents(reservation_id, stay)
        return [*messages, documents] if documents else messages

    def send_message(self, reservation_id: str, body: str) -> None:
        conversation = self._conversation(reservation_id)
        if conversation is None:
            raise NotSentError(
                f"Hostex names no conversation for the reservation {reservation_id} (a "
                "booking entered by hand has none). Nothing was sent."
            )
        self._data("POST", f"/conversations/{quote(conversation, safe='')}",
                   json={"message": body})

    def mark_read(self, message_ids: list[str]) -> None:
        raise NotSupportedError(self.name, "marking messages read")

    def fetch_attachment(self, attachment: Attachment) -> bytes:
        if not attachment.url:
            raise AttachmentUnavailableError(
                f"message {attachment.message_id} has no attachment link"
            )
        # The link is to a file server: the access token is never sent with it.
        response = self.client.download(attachment.url)
        if response.status_code in (401, 403, 404, 410):
            # The next reading of that reservation asks the platform for new links.
            self._stays.pop(attachment.message_id.removeprefix(DOCUMENTS_ID), None)
            raise AttachmentUnavailableError(
                f"the link of message {attachment.message_id} answered HTTP "
                f"{response.status_code}: it has expired or was withdrawn"
            )
        if response.status_code >= 400:
            raise BackendError(
                f"attachment download failed with HTTP {response.status_code} "
                f"(message {attachment.message_id})"
            )
        return response.content

    # -------------------------------------------------------------------- invoices

    def get_invoice(self, reservation_id: str) -> list[InvoiceLine]:
        return self._invoice_lines(self._stay(reservation_id, fresh=True).get("rates"))

    def invoice_from_listing(self, reservation: Reservation) -> list[InvoiceLine]:
        """The money lines of a reservation from what the listing returned for it: the
        listing carries the rates, so no further call is made."""
        return self._invoice_lines(reservation.raw.get("rates"))

    def guest_total(self, reservation: Reservation) -> Decimal | None:
        """Hostex names the rate of a reservation "including commission" and does not
        say that this is what the guest paid, so no guest total is given."""
        return None

    def _invoice_lines(self, rates: Any) -> list[InvoiceLine]:
        """The rate details of a reservation as money lines. One reading for a single
        reservation and for an entry of the listing, so that both give the same lines.

        The platform's commission is taken off whatever sign it comes with: the lines
        then add up to what is left for the host. Where a channel gives no details, the
        rate and the commission are the two lines."""
        if not isinstance(rates, dict):
            return []
        lines: list[InvoiceLine] = []

        def add(kind: InvoiceKind, description: str, item: Any) -> None:
            amount = dec(item.get("amount")) if isinstance(item, dict) else None
            if amount is None:
                return
            if kind is InvoiceKind.host_fee:
                amount = -abs(amount)
            lines.append(InvoiceLine(kind=kind, description=description, amount=amount,
                                     currency=str(item.get("currency") or self._currency)))

        details = [d for d in rates.get("details") or [] if isinstance(d, dict)]
        for detail in details:
            kind = _RATE_KINDS.get(str(detail.get("type") or "").upper(), InvoiceKind.other)
            add(kind, str(detail.get("description") or detail.get("type") or "Rate"), detail)
        if not lines:
            add(InvoiceKind.accommodation, "Reservation rate (no details given)",
                rates.get("rate") or rates.get("total_rate"))
            commission = rates.get("commission") or rates.get("total_commission")
            if isinstance(commission, dict) and dec(commission.get("amount")):
                add(InvoiceKind.host_fee, "Commission", commission)
        return lines
