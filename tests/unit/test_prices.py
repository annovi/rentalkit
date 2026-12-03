from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from rentalkit.errors import BackendError, NotSupportedError, RentalkitError, WriteError
from rentalkit.models import CalendarDay, PriceRange
from rentalkit.services import prices
from rentalkit.services.prices import PriceCsvError, parse_price_csv
from tests.fakes import FakeBackend, make_reservation

TODAY = date(2026, 12, 2)
GUARDS = dict(today=TODAY, min_price=Decimal("50"), max_price=Decimal("500"))

GOOD = """start_date,end_date,price,min_stay
2026-12-20,2027-01-06,180,4
2027-01-07,2027-01-31,120,2
2027-02-01,2027-03-15,150.50,
"""


def test_parses_the_documented_format() -> None:
    ranges = parse_price_csv(GOOD, **GUARDS)
    assert len(ranges) == 3
    assert ranges[0] == PriceRange(start=date(2026, 12, 20), end=date(2027, 1, 6),
                                   price=Decimal("180"), min_stay=4)
    assert ranges[2].price == Decimal("150.50") and ranges[2].min_stay is None


def test_min_stay_column_is_optional_and_bom_is_ignored() -> None:
    text = "﻿start_date,end_date,price\n2027-01-07,2027-01-31,120\n"
    (only,) = parse_price_csv(text, **GUARDS)
    assert only.min_stay is None


def test_gaps_are_allowed_and_rows_are_sorted() -> None:
    text = "start_date,end_date,price\n2027-05-01,2027-05-10,100\n2027-01-01,2027-01-10,100\n"
    ranges = parse_price_csv(text, **GUARDS)
    assert [r.start.month for r in ranges] == [1, 5]


def test_every_problem_is_reported_with_its_line() -> None:
    text = """start_date,end_date,price,min_stay
2027-13-01,2027-01-06,180,4
2027-02-10,2027-02-01,120,2
2026-11-01,2026-12-10,150,3
2027-03-01,2027-03-05,"150,5",2
2027-04-01,2027-04-05,20,2
2027-05-01,2027-05-05,120,45
2027-06-01,2027-06-10,120,x
2027-07-01,2027-07-10,120,2
2027-07-10,2027-07-20,130,2
"""
    with pytest.raises(PriceCsvError) as info:
        parse_price_csv(text, **GUARDS)
    by_line = {issue.line: issue.message for issue in info.value.issues}
    assert "not a YYYY-MM-DD date" in by_line[2]
    assert "is after end_date" in by_line[3]
    assert "in the past" in by_line[4]
    assert "decimal point" in by_line[5]
    assert "guard rails" in by_line[6]
    assert "outside 1..30" in by_line[7]
    assert "whole number" in by_line[8]
    assert "overlaps the range on line 9" in by_line[10]
    assert "line 10" in str(info.value)


def test_missing_header_and_empty_file() -> None:
    with pytest.raises(PriceCsvError, match="missing header"):
        parse_price_csv("first,last,price\n2027-01-01,2027-01-02,100\n", **GUARDS)
    with pytest.raises(PriceCsvError, match="no price rows"):
        parse_price_csv("start_date,end_date,price\n", **GUARDS)


def test_today_is_allowed_yesterday_is_not() -> None:
    parse_price_csv("start_date,end_date,price\n2026-12-02,2026-12-03,100\n", **GUARDS)
    with pytest.raises(PriceCsvError, match="in the past"):
        parse_price_csv("start_date,end_date,price\n2026-12-01,2026-12-03,100\n", **GUARDS)


def _calendar(start: date, days: int, price: str, min_stay: int = 2) -> list[CalendarDay]:
    return [CalendarDay(day=date.fromordinal(start.toordinal() + i), price=Decimal(price),
                        min_stay=min_stay) for i in range(days)]


def test_diff_merges_equal_days_and_computes_percent() -> None:
    calendar = _calendar(date(2027, 1, 1), 5, "100") + _calendar(date(2027, 1, 6), 5, "120")
    ranges = [PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 10), price=Decimal("120"),
                         min_stay=3)]
    first, second = prices.build_diff(ranges, calendar)
    assert (first.start, first.end, first.dates) == (date(2027, 1, 1), date(2027, 1, 5), 5)
    assert first.change_pct == Decimal("20.0") and first.changed
    assert second.change_pct == Decimal("0.0")
    assert second.changed, "the price is the same but min stay changes from 2 to 3"


