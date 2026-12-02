"""F5: monthly guest report. Pure functions over cached reservations."""

from __future__ import annotations

import calendar
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from ..models import Reservation, ReservationStatus

UNKNOWN_COUNTRY = "unknown"


@dataclass
class CountryStats:
    arrivals: int = 0
    guest_nights: int = 0


@dataclass
class ReportRow:
    label: str  # "2026-01" .. "2026-12", or "total"
    days: int
    bookings: int = 0
    arrivals: int = 0
    nights: int = 0
    guest_nights: int = 0
    by_country: dict[str, CountryStats] = field(default_factory=dict)

    @property
    def occupancy_pct(self) -> Decimal:
        if not self.days:
            return Decimal("0.0")
        pct = Decimal(self.nights) * 100 / Decimal(self.days)
        return pct.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)

    def country(self, code: str) -> CountryStats:
        return self.by_country.setdefault(code, CountryStats())


@dataclass
class YearReport:
    year: int
    months: list[ReportRow]
    total: ReportRow

    @property
    def countries(self) -> list[str]:
        codes = sorted(c for c in self.total.by_country if c != UNKNOWN_COUNTRY)
        if UNKNOWN_COUNTRY in self.total.by_country:
            codes.append(UNKNOWN_COUNTRY)
        return codes


def monthly_report(reservations: Iterable[Reservation], year: int) -> YearReport:
    """People per month for one calendar year.

    Only confirmed reservations count. `bookings` and `arrivals` go to the month of the
    arrival date; `nights` and `guest_nights` are split night by night, so a stay that
    spans two months (or two years) is divided correctly. The departure day is not a
    night. Guests are adults plus children; infants are not counted. Reservations are
    deduplicated on their long-term key (the Airbnb code).
    """
    months = [
        ReportRow(label=f"{year}-{m:02d}", days=calendar.monthrange(year, m)[1])
        for m in range(1, 13)
    ]
    total = ReportRow(label="total", days=366 if calendar.isleap(year) else 365)
    seen: set[str] = set()
    for res in reservations:
        if res.status is not ReservationStatus.confirmed or res.key in seen:
            continue
        seen.add(res.key)
        country = res.guest_country or UNKNOWN_COUNTRY
        guests = res.guests
        if res.arrival.year == year:
            for row in (months[res.arrival.month - 1], total):
                row.bookings += 1
                row.arrivals += guests
                row.country(country).arrivals += guests
        night = res.arrival
        while night < res.departure:
            if night.year == year:
                for row in (months[night.month - 1], total):
                    row.nights += 1
                    row.guest_nights += guests
                    row.country(country).guest_nights += guests
            night += timedelta(days=1)
    return YearReport(year=year, months=months, total=total)


def report_window(year: int) -> tuple[date, date]:
    """Dates whose stays can touch the year (a stay may start the year before)."""
    return date(year - 1, 12, 1), date(year, 12, 31)
