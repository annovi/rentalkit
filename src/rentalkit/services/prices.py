"""F1: price update from CSV. Parse, validate, diff, apply, verify, audit."""

from __future__ import annotations

import csv
import io
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from ..backends.base import RentalBackend, require
from ..backends.util import daterange
from ..errors import BackendError, NotSentError, RentalkitError, WriteError
from ..models import CalendarDay, PriceRange, ReservationStatus
from ..store import Store

REQUIRED_COLUMNS = ("start_date", "end_date", "price")
MIN_STAY_LIMITS = (1, 30)
# Seconds between the readings that wait for a write the platform applies in the
# background: short at first, since such a write mostly shows within a few seconds.
SETTLE_PAUSES = (2, 3, 5, 10, 15, 25)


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


def parse_price_csv(
    text: str, *, today: date, min_price: Decimal, max_price: Decimal
) -> list[PriceRange]:
    """Parse and validate. Every problem is collected and reported together."""
    text = text.lstrip("﻿")
    reader = csv.DictReader(io.StringIO(text))
    header = [(name or "").strip() for name in (reader.fieldnames or [])]
    missing = [column for column in REQUIRED_COLUMNS if column not in header]
    if missing:
        raise PriceCsvError([CsvIssue(1, f"missing header column(s): {', '.join(missing)}")])
    reader.fieldnames = header

    issues: list[CsvIssue] = []
    parsed: list[tuple[int, PriceRange]] = []
    for row in reader:
        line = reader.line_num
        values = {k: (v or "").strip() for k, v in row.items() if isinstance(k, str)}
        if not any(values.values()):
            continue
        before = len(issues)
        start = _date(values.get("start_date", ""), "start_date", line, issues)
        end = _date(values.get("end_date", ""), "end_date", line, issues)
        if start and end and start > end:
            issues.append(CsvIssue(line, f"start_date {start} is after end_date {end}"))
        if start and start < today:
            issues.append(CsvIssue(line, f"start_date {start} is in the past (today is {today})"))
        price = _price(values.get("price", ""), line, issues, min_price, max_price)
        min_stay = _min_stay(values.get("min_stay", ""), line, issues)
        if len(issues) == before and start and end and price is not None:
            parsed.append((line, PriceRange(start=start, end=end, price=price, min_stay=min_stay)))

    parsed.sort(key=lambda item: item[1].start)
    for (prev_line, prev), (line, current) in zip(parsed, parsed[1:], strict=False):
        if current.start <= prev.end:
            issues.append(CsvIssue(line, f"overlaps the range on line {prev_line}"))
    if not parsed and not issues:
        issues.append(CsvIssue(1, "the file has no price rows"))
    if issues:
        raise PriceCsvError(sorted(issues, key=lambda i: i.line))
    return [item[1] for item in parsed]


def _date(text: str, column: str, line: int, issues: list[CsvIssue]) -> date | None:
    try:
        if len(text) != 10:
            raise ValueError
        return date.fromisoformat(text)
    except ValueError:
        issues.append(CsvIssue(line, f"{column} {text!r} is not a YYYY-MM-DD date"))
        return None


def _price(
    text: str, line: int, issues: list[CsvIssue], low: Decimal, high: Decimal
) -> Decimal | None:
    try:
        price = Decimal(text)
        if not price.is_finite():
            raise InvalidOperation
    except InvalidOperation:
        issues.append(CsvIssue(line, f"price {text!r} is not a number (use a decimal point)"))
        return None
    if not low <= price <= high:
        issues.append(CsvIssue(line, f"price {price} is outside the guard rails {low}..{high}"))
        return None
    return price


def _min_stay(text: str, line: int, issues: list[CsvIssue]) -> int | None:
    if not text:
        return None
    low, high = MIN_STAY_LIMITS
    try:
        value = int(text)
    except ValueError:
        issues.append(CsvIssue(line, f"min_stay {text!r} is not a whole number"))
        return None
    if not low <= value <= high:
        issues.append(CsvIssue(line, f"min_stay {value} is outside {low}..{high}"))
        return None
    return value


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
    return PricePlan(ranges=ranges, rows=build_diff(ranges, calendar), warnings=warnings)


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
    sleep: Callable[[float], None] = time.sleep,
) -> Applied:
    """Write the prices, re-read, verify every date and store an audit record.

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
        audit_id = store.audit(
            backend.name,
            "prices.apply",
            {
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
            },
        )
    if defect is not None:
        raise defect  # recorded; a defect stays visible as what it is
    if checked and (not check.mismatches or settle):
        return Applied(audit_id=audit_id, verified=not check.mismatches,
                       waited_seconds=int(check.waited), unseen=tuple(check.mismatches))
    text = _what_went_wrong(backend.name, write_error, unsure, check, settle > 0)
    raise WriteError(f"{text} (audit record {audit_id})")
