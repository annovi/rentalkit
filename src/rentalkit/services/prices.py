"""F1: price update from CSV. Parse, validate, diff, apply, verify, audit."""

from __future__ import annotations

import csv
import io
import logging
import re
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from ..backends.base import RentalBackend, require
from ..backends.util import daterange
from ..errors import BackendError, ConfigError, NotSentError, RentalkitError, WriteError
from ..models import (
    MIN_STAY_LIMITS,
    MOVES,
    PERIOD_NAME_LIMIT,
    PRICE_FILE_FIELDS,
    CalendarDay,
    PricePeriod,
    PriceRange,
    Reservation,
    ReservationStatus,
    name_key,
    weekend_night,
)
from ..store import Store

log = logging.getLogger("rentalkit.prices")

# Seconds between the readings that wait for a write the platform applies in the
# background: short at first, since such a write mostly shows within a few seconds.
SETTLE_PAUSES = (2, 3, 5, 10, 15, 25)
# What can stand between the columns of a price file. Which one a file uses is taken from
# its header line; the comma comes first, so it is the one when none or two tie.
SEPARATORS = (",", ";", "\t")
# The header names that stand for a field, next to the ones the configuration names
# under [prices.columns].
HEADER_NAMES: dict[str, tuple[str, ...]] = {
    "start_date": ("start_date", "from"),
    "end_date": ("end_date", "to"),
    "date": ("date",),
    "price": ("price", "price_sun_thu"),
    "weekend_price": ("weekend_price", "price_fri_sat"),
    "min_stay": ("min_stay", "min_nights"),
    "name": ("name", "period"),
    "moves": ("moves",),
}
# The currency codes of ISO 4217 (with a few that were replaced not long ago, for the
# files of those years). One of them at the end of a price header is not part of its
# name: price_eur. Any other ending is: `price_min` and `price_old` are not the price.
CURRENCY_CODES = frozenset((
    "AED", "AFN", "ALL", "AMD", "ANG", "AOA", "ARS", "AUD", "AWG", "AZN", "BAM", "BBD", "BDT",
    "BGN", "BHD", "BIF", "BMD", "BND", "BOB", "BRL", "BSD", "BTN", "BWP", "BYN", "BZD", "CAD",
    "CDF", "CHF", "CLF", "CLP", "CNY", "COP", "CRC", "CUP", "CVE", "CZK", "DJF", "DKK", "DOP",
    "DZD", "EGP", "ERN", "ETB", "EUR", "FJD", "FKP", "GBP", "GEL", "GHS", "GIP", "GMD", "GNF",
    "GTQ", "GYD", "HKD", "HNL", "HRK", "HTG", "HUF", "IDR", "ILS", "INR", "IQD", "IRR", "ISK",
    "JMD", "JOD", "JPY", "KES", "KGS", "KHR", "KMF", "KPW", "KRW", "KWD", "KYD", "KZT", "LAK",
    "LBP", "LKR", "LRD", "LSL", "LYD", "MAD", "MDL", "MGA", "MKD", "MMK", "MNT", "MOP", "MRU",
    "MUR", "MVR", "MWK", "MXN", "MYR", "MZN", "NAD", "NGN", "NIO", "NOK", "NPR", "NZD", "OMR",
    "PAB", "PEN", "PGK", "PHP", "PKR", "PLN", "PYG", "QAR", "RON", "RSD", "RUB", "RWF", "SAR",
    "SBD", "SCR", "SDG", "SEK", "SGD", "SHP", "SLE", "SLL", "SOS", "SRD", "SSP", "STN", "SVC",
    "SYP", "SZL", "THB", "TJS", "TMT", "TND", "TOP", "TRY", "TTD", "TWD", "TZS", "UAH", "UGX",
    "USD", "UYI", "UYU", "UYW", "UZS", "VED", "VES", "VND", "VUV", "WST", "XAF", "XCD", "XCG",
    "XOF", "XPF", "YER", "ZAR", "ZMW", "ZWG", "ZWL",
))
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
# The header the first version of the price file had; `min_stay` could be left out.
_OLD_HEADER = ("start_date", "end_date", "price", "min_stay")
_WHAT = {
    "start_date": "the first night", "end_date": "the last night", "date": "the night",
    "price": "the price", "weekend_price": "the weekend price",
    "min_stay": "the minimum stay", "name": "the name", "moves": "how the period moves",
}


def money(value: Decimal | None) -> str:
    """An amount as it is shown: with the decimals it has, at least two and at most the
    four a currency can have.

    Two fixed decimals would show a price in a three-decimal currency, or one with a
    third decimal typed into the file, as another amount than is compared and written.
    """
    if value is None:
        return ""
    exponent = value.as_tuple().exponent
    places = min(4, max(2, -exponent)) if isinstance(exponent, int) else 2
    return f"{value:.{places}f}"


