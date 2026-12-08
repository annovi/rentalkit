"""Hospitable Public API v2 adapter.

Written against the vendor's published OpenAPI description (read in December 2026).
What that description says and this adapter relies on:

- a message has no id of its own, only `platform_id`, and its attachments are a list of
  `{type, url}`;
- the dates given to the reservations list are compared with the check-in only;
- money is a whole number of the currency's minor unit (cents for EUR);
- a calendar write is answered with 202 and applied in the background;
- a conversation may be read twice a minute, and two messages a minute may be sent to it;
- the pricing settings of a property (published as beta) hold its base and its weekend
  nightly rate, the availability settings its minimum stay: one default and one for each
  day of the week, Sunday first, each with overrides per channel.

What it does not say, and what this adapter therefore does not assume: how long the link
of an attachment works (a conversation is read again before a download), and which
reservations the list returns when no status is named (every status is named).

The mapping stays tolerant of fields that are missing. Nothing here was run against a
real account.
"""

from __future__ import annotations

import hashlib
import math
import time
from collections import Counter
from collections.abc import Callable, Generator, Iterator
from datetime import UTC, date, datetime, timedelta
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
    NotSentError,
    NotSupportedError,
    RateLimitError,
    RentalkitError,
    WriteError,
)
from ..models import (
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
from ..secrets import HOSPITABLE_PAT, SecretStore
from .base import (
    CalendarDefaults,
    Capabilities,
    CredentialField,
    MoneyDetails,
    MoneyGroup,
    MoneySide,
)
from .http import MAY_NOT_READ, STORE_NEW, ApiClient, Window, _default_retry_after
from .util import chunks, classify_line, daterange, dec, parse_date, parse_dt, to_int

PAT_HELP = (
    "Create a Personal Access Token with read and write permissions in Hospitable "
    "(Apps > API access > Access tokens), then run `rentalkit auth setup --backend hospitable`."
)
# `reservation_status.current.category` as published: request, accepted, cancelled,
# "not accepted", unknown, checkpoint. The other words are older spellings.
_STATUS = {
    "accepted": ReservationStatus.confirmed,
    "confirmed": ReservationStatus.confirmed,
    "booking": ReservationStatus.confirmed,
    # At a checkpoint the booking site is still checking the booking: the nights are
    # held, but it is not a stay to count or to register guests for yet.
    "checkpoint": ReservationStatus.request,
    "request": ReservationStatus.request,
    "pending": ReservationStatus.request,
    "inquiry": ReservationStatus.request,
    "unknown": ReservationStatus.request,
    "cancelled": ReservationStatus.cancelled,
    "canceled": ReservationStatus.cancelled,
    "declined": ReservationStatus.cancelled,
    "not accepted": ReservationStatus.cancelled,
    "expired": ReservationStatus.cancelled,
    "withdrawn": ReservationStatus.cancelled,
}
# Sub-categories that end a booking whatever category they come under.
_ENDED = frozenset({"voided", "declined", "withdrawn", "expired"})
# Every value the `status[]` filter of the reservations list takes. All of them are asked
# for by name: the description states no default, and a list that left cancelled
# bookings out would leave them standing as confirmed here.
LISTED_STATUSES = ("request", "accepted", "cancelled", "not_accepted", "checkpoint")
MAX_PAGES = 200
CALENDAR_CHUNK = 60
# Published limits, for each reservation: two readings of the conversation a minute and
# two sent messages a minute; and fifty sent messages in five minutes over all of them.
PER_MINUTE = 2
MINUTE = 60.0
SENDS_PER_FIVE_MINUTES = 50
# A conversation read less than this long ago is answered from memory: no more than two
# readings a minute reach the platform, and nothing has to wait for it.
READ_AGAIN_SECONDS = 31.0
# How long to wait after a refusal for too many calls that does not say how long.
RETRY_SECONDS = 16.0
# The date filter of the reservations list looks at the check-in only, so the reading
# starts this much earlier: a stay that began before the window may still be running.
LONGEST_STAY_DAYS = 365
# How far ahead the calendar can be written.
CALENDAR_HORIZON_DAYS = 1095
# A calendar write is applied in the background: how long a reading may show the old
# values after it.
WRITE_SETTLE_SECONDS = 60
CENT = Decimal("0.01")
# ISO 4217: the currencies whose minor unit is not a hundredth.
_NO_DECIMALS = frozenset((
    "BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "UYI",
    "VND", "VUV", "XAF", "XOF", "XPF",
))
_THREE_DECIMALS = frozenset(("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"))
_FOUR_DECIMALS = frozenset(("CLF", "UYW"))


class _Bearer(httpx.Auth):
    def __init__(self, secrets: SecretStore) -> None:
        self._secrets = secrets

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        token = self._secrets.get(HOSPITABLE_PAT)
        if not token:
            raise AuthError("No Hospitable token stored. " + PAT_HELP)
        request.headers["Authorization"] = f"Bearer {token}"
        yield request


def _unit(currency: Any) -> Decimal:
    """One minor unit of a currency, in units of that currency."""
    code = str(currency or "").strip().upper()
    if code in _NO_DECIMALS:
        return Decimal(1)
    if code in _THREE_DECIMALS:
        return Decimal("0.001")
    return Decimal("0.0001") if code in _FOUR_DECIMALS else CENT


def _minor(value: Any, currency: Any = None) -> Decimal | None:
    """Money object {"amount": 15000, ...} in minor units -> Decimal in whole units.

    A currency named inside the object wins over the one passed in.
    """
    if isinstance(value, dict):
        currency = value.get("currency") or currency
        value = value.get("amount")
    amount = dec(value)
    if amount is None:
        return None
    unit = _unit(currency)
    return (amount * unit).quantize(unit)


def _to_minor(value: Decimal, currency: Any = None) -> int:
    return int((value / _unit(currency)).to_integral_value())


def _rate(value: Any, currency: Any) -> Decimal | None:
    """A nightly rate of the pricing settings, {"amount": 12000, "formatted": ...} with a
    whole number of the minor unit, in whole units. None for `null` and for any other
    shape: a rate that cannot be read is not known, and never a guess."""
    amount = value.get("amount") if isinstance(value, dict) else None
    if isinstance(amount, float) and amount.is_integer():
        amount = int(amount)
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        return None
    return _minor(amount, value.get("currency") or currency)


def _min_stays(data: dict[str, Any]) -> tuple[tuple[int, ...] | None, tuple[str, ...]]:
    """The default minimum stay by weekday (Monday first) and the channels that have one
    of their own, from the availability settings.

    `min_stay` is {"default": 2, "overrides": {"airbnb": 3, "vrbo": null, ...}};
    `min_stay_by_day_of_week` has the same shape with seven numbers, Sunday first. The
    seven are used when they are there, else the one default for every day. A channel
    with an override in either of the two has a minimum stay of its own.
    """
    single, by_day = data.get("min_stay"), data.get("min_stay_by_day_of_week")
    own: set[str] = set()
    for setting in (single, by_day):
        overrides = setting.get("overrides") if isinstance(setting, dict) else None
        if isinstance(overrides, dict):
            own.update(str(channel) for channel, value in overrides.items()
                       if value is not None)

    def whole(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value >= 1

    days = by_day.get("default") if isinstance(by_day, dict) else None
    if isinstance(days, list) and len(days) == 7 and all(whole(day) for day in days):
        return tuple(days[1:] + days[:1]), tuple(sorted(own))
    default = single.get("default") if isinstance(single, dict) else None
    return ((default,) * 7 if whole(default) else None), tuple(sorted(own))


def _status(category: Any, sub_category: Any = None) -> ReservationStatus:
    """The published category and sub-category as one of our four states."""
    if str(sub_category or "").strip().lower() in _ENDED:
        return ReservationStatus.cancelled
    key = str(category or "").strip().lower().replace("_", " ")
    return _STATUS.get(key, ReservationStatus.request)


def _retry_after(response: httpx.Response) -> float | None:
    return _default_retry_after(response) or RETRY_SECONDS


class HospitableBackend:
    name = "hospitable"

    def __init__(
        self,
        config: HospitableConfig,
        *,
        currency: str,
        secrets: SecretStore,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        today: Callable[[], date] = date.today,
    ) -> None:
        self._cfg = config
        self._currency = currency
        self._secrets = secrets
        self._today = today
        # The currency the calendar is priced in, once a reading has shown it.
        self._calendar_currency: str | None = None
        self._clock = clock
        # reservation id -> (when it was read, what was read)
        self._listed: dict[str, tuple[float, list[Message]]] = {}
        # reservation id -> when the platform was asked for its conversation within the
        # last minute: the times of the last two requests, the older one first
        self._asked: dict[str, list[float]] = {}
        self._sends = Window(PER_MINUTE, MINUTE, sleep=sleep, clock=clock)
        self._all_sends = Window(SENDS_PER_FIVE_MINUTES, 5 * MINUTE, sleep=sleep, clock=clock)
        self.client = ApiClient(
            backend=self.name, base_url=config.base_url, auth=_Bearer(secrets), sleep=sleep,
            retry_after=_retry_after,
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
            guest_country=False,
            write_settle_seconds=WRITE_SETTLE_SECONDS,
            price_horizon_days=CALENDAR_HORIZON_DAYS,
            calendar_defaults=True,
            notes={
                "general": "Follows the published API description; not run against a real "
                "account yet.",
                "set_prices": "Amounts are sent in the minor unit of the currency (cents). "
                "Hospitable applies a calendar change in the background, so the check after "
                "a write waits up to a minute for it to show. Prices can be set up to "
                f"{CALENDAR_HORIZON_DAYS} days ahead. While Hospitable's own dynamic pricing "
                "is on for the property, or its calendar is restricted, the write is refused.",
                "set_min_stay": "Sent together with the price, in the same change.",
                "calendar_defaults": "The base and the weekend nightly rate come from the "
                "pricing settings of the property (published as beta), the default minimum "
                "stay from its availability settings. A part that cannot be read is said "
                "to be unknown; a channel can have a minimum stay of its own.",
                "set_availability": "A night can be blocked, and one blocked by hand "
                "opened again. A night that Hospitable closes by a setting (advance notice, "
                "days between stays, how far ahead the calendar is open) or that an imported "
                "calendar "
                "blocks is closed again by them.",
                "price_rules": "Rule-sets made in Hospitable's calendar change the price of "
                "their dates by a percentage and can be listed and deleted only there: they "
                "are not part of the public API.",
                "read_messages": "A conversation can be read twice a minute, so a reading "
                "less than half a minute old is used again, and a third reading within the "
                "minute is not sent: the error says how many seconds are left. Scheduled "
                "messages and automatic replies are marked as automatic: they do not count "
                "as your answer.",
                "mark_read": "No mark-read endpoint is published; read state is kept locally.",
                "attachments": "Listed on each message as type (image or video) and url. The "
                "description does not say how long a link works, so a stored link is not "
                "relied on: a download always follows a fresh reading of the conversation. "
                "Pictures are downloaded, videos are only listed.",
                "guest_country": "The guest has a free-text location, not a country code.",
                "send_messages": "Two messages a minute can be sent to one reservation; a "
                "third waits. A message is delivered in the background: it is shown at once "
                "as it was sent, and the platform's own copy takes its place at a later "
                "sync. One that the conversation still does not show at a sync five minutes "
                "or more after it was sent is marked as possibly not delivered, and so is "
                "one whose conversation could not be read for a day; the mark is shown for "
                "a week and then the reply is dropped.",
                "invoices": "From the host side of the financials: accommodation, fees, "
                "discounts, adjustments and taxes, with the revenue as payout.",
            },
        )

    def credential_fields(self) -> list[CredentialField]:
        return [CredentialField("pat", "Hospitable Personal Access Token")]

    def login(self, values: dict[str, str]) -> None:
        self._secrets.set(HOSPITABLE_PAT, values["pat"].strip())
        status = self.check_auth()
        if not status.ok:
            self._secrets.delete(HOSPITABLE_PAT)
            # PAT_HELP names the command: the same advice at the end of the detail goes.
            detail = status.detail
            if detail.endswith(STORE_NEW):
                detail = (f"{detail.removesuffix(STORE_NEW).rstrip()} The token is mistyped "
                          "or expired, or it is limited to network addresses that this "
                          "computer is not one of.")
            else:
                # HTTP 403: the token is accepted, so it is neither mistyped nor expired.
                # What it lacks is a permission, and PAT_HELP says where one is given.
                detail = detail.removesuffix(MAY_NOT_READ).rstrip()
            # No token typed at all: that text ends with the help already.
            raise AuthError(detail if detail.endswith(PAT_HELP) else f"{detail} {PAT_HELP}")

    def check_auth(self) -> AuthStatus:
        try:
            self.client.call("GET", "/properties", params={"per_page": 1})
        except AuthError as exc:
            return AuthStatus(backend=self.name, ok=False, detail=str(exc))
        return AuthStatus(backend=self.name, ok=True, detail="token accepted",
                          rate_limit=self.client.rate_limit)

    # ----------------------------------------------------------------------- reads

    def _paged(self, path: str, params: dict[str, Any], *,
               patient: bool = True) -> Iterator[dict[str, Any]]:
        page = 1
        while True:
            body = self.client.call("GET", path, params={**params, "page": page},
                                    patient=patient) or {}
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
        # The two dates are compared with the check-in (`date_query`), so a stay that
        # began before `start` and is still running would be left out: the reading starts
        # earlier, and the stays that do not touch the window are dropped here.
        params = {
            "properties[]": self._property(),
            "start_date": (start - timedelta(days=LONGEST_STAY_DAYS)).isoformat(),
            "end_date": end.isoformat(),
            "date_query": "checkin",
            "status[]": list(LISTED_STATUSES),
            "include": "guest,financials",
            "per_page": 100,
        }
        result = [self._map_reservation(r) for r in self._paged("/reservations", params)]
        result = [r for r in result if r.arrival <= end and r.departure >= start]
        if modified_since is not None:
            # No time of the last change is published; filter on one if it is there.
            result = [r for r in result if r.modified_at is None or r.modified_at >= modified_since]
        return result

    def _map_reservation(self, r: dict[str, Any]) -> Reservation:
        guests = r.get("guests") or {}
        guest = r.get("guest") or {}
        financials = r.get("financials") or {}
        current = (r.get("reservation_status") or {}).get("current") or {}
        status = _status(current.get("category") or r.get("status"), current.get("sub_category"))
        if (status is not ReservationStatus.cancelled
                and str(r.get("stay_type") or "").lower() == "owner_stay"):
            # The owner's own stay: the nights are taken, but it is not a guest booking
            # to count, to invoice or to register.
            status = ReservationStatus.blocked
        first = (guest.get("first_name") or "").strip()
        last = (guest.get("last_name") or "").strip()
        currency = str(financials.get("currency") or self._currency)
        total = _minor((financials.get("guest") or {}).get("total_price"), currency)
        if total is None:
            total = _minor((financials.get("host") or {}).get("revenue"), currency)
        country = guest.get("country_code") or guest.get("country")
        return Reservation(
            backend=self.name,
            backend_id=str(r.get("id")),
            # `platform_id` is the code the guest sees on the booking site.
            airbnb_code=r.get("platform_id") or r.get("code") or None,
            status=status,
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
            currency=currency,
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
            why = str(status.get("reason") or "").upper() if isinstance(status, dict) else ""
            price = item.get("price")
            if isinstance(price, dict) and price.get("currency"):
                self._calendar_currency = str(price["currency"])
            result.append(
                CalendarDay(
                    day=day,
                    price=_minor(price, self._calendar_currency or self._currency),
                    min_stay=to_int(item["min_stay"]) if item.get("min_stay") else None,
                    available=available if isinstance(available, bool) else None,
                    reason={"RESERVED": "reserved", "BLOCKED": "blocked"}.get(why),
                )
            )
        return sorted(result, key=lambda d: d.day)

    def calendar_defaults(self) -> CalendarDefaults:
        """The base and the weekend nightly rate of the property and its default minimum
        stay by weekday.

        Two readings, each on its own: one that fails leaves its part unknown and adds a
        sentence to `problems`. It does not stop the other, and it is not reported as
        credentials that are wrong: the two are newer than the rest of the API (the
        pricing settings are published as beta), and a token may lack just these.
        """
        prop = self._property()
        problems: list[str] = []
        nightly = weekend = min_stay = None
        own: tuple[str, ...] = ()
        no_rates = no_stay = ""
        pricing = self._settings(
            f"/properties/{prop}/pricing", "the nightly and the weekend rate", problems)
        if pricing is not None:
            currency = pricing.get("currency") or self._calendar_currency or self._currency
            nightly = _rate(pricing.get("base_nightly_price"), currency)
            weekend = _rate(pricing.get("weekend_nightly_price"), currency)
        else:
            no_rates = problems[-1]
        availability = self._settings(
            f"/properties/{prop}/availability-settings", "the default minimum stay", problems)
        if availability is not None:
            min_stay, own = _min_stays(availability)
        else:
            no_stay = problems[-1]
        return CalendarDefaults(nightly=nightly, weekend=weekend, min_stay=min_stay,
                                own_min_stay=own, problems=tuple(problems),
                                price_problem=no_rates, min_stay_problem=no_stay)

    def _settings(self, path: str, what: str, problems: list[str]) -> dict[str, Any] | None:
        """One reading for `calendar_defaults`: the `data` of the answer, or None and a
        sentence in `problems`. Of an answer that is no use the sentence gives the status
        code only: neither its text nor advice about credentials."""
        try:
            response = self.client.request("GET", path)
            if response.status_code >= 400:
                reason = f"HTTP {response.status_code}"
            else:
                body = response.json() if response.content else None
                data = body.get("data") if isinstance(body, dict) else None
                if isinstance(data, dict):
                    return data
                reason = (f"HTTP {response.status_code} with an answer in another shape "
                          "than the published one")
        except ValueError:
            reason = "an answer that is not JSON"
        except RateLimitError:
            reason = "HTTP 429"
        except AuthError:
            reason = "no token is stored"
        except RentalkitError:
            reason = "no answer"
        problems.append(f"{self.name} did not give {what} ({reason}).")
        return None

    # ---------------------------------------------------------------------- writes

    def price_step(self) -> Decimal | None:
        """One minor unit of the currency the calendar is priced in."""
        return _unit(self._price_currency())

    def set_prices(self, ranges: list[PriceRange]) -> None:
        """Hospitable answers 202 and applies the change in the background, so a reading
        right after this call may still show the old values."""
        horizon = self._today() + timedelta(days=CALENDAR_HORIZON_DAYS)
        last = max((r.end for r in ranges), default=horizon)
        if last > horizon:
            raise NotSentError(
                f"Hospitable takes calendar changes up to {CALENDAR_HORIZON_DAYS} days ahead "
                f"(until {horizon}); these go on until {last}. Nothing was written."
            )
        currency = self._price_currency()
        unit = _unit(currency)
        for r in ranges:
            if r.price % unit != 0:
                raise NotSentError(
                    f"{r.price} cannot be written: the smallest amount in {currency} is "
                    f"{unit}. Nothing was written."
                )
        dates: list[dict[str, Any]] = []
        for r in ranges:
            for day in daterange(r.start, r.end):
                # `available` is left out on purpose: sending it could reopen blocked dates.
                entry: dict[str, Any] = {
                    "date": day.isoformat(),
                    "price": {"amount": _to_minor(r.price, currency)},
                }
                if r.min_stay is not None:
                    entry["min_stay"] = r.min_stay
                dates.append(entry)
        self._put_calendar(dates)

    def get_availability(self, start: date, end: date) -> list[CalendarDay]:
        """The calendar of the prices is the one a block is written to."""
        return self.get_calendar(start, end)

    def set_availability(self, days: list[date], available: bool) -> None:
        """Block nights, or make blocked ones bookable again. Only `available` is sent,
        so the price and the minimum stay of a night stay as they are. Answered with
        202 and applied in the background, like a price."""
        nights = sorted(set(days))
        horizon = self._today() + timedelta(days=CALENDAR_HORIZON_DAYS)
        if nights and nights[-1] > horizon:
            raise NotSentError(
                f"Hospitable takes calendar changes up to {CALENDAR_HORIZON_DAYS} days ahead "
                f"(until {horizon}); these go on until {nights[-1]}. Nothing was written."
            )
        self._put_calendar([{"date": day.isoformat(), "available": available}
                            for day in nights])

    def _put_calendar(self, dates: list[dict[str, Any]]) -> None:
        """Send a calendar change, in parts where it is long."""
        path = f"/properties/{self._property()}/calendar"
        taken = 0
        for part in chunks(dates, CALENDAR_CHUNK):
            try:
                self.client.call("PUT", path, json={"dates": part})
            except BackendError as exc:
                if not taken:
                    raise  # the first part: nothing of this change was taken before it
                # Not a refusal of the whole: the parts before this one were accepted
                # and are applied in the background.
                raise WriteError(
                    f"{str(exc).rstrip('. ')}. The {taken} date(s) sent before that had "
                    "been taken"
                ) from exc
            taken += len(part)

    def _price_currency(self) -> str:
        """The currency the calendar is priced in. A write carries none, so the amount
        has to be in the unit the platform expects: taken from a reading of the calendar,
        else from the property itself."""
        if self._calendar_currency is None:
            body = self.client.call("GET", f"/properties/{self._property()}")
            found = body if isinstance(body, dict) else {}
            # Published without an envelope; a `data` one is read too.
            if isinstance(found.get("data"), dict):
                found = found["data"]
            self._calendar_currency = str(found.get("currency") or self._currency)
        return self._calendar_currency

    # -------------------------------------------------------------------- messages

    @staticmethod
    def _legacy_id(reservation_id: str, m: dict[str, Any]) -> str:
        """The id earlier versions gave a message: a hash of time, sender and text. Two
        pictures sent in the same second, which carry no text, got the same one."""
        sender_type = str(m.get("sender_type") or "").lower()
        body = str(m.get("body") or "")
        return hashlib.sha1(
            f"{reservation_id}|{m.get('created_at')}|{sender_type}|{body}".encode()
        ).hexdigest()[:16]

    @staticmethod
    def _message_id(m: dict[str, Any], derived: str) -> str:
        """The published schema has no message id. `platform_id` is the id the booking
        site gave the message; it is 0 when there is none, and then the id is `derived`."""
        own = str(m.get("id") or "").strip()
        if own:
            return own
        platform_id = str(m.get("platform_id") or "").strip()
        if platform_id and platform_id != "0":
            platform = str(m.get("platform") or "").strip().lower()
            return f"{platform}-{platform_id}" if platform else platform_id
        return derived

    def _map_message(self, reservation_id: str, m: dict[str, Any], message_id: str,
                     earlier: list[str], *, shared: bool = False) -> Message:
        """`earlier`: the ids the store may hold this same message under."""
        sender_type = str(m.get("sender_type") or "").lower()
        sender = {"guest": Sender.guest, "host": Sender.host}.get(sender_type, Sender.system)
        if sender is Sender.host and str(m.get("source") or "").lower() in ("automated", "ai"):
            # A scheduled message or an automatic reply: sent in the host's name, but not
            # something the host wrote, so it does not count as the host's answer.
            sender = Sender.automatic

        def text(value: Any) -> str | None:
            return value if isinstance(value, str) and value else None

        attachments = [
            Attachment(
                backend=self.name,
                message_id=message_id,
                index=index,
                name=text(a.get("name")),
                # The published shape has only `type` (image or video) and `url`; a video
                # is documented as an MP4.
                mime_type=text(a.get("mime_type"))
                or ("video/mp4" if str(a.get("type") or "").lower() == "video" else None),
                url=text(a.get("url")),
            )
            for index, a in enumerate(m.get("attachments") or [])
            if isinstance(a, dict)
        ]
        # A message sent from here was first stored as it was sent, under its reference.
        reference = str(m.get("sent_reference_id") or "").strip()
        if reference:
            earlier = [*earlier, PENDING_PREFIX + reference]
        return Message(
            backend=self.name,
            id=message_id,
            reservation_id=reservation_id,
            sent_at=parse_dt(m.get("created_at")),
            sender=sender,
            body=str(m.get("body") or ""),
            read=None,
            attachments=attachments,
            previous_ids=earlier,
            previous_shared=shared,
            raw=m,
        )

    def list_messages(self, reservation_id: str) -> list[Message]:
        """The whole conversation, oldest message first.

        The published description does not say how long an attachment link works, so a
        stored link cannot be relied on: the links are for use right after this call, and
        a later call hands out those of its own moment. Only two readings a minute of one
        conversation are allowed: one that is less than half a minute old is given again,
        and a third request within the minute is not sent (the error says how many
        seconds are left).
        """
        now = self._clock()
        self._listed = {key: kept for key, kept in self._listed.items()
                        if now - kept[0] < READ_AGAIN_SECONDS}
        if reservation_id in self._listed:
            return [m.model_copy(deep=True) for m in self._listed[reservation_id][1]]
        self._asked = {key: recent for key, times in self._asked.items()
                       if (recent := [at for at in times if now - at < MINUTE])}
        asked = self._asked.get(reservation_id, [])
        if len(asked) >= PER_MINUTE:
            # Both readings a minute allows were made from here (a reply and a link that
            # did not work each end the reuse of a reading). A third would be refused,
            # so it is not sent.
            seconds = math.ceil(asked[0] + MINUTE - now)
            raise BackendError(
                f"{self.name} takes no more requests of this kind for the moment: this "
                "conversation was read twice within the last minute, which is all that is "
                "allowed, so it was not asked for again (the answer would have been HTTP "
                f"429). Try again in {seconds} second{'' if seconds == 1 else 's'}.")
        # A refusal for too many requests is waited for, like anywhere else, unless this
        # conversation was read from here within the last minute: then it is the limit
        # of this one conversation, and waiting for it would hold everything else up.
        patient = not asked
        self._asked[reservation_id] = [*asked, now]
        path = f"/reservations/{reservation_id}/messages"
        listed = [m for m in self._paged(path, {}, patient=patient) if isinstance(m, dict)]
        # Oldest first, whatever order the platform uses, so that the numbers given to
        # messages that would otherwise share an id are the same at every call.
        listed.sort(key=lambda m: str(m.get("created_at") or ""))
        hashes = [self._legacy_id(reservation_id, m) for m in listed]
        twins = Counter(hashes)
        nth: Counter[str] = Counter()
        seen: Counter[str] = Counter()
        messages: list[Message] = []
        for m, legacy in zip(listed, hashes, strict=True):
            # The id of a message while the booking site has given it none. Messages with
            # the same time, sender and text (two pictures sent in one second) are
            # numbered, and those that have an id by now are counted as well: the number
            # of a message must not change when another one gets its id.
            nth[legacy] += 1
            derived = f"m{legacy}" if nth[legacy] == 1 else f"m{legacy}-{nth[legacy]}"
            base = self._message_id(m, derived)
            seen[base] += 1
            message_id = base if seen[base] == 1 else f"{base}-{seen[base]}"
            # What the store may hold this message under: the hash earlier versions used,
            # and the derived id of a reading made before the booking site's id was there.
            earlier = [legacy] if message_id == derived else [legacy, derived]
            messages.append(self._map_message(reservation_id, m, message_id, earlier,
                                              shared=twins[legacy] > 1))
        self._listed[reservation_id] = (now, messages)
        return [m.model_copy(deep=True) for m in messages]

    def forget_reading(self, reservation_id: str) -> None:
        """A link of the reading kept for this conversation gave no file: the next
        reading asks the platform for new links. `fetch_attachment` ends the reuse
        itself when the link is refused; it cannot tell when the link answers HTTP 200
        with something that is no file (a login page), which only the caller sees."""
        self._listed.pop(reservation_id, None)

    def send_message(self, reservation_id: str, body: str) -> Message | None:
        """Answered with 202 and a reference: the message is delivered in the background
        and carries that reference when the conversation later holds it."""
        self._all_sends.wait()
        self._sends.wait(reservation_id)
        try:
            answer = self.client.call(
                "POST", f"/reservations/{reservation_id}/messages", json={"body": body})
        except WriteError:
            # The answer was lost and the reply may have gone out: what was read before
            # is out of date all the same. (After a refusal it still holds.)
            self._listed.pop(reservation_id, None)
            raise
        self._listed.pop(reservation_id, None)  # what was read before is out of date
        data = answer.get("data") if isinstance(answer, dict) else None
        reference = str(data.get("sent_reference_id") or "").strip() \
            if isinstance(data, dict) else ""
        if not reference:
            return None
        return Message(
            backend=self.name, id=PENDING_PREFIX + reference, reservation_id=reservation_id,
            sent_at=datetime.now(UTC), sender=Sender.host, body=body, read=None,
            raw={"sent_reference_id": reference},
        )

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
            # The next reading of that conversation asks the platform for new links.
            self._listed = {key: kept for key, kept in self._listed.items()
                            if all(m.id != attachment.message_id for m in kept[1])}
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
        body = self.client.call(
            "GET", f"/reservations/{reservation_id}", params={"include": "financials"}
        ) or {}
        return self._invoice_lines((body.get("data") or {}).get("financials"))

    def invoice_from_listing(self, reservation: Reservation) -> list[InvoiceLine]:
        """The money lines of a reservation from what the listing returned for it: the
        listing is asked with `include=guest,financials`, so no further call is made.
        Empty when the listing carried no financials."""
        return self._invoice_lines(reservation.raw.get("financials"))

    def guest_total(self, reservation: Reservation) -> Decimal | None:
        """What the guest paid in total, when the listing said so (`financials.guest.
        total_price`). `Reservation.total_price` is not always that: where the listing
        names no guest total it holds the host's revenue. None also for a total in
        another currency than the reservation's."""
        financials = reservation.raw.get("financials")
        guest = financials.get("guest") if isinstance(financials, dict) else None
        if not isinstance(financials, dict) or not isinstance(guest, dict):
            return None
        currency = str(financials.get("currency") or self._currency)
        total = guest.get("total_price")
        if isinstance(total, dict) and str(total.get("currency") or currency) != currency:
            return None
        return _minor(total, currency)

    def money_details(self, reservation: Reservation) -> MoneyDetails | None:
        """How the money of a reservation is made up, from the `financials` the listing
        returned for it: the host side with the price of each night, and what the guest
        was charged. No call is made. None when the listing carried no financials."""
        financials = reservation.raw.get("financials")
        if not isinstance(financials, dict):
            return None
        currency = str(financials.get("currency") or self._currency)

        def amount(value: Any) -> Decimal | None:
            if isinstance(value, dict) and str(value.get("currency") or currency) != currency:
                return None
            return _minor(value, currency)

        def parts(found: Any) -> tuple[tuple[str, Decimal], ...]:
            items = found if isinstance(found, list) else []
            return tuple((str(item.get("label") or ""), value) for item in items
                         if isinstance(item, dict) and (value := amount(item)) is not None)

        def listed(title: str, found: Any) -> MoneyGroup | None:
            items = parts(found)
            if not items:
                return None
            return MoneyGroup(title, sum((value for _, value in items), Decimal(0)), items)

        def side(given: Any, total_label: str, total_key: str,
                 accommodation: MoneyGroup | None, names: tuple[tuple[str, str], ...],
                 ) -> MoneySide | None:
            if not isinstance(given, dict):
                return None
            groups = [accommodation, *(listed(title, given.get(key)) for title, key in names)]
            total = amount(given.get(total_key))
            kept = tuple(group for group in groups if group is not None)
            return MoneySide(total_label, total, kept) if kept or total is not None else None

        def accommodation(given: Any, nights: Any = None) -> MoneyGroup | None:
            item = given.get("accommodation") if isinstance(given, dict) else None
            total = amount(item)
            below = parts(nights)
            label = str(item.get("label") or "") if isinstance(item, dict) else ""
            if not below and total is not None and label.lower() not in ("", "accommodation"):
                below = ((label, total),)  # how it is worked out: "152.00 x 4 nights"
            return MoneyGroup("Accommodation", total, below) \
                if total is not None or below else None

        host, guest = financials.get("host"), financials.get("guest")
        nights = host.get("accommodation_breakdown") if isinstance(host, dict) else None
        details = MoneyDetails(
            currency=currency,
            host=side(host, "Net revenue", "revenue", accommodation(host, nights), (
                ("Guest fees", "guest_fees"), ("Discounts", "discounts"),
                ("Host fees", "host_fees"), ("Adjustments", "adjustments"),
                ("Taxes", "taxes"))),
            guest=side(guest, "Total price", "total_price", accommodation(guest), (
                ("Fees", "fees"), ("Discounts", "discounts"),
                ("Adjustments", "adjustments"), ("Taxes", "taxes"))),
        )
        return details if details.host or details.guest else None

    def _invoice_lines(self, financials: Any) -> list[InvoiceLine]:
        """The host side of a `financials` object as money lines. One reading for the
        answer about a single reservation and for an entry of the listing, so that both
        give the same lines. Anything that is not the published shape gives no line."""
        if not isinstance(financials, dict) or not isinstance(financials.get("host"), dict):
            return []
        currency = str(financials.get("currency") or self._currency)
        host = financials["host"]
        lines: list[InvoiceLine] = []

        def add(kind: InvoiceKind, description: str, value: Any) -> None:
            amount = _minor(value, currency)
            if amount is not None:
                lines.append(InvoiceLine(kind=kind, description=description, amount=amount,
                                         currency=currency))

        def each(name: str) -> list[dict[str, Any]]:
            found = host.get(name)
            return [item for item in found if isinstance(item, dict)] \
                if isinstance(found, list) else []

        add(InvoiceKind.accommodation, "Accommodation", host.get("accommodation"))
        for fee in each("guest_fees"):
            label = str(fee.get("label") or "Guest fee")
            add(classify_line(label, default=InvoiceKind.other), label, fee)
        for fee in each("host_fees"):
            add(InvoiceKind.host_fee, str(fee.get("label") or "Host fee"), fee)
        # Discounts and adjustments come with their sign (a discount is negative), so
        # the lines add up to the revenue.
        for discount in each("discounts"):
            add(InvoiceKind.other, str(discount.get("label") or "Discount"), discount)
        for adjustment in each("adjustments"):
            add(InvoiceKind.other, str(adjustment.get("label") or "Adjustment"), adjustment)
        for tax in each("taxes"):
            add(InvoiceKind.tax, str(tax.get("label") or "Tax"), tax)
        add(InvoiceKind.payout, "Host revenue", host.get("revenue"))
        return lines
