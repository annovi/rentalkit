"""F1: price update from CSV. Parse, validate, diff, apply, verify, audit."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from ..backends.base import RentalBackend, require
from ..backends.util import daterange
from ..errors import BackendError, RentalkitError, WriteError
from ..models import CalendarDay, PriceRange, ReservationStatus
from ..store import Store

REQUIRED_COLUMNS = ("start_date", "end_date", "price")
MIN_STAY_LIMITS = (1, 30)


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


def make_plan(backend: RentalBackend, store: Store, ranges: list[PriceRange]) -> PricePlan:
    """Read the live calendar for the covered span and work out what would change."""
    require(backend, "set_prices", "writing prices")
    warnings: list[str] = []
    if any(r.min_stay is not None for r in ranges) and not backend.capabilities().set_min_stay:
        warnings.append(
            f"{backend.name} cannot write min stay; the min_stay column is skipped"
        )
        ranges = [r.model_copy(update={"min_stay": None}) for r in ranges]
    low = min(r.start for r in ranges)
    high = max(r.end for r in ranges)
    calendar = backend.get_calendar(low, high)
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


def apply_plan(backend: RentalBackend, store: Store, plan: PricePlan, *, csv_sha256: str) -> int:
    """Write the prices, re-read, verify every date and store an audit record.

    Returns the audit id. Raises WriteError when the write or the verification fails;
    the audit record is stored in both cases.
    """
    require(backend, "set_prices", "writing prices")
    low, high = plan.span
    before = backend.get_calendar(low, high)
    write_error: str | None = None
    try:
        backend.set_prices(plan.ranges)
    except BackendError as exc:
        write_error = str(exc)
    after = backend.get_calendar(low, high)
    mismatches = verify(plan.ranges, after)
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
            "after": _runs(after),
            "write_error": write_error,
            "verified": not mismatches and write_error is None,
            "mismatches": mismatches[:50],
        },
    )
    if write_error or mismatches:
        details = "; ".join(mismatches[:8])
        raise WriteError(
            (write_error or "the write was accepted")
            + (f" but {len(mismatches)} date(s) do not match after re-reading: {details}"
               if mismatches else "")
            + f" (audit record {audit_id})"
        )
    return audit_id
