"""The price history: what every night cost, and what it cost before.

The table `price_history` of the store holds a row for a night whenever it is seen or
written with another price or minimum stay than its newest row says. Rows are only ever
added, so the earlier rows of a night are its earlier versions. They come from two
places:

- a write (`prices.apply_plan`): the calendar as it was read before the write, and what
  it held after it. The audit records of the writes made before this table existed are
  read once, oldest first, so the history starts with the first write ever made here;
- a reading of the calendar (`note_calendar`): the dry run of a price file, the calendar
  on the page *Prices*, the check of the saved periods, `rentalkit prices history
  record`. A price that was changed on the platform itself gets into the history with
  the next such reading, dated with the reading: when it was changed there is not known.

Everything else here only reads the table: the changes, the numbers for each month and
each saved period, the prices as they were on a day (as a price file), and all versions
as a CSV for a spreadsheet.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from ..backends.base import RentalBackend
from ..backends.util import daterange
from ..errors import RentalkitError
from ..models import CalendarDay, PricePeriod, PriceVersion, SavedPeriod
from ..store import Store
from . import prices

CALENDAR = "calendar"  # the source of a row that a reading of the calendar added
WRITE_ACTION = "prices.apply"  # the audit records of the price writes
BACKFILL_KEY = "price_history.backfilled"
NO_PERIOD = "(no saved period)"
CSV_HEADER = ("night", "weekday", "price", "min_stay", "period", "seen_at", "source",
              "audit_record")
EMPTY = ("The price history is empty. It fills by itself with every price file that is "
         "written and every reading of the calendar; `rentalkit prices history record` "
         "(or the button Record the calendar now) reads the calendar and keeps what it "
         "shows.")
_CENT = Decimal("0.01")
_Night = tuple[date, Decimal | None, int | None]


# ------------------------------------------------------------------------ recording


def _nights(runs: Iterable[Any]) -> Iterator[_Night]:
    """The nights of the runs `[first, last, price, min_stay]` of an audit record."""
    for first, last, price, min_stay in runs:
        amount = None if price is None else Decimal(str(price))
        for day in daterange(date.fromisoformat(first), date.fromisoformat(last)):
            yield day, amount, min_stay


def _record_write(store: Store, backend: str, audit_id: int, detail: dict[str, Any],
                  at: str | None = None) -> int:
    """Keep what the audit record of a price write says: the calendar before it, as
    read from the platform, and what it held after it, as written.

    After a write that the platform took and had not shown everywhere when the waiting
    ended, or whose check could not be made, the written prices are kept as what the
    nights cost: the platform has them. After a write that failed, only what the
    calendar showed is kept.
    """
    added = store.record_prices(backend, _nights(detail.get("before") or ()),
                                source=CALENDAR, audit_id=audit_id, at=at)
    shown = detail.get("after")
    after = {day: (price, min_stay) for day, price, min_stay in _nights(shown or ())}
    taken = detail.get("write_error") is None
    if taken and (shown is None or detail.get("pending")):
        for day, price, min_stay in _nights(detail.get("ranges") or ()):
            earlier = after.get(day, (None, None))[1]
            after[day] = (price, earlier if min_stay is None else min_stay)
    added += store.record_prices(
        backend, ((day, price, min_stay) for day, (price, min_stay) in after.items()),
        source=str(detail.get("origin") or "csv"), audit_id=audit_id, at=at)
    return added


def backfill(store: Store) -> bool:
    """Read the audit records of the price writes into the history, once: oldest first,
    each dated as the record is. Returns whether it was done now."""
    if store.get_meta(BACKFILL_KEY):
        return False
    for record in reversed(store.audit_actions(WRITE_ACTION, limit=None)):
        _record_write(store, record["backend"], record["id"], record["detail"],
                      at=record["ts"])
    store.set_meta(BACKFILL_KEY, datetime.now(UTC).isoformat(timespec="seconds"))
    return True


def note_write(store: Store, backend: str, audit_id: int, detail: dict[str, Any]) -> None:
    """Keep a price write that has just been recorded as the audit record `audit_id`."""
    if not backfill(store):  # the first time, the record was read with the earlier ones
        _record_write(store, backend, audit_id, detail)


def note_calendar(store: Store, backend: str, calendar: Iterable[CalendarDay]) -> int:
    """Keep what a reading of the calendar showed, where the history says otherwise.
    Returns how many nights were new or had changed."""
    backfill(store)
    return store.record_prices(
        backend, ((day.day, day.price, day.min_stay) for day in calendar), source=CALENDAR)


@dataclass(frozen=True)
class Recorded:
    nights: int  # how many nights the calendar gave a price for
    added: int  # how many of them were new to the history or had changed


def record(backend: RentalBackend, store: Store, first: date, last: date) -> Recorded:
    """Read the calendar of `first`..`last` and keep what it shows. The platform is only
    read."""
    if last < first:
        raise RentalkitError("the last night is before the first")
    calendar = backend.get_calendar(first, last)
    return Recorded(nights=sum(1 for day in calendar if day.price is not None),
                    added=note_calendar(store, backend.name, calendar))


# -------------------------------------------------------------------------- reading


def versions(store: Store, backend: str, *, first: date | None = None,
             last: date | None = None) -> list[PriceVersion]:
    """Every version of the nights in the span, by night and then oldest first."""
    backfill(store)
    return store.price_history(backend, first=first, last=last)


def _by_night(found: Iterable[PriceVersion]) -> dict[date, list[PriceVersion]]:
    nights: dict[date, list[PriceVersion]] = {}
    for version in found:
        nights.setdefault(version.night, []).append(version)
    return nights


@dataclass(frozen=True)
class Change:
    """A run of nights that got another price or minimum stay at one moment."""

    when: datetime
    source: str
    audit_id: int | None
    start: date
    end: date
    old_price: Decimal | None  # None: the nights were seen for the first time
    price: Decimal
    old_min_stay: int | None
    min_stay: int | None

    @property
    def nights(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def first_seen(self) -> bool:
        return self.old_price is None

    @property
    def change_pct(self) -> Decimal | None:
        if not self.old_price:
            return None
        return ((self.price - self.old_price) * 100 / self.old_price).quantize(
            Decimal("0.1"), rounding=ROUND_HALF_UP)


def changes(found: Iterable[PriceVersion], *, first_seen: bool = False) -> list[Change]:
    """What changed, newest first: consecutive nights that went from one price and
    minimum stay to another at the same moment are one row. With `first_seen`, also the
    first time each night was seen (it has no earlier price)."""
    rows: list[Change] = []
    for night, its in sorted(_by_night(found).items()):
        previous: PriceVersion | None = None
        for version in its:
            if previous is not None or first_seen:
                row = Change(
                    when=version.seen_at, source=version.source, audit_id=version.audit_id,
                    start=night, end=night,
                    old_price=previous.price if previous else None, price=version.price,
                    old_min_stay=previous.min_stay if previous else None,
                    min_stay=version.min_stay)
                rows.append(row)
            previous = version
    rows.sort(key=lambda row: (row.when, row.source, row.audit_id or 0, row.start))
    merged: list[Change] = []
    for row in rows:
        last = merged[-1] if merged else None
        if (
            last is not None
            and (last.when, last.source, last.audit_id) == (row.when, row.source, row.audit_id)
            and last.end + timedelta(days=1) == row.start
            and (last.old_price, last.price) == (row.old_price, row.price)
            and (last.old_min_stay, last.min_stay) == (row.old_min_stay, row.min_stay)
        ):
            merged[-1] = Change(**{**last.__dict__, "end": row.end})
        else:
            merged.append(row)
    merged.sort(key=lambda row: row.start)
    # Two writes may fall into one second: the later one has the higher audit record.
    merged.sort(key=lambda row: (row.when, row.audit_id or 0), reverse=True)
    return merged


@dataclass(frozen=True)
class Numbers:
    """The nights of a month or of a saved period, in numbers."""

    label: str
    start: date
    end: date
    nights: int  # the nights the history knows
    average: Decimal  # what a night costs now
    lowest: Decimal
    highest: Decimal
    first_average: Decimal  # what the same nights cost when they were first seen
    changed: int  # how many of the nights have had other values since
    versions: int  # at how many moments one of these nights was changed

    @property
    def change_pct(self) -> Decimal | None:
        if not self.first_average or self.first_average == self.average:
            return None
        return ((self.average - self.first_average) * 100 / self.first_average).quantize(
            Decimal("0.1"), rounding=ROUND_HALF_UP)


def _average(amounts: list[Decimal]) -> Decimal:
    return (sum(amounts, Decimal(0)) / len(amounts)).quantize(_CENT, rounding=ROUND_HALF_UP)


def _numbers(label: str, nights: dict[date, list[PriceVersion]]) -> Numbers:
    now = [its[-1].price for its in nights.values()]
    moments = {(version.seen_at, version.source, version.audit_id)
               for its in nights.values() for version in its[1:]}
    return Numbers(
        label=label, start=min(nights), end=max(nights), nights=len(nights),
        average=_average(now), lowest=min(now), highest=max(now),
        first_average=_average([its[0].price for its in nights.values()]),
        changed=sum(1 for its in nights.values() if len(its) > 1),
        versions=len(moments))


def by_month(found: Iterable[PriceVersion]) -> list[Numbers]:
    """The numbers of each month that has a night in the history."""
    months: dict[str, dict[date, list[PriceVersion]]] = {}
    for night, its in _by_night(found).items():
        months.setdefault(night.strftime("%Y-%m"), {})[night] = its
    return [_numbers(month, months[month]) for month in sorted(months)]


def by_period(found: Iterable[PriceVersion], saved: Iterable[SavedPeriod]) -> list[Numbers]:
    """The numbers of each saved period that has a night in the history, by first night,
    and at the end those of the nights that are in no saved period."""
    nights = _by_night(found)
    rows: list[Numbers] = []
    for period in sorted(saved, key=lambda p: p.start):
        its = {night: nights.pop(night) for night in daterange(period.start, period.end)
               if night in nights}
        if its:
            rows.append(_numbers(period.name.strip() or "(no name)", its))
    if nights:
        rows.append(_numbers(NO_PERIOD, nights))
    return rows


def moment(text: str, tz: tzinfo = UTC) -> datetime:
    """The moment `text` names: a day (`2026-12-03`, then its end) or a day and a time
    (`2026-12-03T10:15`), in the time zone `tz` where it names none."""
    text = text.strip()
    try:
        if len(text) == 10:
            return datetime.combine(date.fromisoformat(text), time(23, 59, 59), tzinfo=tz)
        found = datetime.fromisoformat(text)
    except ValueError:
        raise RentalkitError(
            f"{text!r} is not a day or a moment: write 2026-12-03 or 2026-12-03T10:15"
        ) from None
    return found if found.tzinfo else found.replace(tzinfo=tz)


def as_of(found: Iterable[PriceVersion], when: datetime) -> dict[date, PriceVersion]:
    """What each night cost at `when`: its newest version that is not newer than that.
    A night that was not known then is left out."""
    held: dict[date, PriceVersion] = {}
    for night, its in _by_night(found).items():
        then = [version for version in its if version.seen_at <= when]
        if then:
            held[night] = then[-1]
    return held


def periods_as_of(
    found: Iterable[PriceVersion], saved: Iterable[SavedPeriod], when: datetime
) -> list[PricePeriod]:
    """The prices as they were at `when`, as the periods of a price file. A night takes
    the name, and the way it moves to another year, of the saved period it lies in."""
    named = {night: period for period in saved
             for night in daterange(period.start, period.end)}
    nights = []
    for night, version in as_of(found, when).items():
        period = named.get(night)
        nights.append(prices.Night(
            day=night, price=version.price, min_stay=version.min_stay,
            name=period.name if period else "", moves=period.moves if period else "date"))
    return prices.periods_from_nights(nights)


def write_csv(found: Iterable[PriceVersion], saved: Iterable[SavedPeriod]) -> str:
    """Every version as a row, for a spreadsheet: the night, its weekday, the price and
    the minimum stay, the saved period the night lies in, when it was seen or written
    with these values, where the row came from and the audit record of its write."""
    named = {night: period.name.strip() for period in saved
             for night in daterange(period.start, period.end)}
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for version in found:
        writer.writerow([
            version.night.isoformat(), version.night.strftime("%a"), version.price,
            "" if version.min_stay is None else version.min_stay,
            named.get(version.night, ""), version.seen_at.isoformat(timespec="seconds"),
            version.source, "" if version.audit_id is None else version.audit_id,
        ])
    return out.getvalue()