@dataclass(frozen=True)
class CsvIssue:
    line: int
    message: str

    def __str__(self) -> str:
        return f"line {self.line}: {self.message}"


class PriceCsvError(RentalkitError):
    def __init__(self, issues: list[CsvIssue]) -> None:
        self.issues = issues
        super().__init__(
            f"{len(issues)} problem(s) in the price CSV:\n" + "\n".join(f"  {i}" for i in issues)
        )


@dataclass(frozen=True)
class PriceFile:
    """What a price file holds, and how it was read."""

    periods: list[PricePeriod]  # by first night; no two share a night
    columns: dict[str, str]  # field -> the header of the column it was read from
    unused: list[str]  # the headers of the columns that were left alone

    @property
    def old_header(self) -> bool:
        """Whether the file has exactly the columns of the first version (`start_date`,
        `end_date`, `price` and, or not, `min_stay`), so that nothing has to be said
        about how it was read."""
        return not self.unused and all(
            field in _OLD_HEADER and header == field for field, header in self.columns.items())

    @property
    def weekend_periods(self) -> int:
        """How many of the periods have a price of their own for Friday and Saturday."""
        return sum(1 for period in self.periods if period.weekend_price is not None)


def describe_reading(found: PriceFile, limit: int = 12) -> list[str]:
    """How a price file was read, in sentences for the dry run and the preview: which
    column each field was read from, which columns were left alone (the first `limit`
    of them by name) and how many of the periods have a weekend price.

    Nothing for a file with the header of the first version: there is nothing to say
    about how that one was read.
    """
    if found.old_header:
        return []
    read = ", ".join(f"{_WHAT[name]} from {header!r}" for name, header in found.columns.items())
    lines = [f"Read: {read}."]
    if found.unused:
        more = len(found.unused) - limit
        names = ", ".join(repr(header[:60]) for header in found.unused[:limit])
        lines.append(f"Not used: {names}{f' and {more} more' if more > 0 else ''}.")
    count = len(found.periods)
    lines.append(
        f"{count} period{'' if count == 1 else 's'}, {found.weekend_periods} with a price of "
        "its own for the nights of Friday and Saturday.")
    return lines


@dataclass(frozen=True)
class Night:
    """One night and what it costs, as a row for one night or a day of a calendar gives
    it."""

    day: date
    price: Decimal
    min_stay: int | None = None
    name: str = ""
    moves: str = "date"


def parse_price_csv(
    text: str, *, today: date, min_price: Decimal, max_price: Decimal
) -> list[PriceRange]:
    """Parse and validate. Every problem is collected and reported together.

    The ranges to write, row by row: a period with a weekend price comes as the runs of
    nights it is made of. `read_price_file` gives the periods themselves, with their
    names, and says how the columns were read.
    """
    found = read_price_file(text, today=today, min_price=min_price, max_price=max_price)
    return [r for period in found.periods for r in expand([period])]