def test_diff_unchanged_and_unknown_old_price() -> None:
    ranges = [PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 3), price=Decimal("100.00"))]
    (same,) = prices.build_diff(ranges, _calendar(date(2027, 1, 1), 3, "100"))
    assert not same.changed and same.new_min_stay is None
    (unknown,) = prices.build_diff(ranges, [])
    assert unknown.old_price is None and unknown.change_pct is None and unknown.changed


def _ranges() -> list[PriceRange]:
    return [PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 4), price=Decimal("130"),
                       min_stay=3)]


def test_plan_warns_about_reserved_nights(store) -> None:
    backend = FakeBackend()
    backend.set_calendar(date(2027, 1, 1), date(2027, 1, 10), "100")
    store.upsert_reservations([
        make_reservation("1", "HMAAA", arrival=date(2027, 1, 3), departure=date(2027, 1, 6)),
        # Leaves on the first day of the range: its last night is 31 Dec, so no warning.
        make_reservation("2", "HMBBB", arrival=date(2026, 12, 28), departure=date(2027, 1, 1)),
    ])
    plan = prices.make_plan(backend, store, _ranges())
    assert plan.dates_total == 4 and plan.dates_changed == 4
    assert len(plan.warnings) == 1 and "HMAAA" in plan.warnings[0]


def test_plan_skips_min_stay_when_the_backend_cannot_write_it(store) -> None:
    backend = FakeBackend(set_min_stay=False)
    backend.set_calendar(date(2027, 1, 1), date(2027, 1, 10), "100")
    plan = prices.make_plan(backend, store, _ranges())
    assert all(r.min_stay is None for r in plan.ranges)
    assert any("cannot write min stay" in w for w in plan.warnings)


def test_plan_fails_clearly_without_price_support(store) -> None:
    with pytest.raises(NotSupportedError, match="not supported by fake"):
        prices.make_plan(FakeBackend(set_prices=False), store, _ranges())


def test_apply_writes_verifies_and_audits(store) -> None:
    backend = FakeBackend()
    backend.set_calendar(date(2027, 1, 1), date(2027, 1, 10), "100")
    plan = prices.make_plan(backend, store, _ranges())
    done = prices.apply_plan(backend, store, plan, csv_sha256="abc")
    assert done.verified and done.unseen == () and done.waited_seconds == 0
    assert backend.calendar[date(2027, 1, 4)].price == Decimal("130")
    assert backend.calendar[date(2027, 1, 5)].price == Decimal("100"), "outside the range"
    (record,) = store.audit_log()
    assert record["id"] == done.audit_id and record["action"] == "prices.apply"
    detail = record["detail"]
    assert detail["verified"] is True and detail["csv_sha256"] == "abc"
    assert detail["pending"] is False
    assert detail["before"] == [["2027-01-01", "2027-01-04", "100", 2]]
    assert detail["after"] == [["2027-01-01", "2027-01-04", "130", 3]]


def test_apply_detects_a_write_that_did_not_stick(store) -> None:
    backend = FakeBackend()
    backend.set_calendar(date(2027, 1, 1), date(2027, 1, 10), "100")
    backend.ignore_writes = True
    plan = prices.make_plan(backend, store, _ranges())
    with pytest.raises(WriteError, match="4 date"):
        prices.apply_plan(backend, store, plan, csv_sha256="abc")
    assert store.audit_log()[0]["detail"]["verified"] is False


def test_apply_waits_for_a_write_that_is_applied_in_the_background(store) -> None:
    backend = FakeBackend(write_settle_seconds=60)
    backend.set_calendar(date(2027, 1, 1), date(2027, 1, 10), "100")
    plan = prices.make_plan(backend, store, _ranges())
    backend.stale_reads = 3  # the reading right after the write and two more
    pauses: list[float] = []
    done = prices.apply_plan(backend, store, plan, csv_sha256="abc", sleep=pauses.append)
    assert pauses == [2, 3, 5], "it stops waiting as soon as the write shows"
    assert done.verified and done.waited_seconds == 10 and done.unseen == ()
    detail = store.audit_log()[0]["detail"]
    assert store.audit_log()[0]["id"] == done.audit_id
    assert detail["verified"] is True and detail["waited_seconds"] == 10
    assert detail["pending"] is False
    assert detail["after"] == [["2027-01-01", "2027-01-04", "130", 3]]


