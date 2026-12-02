from __future__ import annotations

from datetime import date
from decimal import Decimal

from rentalkit.models import ReservationStatus
from rentalkit.services.reports import UNKNOWN_COUNTRY, monthly_report
from tests.fakes import make_reservation


def test_simple_month() -> None:
    report = monthly_report(
        [make_reservation(arrival=date(2026, 3, 10), departure=date(2026, 3, 14), adults=2,
                          children=1)], 2026)
    march = report.months[2]
    assert (march.bookings, march.arrivals, march.nights, march.guest_nights) == (1, 3, 4, 12)
    assert march.occupancy_pct == Decimal("12.9")  # 4 / 31
    assert report.months[1].bookings == 0 and report.months[3].nights == 0
    assert report.total.guest_nights == 12


def test_stay_spanning_two_months_is_split_night_by_night() -> None:
    # Nights: 29, 30 April and 1, 2 May. Departure day 3 May is not a night.
    report = monthly_report(
        [make_reservation(arrival=date(2026, 4, 29), departure=date(2026, 5, 3), adults=2)], 2026)
    april, may = report.months[3], report.months[4]
    assert (april.bookings, april.arrivals, april.nights, april.guest_nights) == (1, 2, 2, 4)
    assert (may.bookings, may.arrivals, may.nights, may.guest_nights) == (0, 0, 2, 4)


def test_stay_spanning_two_years() -> None:
    res = make_reservation(arrival=date(2025, 12, 30), departure=date(2026, 1, 3), adults=3)
    this_year = monthly_report([res], 2026)
    assert this_year.months[0].nights == 2 and this_year.months[0].guest_nights == 6
    assert this_year.months[0].bookings == 0, "the arrival belongs to the previous year"
    assert this_year.total.bookings == 0 and this_year.total.nights == 2
    last_year = monthly_report([res], 2025)
    assert last_year.months[11].nights == 2 and last_year.months[11].bookings == 1


def test_leap_february() -> None:
    full = make_reservation(arrival=date(2028, 2, 1), departure=date(2028, 3, 1), adults=1)
    report = monthly_report([full], 2028)
    assert report.months[1].days == 29 and report.months[1].nights == 29
    assert report.months[1].occupancy_pct == Decimal("100.0")
    assert report.total.days == 366
    assert monthly_report([], 2027).months[1].days == 28


def test_same_day_turnover_is_not_double_counted() -> None:
    first = make_reservation("1", "HM1", arrival=date(2026, 6, 1), departure=date(2026, 6, 5))
    second = make_reservation("2", "HM2", arrival=date(2026, 6, 5), departure=date(2026, 6, 8))
    june = monthly_report([first, second], 2026).months[5]
    assert june.nights == 7 and june.bookings == 2


def test_only_confirmed_reservations_count() -> None:
    rows = [
        make_reservation("1", "HM1", arrival=date(2026, 6, 1), departure=date(2026, 6, 3)),
        make_reservation("2", "HM2", arrival=date(2026, 6, 10), departure=date(2026, 6, 12),
                         status=ReservationStatus.cancelled),
        make_reservation("3", None, arrival=date(2026, 6, 15), departure=date(2026, 6, 20),
                         status=ReservationStatus.blocked),
        make_reservation("4", "HM4", arrival=date(2026, 6, 22), departure=date(2026, 6, 24),
                         status=ReservationStatus.request),
    ]
    june = monthly_report(rows, 2026).months[5]
    assert (june.bookings, june.nights) == (1, 2)


def test_same_airbnb_booking_seen_through_two_backends_counts_once() -> None:
    rows = [
        make_reservation("b-1", "HMSAME", backend="beds24", arrival=date(2026, 6, 1),
                         departure=date(2026, 6, 3)),
        make_reservation("s-9", "HMSAME", backend="smoobu", arrival=date(2026, 6, 1),
                         departure=date(2026, 6, 3)),
    ]
    assert monthly_report(rows, 2026).total.bookings == 1


def test_country_breakdown_with_unknown_bucket() -> None:
    rows = [
        make_reservation("1", "HM1", arrival=date(2026, 6, 1), departure=date(2026, 6, 3),
                         adults=2, country="DE"),
        make_reservation("2", "HM2", arrival=date(2026, 6, 10), departure=date(2026, 6, 13),
                         adults=1, children=1, country=None),
        make_reservation("3", "HM3", arrival=date(2026, 6, 29), departure=date(2026, 7, 2),
                         adults=2, country="DE"),
    ]
    report = monthly_report(rows, 2026)
    assert report.countries == ["DE", UNKNOWN_COUNTRY]
    june = report.months[5]
    assert june.by_country["DE"].arrivals == 4
    assert june.by_country["DE"].guest_nights == 2 * 2 + 2 * 2  # two nights each in June
    assert june.by_country[UNKNOWN_COUNTRY].guest_nights == 6
    assert report.months[6].by_country["DE"].guest_nights == 2  # the night of 1 July
    assert report.total.by_country["DE"].guest_nights == 10