def read_price_file(
    text: str, *, min_price: Decimal, max_price: Decimal, today: date | None = None,
    columns: Mapping[str, Sequence[str] | str] | None = None,
) -> PriceFile:
    """Read a price file into periods. Every problem is collected and reported together,
    with its line, as one PriceCsvError.

    The separator (comma, semicolon or tab) is taken from the header line. The columns
    are found by their header names (`HEADER_NAMES`, without regard to case; a price
    header may end with a currency, `price_eur`); `columns` names other headers, per
    field, as `[prices.columns]` of the configuration does, and wins over the built-in
    names. Every other column is left alone and named in the result.

    A file has a first and a last night in each row, or a `date`: then a row is one
    night, and the nights are put together into periods (`periods_from_nights`).

    With `today`, a first night before it is a problem; without, the past is allowed
    (a file that is only taken over as periods). Both prices must be inside the guard
    rails `min_price`..`max_price`.
    """
    text = text.lstrip("﻿")
    reader = csv.reader(io.StringIO(text), delimiter=_separator(text))
    try:
        header = [(name or "").strip() for name in next(reader, [])]
    except csv.Error as exc:
        raise PriceCsvError([CsvIssue(1, f"the header cannot be read as CSV ({exc})")]) from None
    found, problems = _find_columns(header, columns or {})
    if problems:
        raise PriceCsvError([CsvIssue(1, problem) for problem in problems])
    labels = {name: header[index] for name, index in found.items()}
    by_night = "date" in found
    first_label = labels["date" if by_night else "start_date"]

    issues: list[CsvIssue] = []
    parsed: list[tuple[int, PricePeriod]] = []
    try:
        for row in reader:
            line = reader.line_num
            cells = [cell.strip() for cell in row[:len(header)]]
            if not any(cells):
                continue
            # A row may be shorter than the header: what it lacks is empty.
            value = {name: cells[index] if index < len(cells) else ""
                     for name, index in found.items()}
            before = len(issues)
            if by_night:
                start = end = _date(value["date"], first_label, line, issues)
            else:
                start = _date(value["start_date"], first_label, line, issues)
                end = _date(value["end_date"], labels["end_date"], line, issues)
                if start and end and start > end:
                    issues.append(CsvIssue(
                        line, f"{first_label} {start} is after {labels['end_date']} {end}"))
            if today is not None and start and start < today:
                issues.append(CsvIssue(
                    line, f"{first_label} {start} is in the past (today is {today})"))
            price = _price(value["price"], labels["price"], line, issues, min_price, max_price)
            weekend = None
            if value.get("weekend_price"):
                weekend = _price(value["weekend_price"], labels["weekend_price"], line, issues,
                                 min_price, max_price)
            min_stay = _min_stay(value.get("min_stay", ""), labels.get("min_stay", ""), line,
                                 issues)
            name = value.get("name", "")
            problem = name_problem(name)
            if problem:
                issues.append(CsvIssue(line, f"{labels['name']} {name[:20]!r} {problem}"))
            moves = value.get("moves", "").lower() or "date"
            if moves not in MOVES:
                issues.append(CsvIssue(
                    line, f"{labels['moves']} {value['moves']!r} is not one of "
                          f"{', '.join(MOVES)} (or empty, for date)"))
            if len(issues) == before and start and end and price is not None:
                if weekend is not None and (weekend == price or by_night):
                    # A row for one night has one price: the one of its weekday.
                    price = weekend if by_night and weekend_night(start) else price
                    weekend = None
                parsed.append((line, PricePeriod(
                    start=start, end=end, price=price, weekend_price=weekend,
                    min_stay=min_stay, name=name, moves=moves)))
    except csv.Error as exc:
        issues.append(CsvIssue(reader.line_num, f"cannot be read as CSV ({exc})"))

    parsed.sort(key=lambda item: item[1].start)
    for (prev_line, prev), (line, current) in zip(parsed, parsed[1:], strict=False):
        if current.start <= prev.end:
            issues.append(CsvIssue(
                line, f"the night {current.start} is on line {prev_line} as well" if by_night
                else f"overlaps the range on line {prev_line}"))
    if not parsed and not issues:
        issues.append(CsvIssue(1, "the file has no price rows"))
    if issues:
        raise PriceCsvError(sorted(issues, key=lambda i: i.line))
    periods = [item[1] for item in parsed]
    if by_night:
        periods = periods_from_nights(
            Night(p.start, p.price, p.min_stay, p.name, p.moves) for p in periods)
    return PriceFile(
        periods=periods,
        columns={name: labels[name] for name in PRICE_FILE_FIELDS if name in labels},
        unused=[name for index, name in enumerate(header)
                if name and index not in found.values()],
    )


def _separator(text: str) -> str:
    """What stands between the columns: the one of comma, semicolon and tab that the
    header line holds most often outside quotes; the comma when it holds none."""
    counts = dict.fromkeys(SEPARATORS, 0)
    quoted = False
    for char in text:
        if char == '"':
            quoted = not quoted
        elif not quoted:
            if char in "\r\n":
                break
            if char in counts:
                counts[char] += 1
    return max(SEPARATORS, key=lambda separator: counts[separator])


def _header_field(header: str) -> str | None:
    """The field a header name stands for by itself, or None."""
    key = header.strip().lower()
    for name, names in HEADER_NAMES.items():
        if key in names:
            return name
    bare, _, ending = key.rpartition("_")
    if ending.upper() in CURRENCY_CODES:
        for name in ("price", "weekend_price"):
            if bare in HEADER_NAMES[name]:
                return name
    return None


