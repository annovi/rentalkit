"""Small parsing helpers shared by the adapters."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from ..models import InvoiceKind


def parse_dt(value: Any) -> datetime | None:
    """Parse a platform timestamp into an aware UTC datetime. Naive values count as UTC."""
    if value in (None, ""):
        return None
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value, UTC)
    text = str(value).strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_date(value: Any) -> date:
    """Take the calendar date as written by the platform (no timezone conversion)."""
    return date.fromisoformat(str(value)[:10])


def dec(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def num(value: Decimal) -> int | float:
    """A Decimal as a JSON number, without a pointless fraction."""
    return int(value) if value == value.to_integral_value() else float(value)


def to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def daterange(start: date, end: date) -> Iterator[date]:
    """Every date from start to end, both included."""
    day = start
    while day <= end:
        yield day
        if day == date.max:
            return  # 9999-12-31, written for "from now on": there is no day after it
        day += timedelta(days=1)


def chunks[T](items: list[T], size: int) -> Iterator[list[T]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


_KIND_PATTERNS: tuple[tuple[InvoiceKind, re.Pattern[str]], ...] = (
    (InvoiceKind.cleaning, re.compile(r"clean", re.I)),
    (InvoiceKind.payout, re.compile(r"pay\s?out", re.I)),
    (InvoiceKind.host_fee, re.compile(r"host (service )?fee|service fee|commission", re.I)),
    (InvoiceKind.tax, re.compile(r"\b(tax|taxes|vat)\b", re.I)),
    (InvoiceKind.accommodation,
     re.compile(r"accommodation|night|room|rent|base ?price|lodging", re.I)),
)


def classify_line(description: str, default: InvoiceKind = InvoiceKind.other) -> InvoiceKind:
    """Best-effort mapping of a free-text invoice line to a kind."""
    for kind, pattern in _KIND_PATTERNS:
        if pattern.search(description or ""):
            return kind
    return default