def test_a_write_that_was_taken_and_does_not_show_yet_is_not_a_failure(store) -> None:
    """The platform said yes and applies the write in the background. Not seeing it
    after the wait is its own outcome: nothing was refused, and nothing is verified."""
    backend = FakeBackend(write_settle_seconds=60)
    backend.set_calendar(date(2027, 1, 1), date(2027, 1, 10), "100")
    backend.ignore_writes = True
    plan = prices.make_plan(backend, store, _ranges())
    pauses: list[float] = []
    done = prices.apply_plan(backend, store, plan, csv_sha256="abc", sleep=pauses.append)
    assert sum(pauses) == 60 and pauses == [2, 3, 5, 10, 15, 25]
    assert not done.verified and done.waited_seconds == 60 and len(done.unseen) == 4
    assert done.unseen[0] == "2027-01-01: price is 100, expected 130"
    (record,) = store.audit_log()
    detail = record["detail"]
    assert record["id"] == done.audit_id
    assert (detail["verified"], detail["pending"], detail["write_error"]) == (False, True, None)
    assert detail["waited_seconds"] == 60 and len(detail["mismatches"]) == 4


def test_apply_does_not_wait_after_a_refused_write_or_on_a_platform_that_writes_at_once(
        store) -> None:
    pauses: list[float] = []
    backend = FakeBackend()
    backend.set_calendar(date(2027, 1, 1), date(2027, 1, 10), "100")
    backend.ignore_writes = True
    with pytest.raises(WriteError, match="do not match after re-reading"):
        prices.apply_plan(backend, store, prices.make_plan(backend, store, _ranges()),
                          csv_sha256="abc", sleep=pauses.append)

    class Refusing(FakeBackend):
        def set_prices(self, ranges):
            raise BackendError("refused by the platform")

    refusing = Refusing(write_settle_seconds=60)
    refusing.set_calendar(date(2027, 1, 1), date(2027, 1, 10), "100")
    # Refused as a whole: nothing was taken, so nothing can still change. What is said
    # when the platform may hold part of a write is in test_prices_outcomes.py.
    with pytest.raises(WriteError, match=r"refused by the platform\. Nothing was changed "
                                         r"\(audit record 2\)$"):
        prices.apply_plan(refusing, store, prices.make_plan(refusing, store, _ranges()),
                          csv_sha256="abc", sleep=pauses.append)
    assert pauses == []
    assert store.audit_log()[0]["detail"]["pending"] is False, "refused, not pending"


def test_dates_beyond_what_the_calendar_takes_are_refused_in_the_dry_run(store) -> None:
    backend = FakeBackend(price_horizon_days=30)
    today = date(2026, 12, 20)
    backend.set_calendar(date(2027, 1, 1), date(2027, 1, 30), "100")
    inside = [PriceRange(start=date(2027, 1, 1), end=today + timedelta(days=30),
                         price=Decimal("130"))]
    assert prices.make_plan(backend, store, inside, today=today).dates_total == 19
    beyond = [PriceRange(start=date(2027, 1, 1), end=today + timedelta(days=31),
                         price=Decimal("130"))]
    with pytest.raises(RentalkitError, match=r"up to 30 days ahead \(until 2027-01-19\); "
                                             r"the file goes on until 2027-01-20") as refused:
        prices.make_plan(backend, store, beyond, today=today)
    assert not isinstance(refused.value, WriteError), "nothing was tried"
    assert prices.make_plan(backend, store, beyond).dates_total == 20, "no date, no check"
    unlimited = FakeBackend()
    unlimited.set_calendar(date(2027, 1, 1), date(2027, 1, 30), "100")
    assert prices.make_plan(unlimited, store, beyond, today=today).dates_total == 20