def _find_columns(
    header: list[str], configured: Mapping[str, Sequence[str] | str]
) -> tuple[dict[str, int], list[str]]:
    """Which column of the file each field is read from, and what is wrong with the
    header: a field that two columns stand for, a field the file must have and lacks."""
    unknown = sorted(name for name in configured if name not in PRICE_FILE_FIELDS)
    if unknown:
        raise ConfigError(
            f"[prices.columns] names {', '.join(unknown)}: a price file has the fields "
            f"{', '.join(PRICE_FILE_FIELDS)}. Correct the configuration.")
    keys = [name.lower() for name in header]
    found: dict[str, int] = {}
    problems: list[str] = []
    # What the configuration names comes first: it chooses, whatever else the file has.
    for name in PRICE_FILE_FIELDS:
        wanted = configured.get(name) or ()
        for other in ([wanted] if isinstance(wanted, str) else wanted):
            key = other.strip().lower()
            if key and key in keys:
                index = keys.index(key)
                taken = [field for field, at in found.items() if at == index]
                if taken:
                    problems.append(
                        f"[prices.columns] names the column {header[index]!r} for both "
                        f"{taken[0]} and {name}: a column is read as one field")
                found[name] = index
                break
    for name in PRICE_FILE_FIELDS:
        if name in found:
            continue
        columns = [index for index, key in enumerate(keys)
                   if index not in found.values() and _header_field(key) == name]
        if len(columns) > 1:
            problems.append(
                f"the columns {' and '.join(repr(header[index]) for index in columns)} both "
                f"stand for {_WHAT[name]}: say which one to read under [prices.columns] in "
                f"the configuration ({name} = \"...\")")
        if columns:
            found[name] = columns[0]
    # A row for one night: only in a file that has neither a first nor a last night.
    if "start_date" in found or "end_date" in found:
        found.pop("date", None)
    missing: list[str] = []
    if "date" not in found:
        if "start_date" not in found and "end_date" not in found:
            missing.append("the first and the last night (start_date and end_date, or from "
                           "and to; or date, in a file with one row for each night)")
        elif "start_date" not in found:
            missing.append("the first night (start_date or from)")
        elif "end_date" not in found:
            missing.append("the last night (end_date or to)")
    if "price" not in found:
        missing.append("the price (price or price_sun_thu, also with a currency at the end: "
                       "price_eur)")
    if missing:
        has = ", ".join(name for name in header if name) or "no column names"
        problems.append(
            f"missing header column(s): {'; '.join(missing)}. The file has: {has[:300]}. A "
            "column under another name is named under [prices.columns] in the "
            "configuration, for example price = \"nightly_rate\"")
    return found, problems


def name_problem(name: str) -> str | None:
    """Why this text cannot be the name of a period, or None. It is taken as it is
    stored: without the blanks around it."""
    if len(name) > PERIOD_NAME_LIMIT:
        return f"is longer than {PERIOD_NAME_LIMIT} characters"
    if any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in name):
        return "holds a control character (a tab or a line break, say)"
    return None


def _date(text: str, column: str, line: int, issues: list[CsvIssue]) -> date | None:
    try:
        # Ten characters that `fromisoformat` takes can also be a week date (2027-W01-1).
        if not _ISO_DATE.match(text):
            raise ValueError
        return date.fromisoformat(text)
    except ValueError:
        issues.append(CsvIssue(line, f"{column} {text!r} is not a YYYY-MM-DD date"))
        return None


def _price(
    text: str, column: str, line: int, issues: list[CsvIssue], low: Decimal, high: Decimal
) -> Decimal | None:
    try:
        price = Decimal(text)
        if not price.is_finite():
            raise InvalidOperation
    except InvalidOperation:
        issues.append(CsvIssue(line, f"{column} {text!r} is not a number (use a decimal point)"))
        return None
    if not low <= price <= high:
        issues.append(CsvIssue(line, f"{column} {price} is outside the guard rails {low}..{high}"))
        return None
    return price


def _min_stay(text: str, column: str, line: int, issues: list[CsvIssue]) -> int | None:
    if not text:
        return None
    low, high = MIN_STAY_LIMITS
    try:
        value = int(text)
    except ValueError:
        issues.append(CsvIssue(line, f"{column} {text!r} is not a whole number"))
        return None
    if not low <= value <= high:
        issues.append(CsvIssue(line, f"{column} {value} is outside {low}..{high}"))
        return None
    return value


def periods_from_nights(nights: Iterable[Night]) -> list[PricePeriod]:
    """Put single nights together into periods.

    Consecutive nights with the same name, minimum stay and `moves` form a group. A
    group whose nights from Sunday to Thursday have one price, and whose nights of
    Friday and Saturday have one price, is one period: with a weekend price when the two
    differ, and with the price alone when the group has only weekend nights or only the
    others. Any other group is split where one of these two prices changes, and each
    part is such a period. Nights that are not consecutive never share a period.

    So a night with a price of its own (a holiday, say) stands alone, and the nights
    before and after it keep their weekend price. Runs of nights with one price would
    lose it: each Friday and Saturday would be a period of two dates, which lie on
    other weekdays in another year.
    """
    groups: list[list[Night]] = []
    for night in sorted(nights, key=lambda n: n.day):
        last = groups[-1][-1] if groups else None
        if (
            last is not None
            and last.day == night.day - timedelta(days=1)
            and name_key(last.name) == name_key(night.name)
            and last.min_stay == night.min_stay
            and last.moves == night.moves
        ):
            groups[-1].append(night)
        else:
            groups.append([night])
    periods: list[PricePeriod] = []
    for group in groups:
        part: list[Night] = []
        cost: dict[bool, Decimal] = {}  # of a weekend night (True) and of another (False)
        for night in group:
            kind = weekend_night(night.day)
            if cost.get(kind, night.price) != night.price:
                periods.append(_period_of(part, cost))
                part, cost = [], {}
            cost[kind] = night.price
            part.append(night)
        periods.append(_period_of(part, cost))
    return periods


def _period_of(nights: list[Night], cost: dict[bool, Decimal]) -> PricePeriod:
    """These consecutive nights as one period, named as the first of them is. `cost`:
    what its weekend nights cost (True) and what the others (False), as far as it has
    such nights."""
    first = nights[0]
    weekend = cost.get(True)
    price = cost.get(False, weekend)
    return PricePeriod(start=first.day, end=nights[-1].day, price=price,
                       weekend_price=weekend if weekend != price else None,
                       min_stay=first.min_stay, name=first.name, moves=first.moves)


def expand(periods: Iterable[PricePeriod]) -> list[PriceRange]:
    """The ranges to write for these periods (which share no night).

    Every night gets the weekend price when it is the night of a Friday or a Saturday
    and its period has one, else the price. Consecutive nights with the same price and
    minimum stay form one range, also across two periods.
    """
    ranges: list[PriceRange] = []
    for period in sorted(periods, key=lambda p: p.start):
        for day in daterange(period.start, period.end):
            price = period.price_on(day)
            last = ranges[-1] if ranges else None
            if (
                last is not None
                and last.end == day - timedelta(days=1)
                and last.price == price
                and last.min_stay == period.min_stay
            ):
                last.end = day
            else:
                ranges.append(PriceRange(start=day, end=day, price=price,
                                         min_stay=period.min_stay))
    return ranges


# --------------------------------------------------------------------------- diff


@dataclass
class DiffRow:
    start: date
    end: date
    old_price: Decimal | None
    new_price: Decimal
    old_min_stay: int | None
    new_min_stay: int | None  # None = left unchanged

    @property
    def change_pct(self) -> Decimal | None:
        if not self.old_price:
            return None
        pct = (self.new_price - self.old_price) * 100 / self.old_price
        return pct.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)

    @property
    def changed(self) -> bool:
        price_changed = self.old_price is None or self.old_price != self.new_price
        stay_changed = self.new_min_stay is not None and self.new_min_stay != self.old_min_stay
        return price_changed or stay_changed

    @property
    def dates(self) -> int:
        return (self.end - self.start).days + 1


def build_diff(ranges: list[PriceRange], calendar: list[CalendarDay]) -> list[DiffRow]:
    """Compare the wanted prices with the live calendar, merging equal neighbouring days."""
    current = {day.day: day for day in calendar}
    rows: list[DiffRow] = []
    for r in sorted(ranges, key=lambda item: item.start):
        for day in daterange(r.start, r.end):
            live = current.get(day)
            old_price = live.price if live else None
            old_stay = live.min_stay if live else None
            last = rows[-1] if rows else None
            if (
                last is not None
                and last.end == day - timedelta(days=1)
                and last.old_price == old_price
                and last.new_price == r.price
                and last.old_min_stay == old_stay
                and last.new_min_stay == r.min_stay
            ):
                last.end = day
            else:
                rows.append(DiffRow(day, day, old_price, r.price, old_stay, r.min_stay))
    return rows


@dataclass
class PricePlan:
    ranges: list[PriceRange]
    rows: list[DiffRow]
    warnings: list[str] = field(default_factory=list)

    @property
    def dates_total(self) -> int:
        return sum(row.dates for row in self.rows)

    @property
    def dates_changed(self) -> int:
        return sum(row.dates for row in self.rows if row.changed)

    @property
    def span(self) -> tuple[date, date]:
        return min(r.start for r in self.ranges), max(r.end for r in self.ranges)


def make_plan(
    backend: RentalBackend, store: Store, ranges: list[PriceRange], *, today: date | None = None
) -> PricePlan:
    """Read the live calendar for the covered span and work out what would change.

    What the write would refuse is refused here, in the dry run, and not only when the
    write is tried: with `today`, dates further ahead than the platform's calendar can be
    written, and a price that its calendar cannot hold.
    """
    require(backend, "set_prices", "writing prices")
    horizon = backend.capabilities().price_horizon_days
    if today is not None and horizon is not None:
        limit = today + timedelta(days=horizon)
        last = max(r.end for r in ranges)
        if last > limit:
            raise RentalkitError(
                f"{backend.name} takes prices up to {horizon} days ahead (until {limit}); "
                f"the file goes on until {last}. Shorten it and try again."
            )
    warnings: list[str] = []
    if any(r.min_stay is not None for r in ranges) and not backend.capabilities().set_min_stay:
        warnings.append(
            f"{backend.name} cannot write min stay; the min_stay column is skipped"
        )
        ranges = [r.model_copy(update={"min_stay": None}) for r in ranges]
    low = min(r.start for r in ranges)
    high = max(r.end for r in ranges)
    calendar = backend.get_calendar(low, high)
    _keep_reading(store, backend.name, calendar)
    _refuse_unwritable(backend, ranges)
    if not calendar:
        warnings.append(
            "the backend returned no calendar for this span, so old prices are unknown"
        )
    reserved = store.reservations(
        start=low, end=high, by="overlap", statuses=[ReservationStatus.confirmed]
    )
    for r in ranges:
        for res in reserved:
            # The stay occupies the nights arrival .. departure - 1.
            if res.arrival <= r.end and res.departure > r.start:
                warnings.append(
                    f"{r.start}..{r.end} covers nights already reserved "
                    f"({res.arrival}..{res.departure}, {res.key})"
                )
    warnings.extend(_taken_on_the_calendar(backend.name, ranges, calendar, reserved))
    return PricePlan(ranges=ranges, rows=build_diff(ranges, calendar), warnings=warnings)


def _day_runs(days: Iterable[date], limit: int = 6) -> str:
    """Nights as runs, `2027-03-05..2027-03-08, 2027-04-02`, the first `limit` of them."""
    runs: list[list[date]] = []
    for day in sorted(set(days)):
        if runs and (day - runs[-1][1]).days == 1:
            runs[-1][1] = day
        else:
            runs.append([day, day])
    shown = [f"{first}" if first == last else f"{first}..{last}" for first, last in runs[:limit]]
    more = len(runs) - limit
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def _taken_on_the_calendar(
    name: str, ranges: list[PriceRange], calendar: list[CalendarDay],
    known: list[Reservation],
) -> list[str]:
    """What the platform's own calendar says about the nights of the file that cannot be
    booked. The reservations stored here may be behind the platform (a booking made
    since the last sync, one of a channel that is not read, a night blocked by hand), so
    the calendar that was just read is asked as well.

    Nights of a reservation stored here are left out: the lines above name them. A price
    is written for all of these nights all the same; writing it opens no night and
    changes nothing for a booking that exists.
    """
    covered = {day for r in ranges for day in daterange(r.start, r.end)}
    booked = {day for res in known for day in daterange(res.arrival, res.departure)
              if day < res.departure}
    taken = [day for day in calendar
             if day.day in covered and day.day not in booked
             and (day.available is False or day.reason in ("reserved", "blocked"))]
    reserved = [day.day for day in taken if day.reason == "reserved"]
    blocked = [day.day for day in taken if day.reason == "blocked"]
    unsaid = [day.day for day in taken if day.reason not in ("reserved", "blocked")]
    lines: list[str] = []
    if reserved:
        lines.append(
            f"{len(reserved)} night(s) of the file are reserved on the calendar of {name} "
            f"and belong to no reservation stored here ({_day_runs(reserved)}): the new "
            "price does not change what was booked. `rentalkit reservations sync` reads "
            "the reservations.")
    if blocked:
        lines.append(
            f"{len(blocked)} night(s) of the file are blocked on the calendar of {name} "
            f"({_day_runs(blocked)}): the price is written and the nights stay blocked.")
    if unsaid:
        lines.append(
            f"{len(unsaid)} night(s) of the file cannot be booked on the calendar of {name}, "
            f"reserved or blocked there ({_day_runs(unsaid)}): the price is written, the "
            "nights stay as they are and a booking that exists keeps its price.")
    return lines


def _refuse_unwritable(backend: RentalBackend, ranges: list[PriceRange]) -> None:
    """Refuse a price that is not a whole number of the platform's smallest amount.

    Asked after the reading of the calendar: that reading is where a backend learns the
    currency the calendar is priced in.
    """
    step = backend.price_step()
    if not step:
        return
    off = [f"{r.price} ({r.start}..{r.end})" for r in ranges if r.price % step != 0]
    if off:
        raise RentalkitError(
            f"{'; '.join(off[:8])}{' ...' if len(off) > 8 else ''} cannot be written: the "
            f"smallest amount {backend.name} takes for this calendar is {step}. Round the "
            "price in the file and try again."
        )


# -------------------------------------------------------------------------- apply


def _keep_reading(store: Store, backend: str, calendar: list[CalendarDay]) -> None:
    """Put what a reading of the calendar showed into the price history."""
    from . import price_history  # it reads this module: imported where it is used

    price_history.note_calendar(store, backend, calendar)


def _keep_write(store: Store, backend: str, audit_id: int, detail: dict[str, Any]) -> None:
    """Put a price write that was recorded into the price history. What goes wrong here
    is not raised: the write is over and its audit record is stored, and what became of
    it is what has to be said. The history takes the record up again from the audit log
    only if it was never filled, so the miss is logged."""
    from . import price_history

    try:
        price_history.note_write(store, backend, audit_id, detail)
    except Exception as exc:  # noqa: BLE001 - must not hide what became of the write
        log.warning("price history: audit record %s was not taken over (%s)",
                    audit_id, type(exc).__name__)


def _runs(calendar: list[CalendarDay]) -> list[list[str | int | None]]:
    """Compact [start, end, price, min_stay] runs for the audit record."""
    runs: list[list[str | int | None]] = []
    previous: date | None = None
    for day in sorted(calendar, key=lambda d: d.day):
        price = str(day.price) if day.price is not None else None
        if (
            runs
            and previous == day.day - timedelta(days=1)
            and runs[-1][2] == price
            and runs[-1][3] == day.min_stay
        ):
            runs[-1][1] = day.day.isoformat()
        else:
            runs.append([day.day.isoformat(), day.day.isoformat(), price, day.min_stay])
        previous = day.day
    return runs


def verify(ranges: list[PriceRange], calendar: list[CalendarDay]) -> list[str]:
    """Check every written date against a fresh read. Returns the mismatches."""
    live = {day.day: day for day in calendar}
    problems: list[str] = []
    for r in ranges:
        for day in daterange(r.start, r.end):
            got = live.get(day)
            if got is None or got.price is None:
                problems.append(f"{day}: no price returned")
            elif got.price != r.price:
                problems.append(f"{day}: price is {got.price}, expected {r.price}")
            elif r.min_stay is not None and got.min_stay != r.min_stay:
                problems.append(f"{day}: min stay is {got.min_stay}, expected {r.min_stay}")
    return problems


@dataclass(frozen=True)
class Applied:
    """What became of a price write that the platform took."""

    audit_id: int
    # Every date shows the new values. False: the platform applies a write in the
    # background and had not shown all of this one when the waiting ended.
    verified: bool
    waited_seconds: int = 0
    unseen: tuple[str, ...] = ()  # what the last reading still showed differently


def settle_pauses(total: float) -> Iterator[float]:
    """The pauses between the readings after a write: short at first, and adding up to
    `total` seconds."""
    left = float(total)
    steps = iter(SETTLE_PAUSES)
    while left > 0:
        step = min(float(next(steps, SETTLE_PAUSES[-1])), left)
        yield step
        left -= step


@dataclass
class _Check:
    """What the readings after a write showed. It is filled in as they go, so that the
    audit record can be written from it wherever they stop."""

    after: list[CalendarDay] | None = None  # the last reading that worked
    mismatches: list[str] = field(default_factory=list)
    waited: float = 0.0
    problem: str | None = "the check did not finish"  # None once it has finished


def _read_back(
    backend: RentalBackend, plan: PricePlan, check: _Check, *, wait: bool,
    sleep: Callable[[float], None],
) -> None:
    """Read the calendar after a write and compare every date. With `wait`, read again
    for as long as the backend says a write may take to show."""
    low, high = plan.span
    settle = backend.capabilities().write_settle_seconds
    pauses = settle_pauses(settle) if wait else iter(())
    while True:
        check.after = backend.get_calendar(low, high)
        check.mismatches = verify(plan.ranges, check.after)
        pause = next(pauses, None) if check.mismatches else None
        if pause is None:
            break
        sleep(pause)
        check.waited += pause
    check.problem = None


def _sentences(first: str, second: str) -> str:
    """Two sentences as one text, whether or not the first ends with a full stop."""
    return f"{first.rstrip('. ')}. {second}"


def _listed(mismatches: list[str]) -> str:
    return (f"{len(mismatches)} date(s) do not match after re-reading: "
            f"{'; '.join(mismatches[:8])}")


def _what_went_wrong(
    name: str, write_error: str | None, unsure: bool, check: _Check, background: bool
) -> str:
    """The text for a write that did not end as written and checked."""
    if write_error is None:
        if check.problem:
            return _sentences(
                f"{name} took the prices, but they could not be checked: {check.problem}",
                "Look at the calendar before you write a second time")
        return f"the write was accepted but {_listed(check.mismatches)}"
    if background:
        # A reading right after the write says nothing here: what the platform took of
        # it is applied later. So the dates are not listed as different.
        text = _sentences(write_error, (
            f"{name} applies a write in the background, so the dates it took may still "
            "change: read the calendar again in a few minutes") if unsure
            else "Nothing was changed")
    elif check.mismatches:
        text = _sentences(write_error, _listed(check.mismatches))
    elif check.problem is None:
        # The reading after it worked and nothing differs (the whole write had gone out
        # when its answer was lost, or when it was interrupted). Said in so many words:
        # the error alone would leave open what became of the dates.
        text = _sentences(
            write_error, "The calendar was read again and every date shows the new values")
    else:
        text = write_error
    if check.problem:
        text = _sentences(
            text, f"The calendar could not be read again after that: {check.problem}")
    return text.rstrip(". ")


def apply_plan(
    backend: RentalBackend, store: Store, plan: PricePlan, *, csv_sha256: str,
    sleep: Callable[[float], None] = time.sleep, origin: str = "csv",
) -> Applied:
    """Write the prices, re-read, verify every date and store an audit record.

    `origin` says in the audit record where the ranges came from: "csv" for a price
    file, "periods.remove" for the ordinary price written back over a period (then
    `csv_sha256` is the hash of the text of the written ranges).

    Where the platform applies a write in the background, the reading is repeated for as
    long as the backend says such a write may take to show. A write it took that still
    does not show everywhere after that is not a failure: it is returned as not verified,
    with the dates that were still different.

    Raises WriteError when the write is refused or interrupted, when a platform that
    writes at once does not show what was written, and when the calendar cannot be read
    again after the write or the wait for it is interrupted: the text then says that the
    platform took the write. The audit record is stored however the write ended (taken,
    refused, failed, interrupted) and whatever happens in the check after it. A refusal
    made before anything was sent (NotSentError) passes through as it is: there is no
    write to check or to record. An error nobody expected in the write (a defect) is
    raised again as it is, after the reading and the record.
    """
    require(backend, "set_prices", "writing prices")
    low, high = plan.span
    before = backend.get_calendar(low, high)
    write_error: str | None = None
    unsure = False
    defect: Exception | None = None
    try:
        backend.set_prices(plan.ranges)
    except NotSentError:
        raise
    except BackendError as exc:
        write_error = str(exc)
        # A WriteError leaves open what the platform did with the write (a later part of
        # it failed, or its answer was lost). Any other error is a refusal of the whole.
        unsure = isinstance(exc, WriteError)
    except KeyboardInterrupt:
        # Stopped while the write was on its way (a long one goes out in parts): what
        # had been sent stays sent, so it is read back and recorded like any other.
        write_error = "the write was interrupted"
        unsure = True
    except Exception as exc:  # noqa: BLE001 - what was sent must be recorded whatever happens
        # Not an answer of the platform: a defect, here or in the adapter (an answer in
        # a shape nobody expected, say). Part of the write may have gone out before it,
        # so it is read back and recorded like any other. The text of such an error may
        # quote data: only its kind is kept.
        write_error = f"the write ended with an unexpected error ({type(exc).__name__})"
        unsure = True
        defect = exc
    settle = backend.capabilities().write_settle_seconds
    check = _Check()
    try:
        _read_back(backend, plan, check, wait=write_error is None, sleep=sleep)
    except BackendError as exc:
        check.problem = str(exc)
    except KeyboardInterrupt:
        check.problem = "the check was interrupted"
    finally:
        # Also on the way out with an error nobody expected: the write was sent, and
        # this is the only record of it and of the prices before it.
        checked = check.problem is None and write_error is None
        detail: dict[str, Any] = {
            "origin": origin,
            "csv_sha256": csv_sha256,
            "ranges": [
                [r.start.isoformat(), r.end.isoformat(), str(r.price), r.min_stay]
                for r in plan.ranges
            ],
            "before": _runs(before),
            "after": None if check.after is None else _runs(check.after),
            "write_error": write_error,
            "read_error": check.problem,
            "verified": checked and not check.mismatches,
            # Taken by the platform and not shown yet: neither verified nor failed.
            "pending": checked and bool(check.mismatches) and settle > 0,
            "waited_seconds": check.waited,
            "mismatches": check.mismatches[:50],
        }
        audit_id = store.audit(backend.name, "prices.apply", detail)
        _keep_write(store, backend.name, audit_id, detail)
    if defect is not None:
        raise defect  # recorded; a defect stays visible as what it is
    if checked and (not check.mismatches or settle):
        return Applied(audit_id=audit_id, verified=not check.mismatches,
                       waited_seconds=int(check.waited), unseen=tuple(check.mismatches))
    text = _what_went_wrong(backend.name, write_error, unsure, check, settle > 0)
    raise WriteError(f"{text} (audit record {audit_id})")
