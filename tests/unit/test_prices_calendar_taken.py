"""The dry run of a price push asks the calendar it just read which nights cannot be
booked: the reservations stored here may be behind the platform. All data is synthetic."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from rentalkit.models import CalendarDay, PriceRange
from rentalkit.services import prices
from tests.fakes import FakeBackend, make_reservation

FIRST, LAST = date(2027, 1, 1), date(2027, 1, 10)


def ranges() -> list[PriceRange]:
    return [PriceRange(start=FIRST, end=LAST, price=Decimal("130"))]


def calendar(taken: dict[int, tuple[bool | None, str | None]]) -> FakeBackend:
    """Ten nights of January at 100; `taken` gives, by day of the month, whether the
    night can be booked and why not."""
    backend = FakeBackend()
    backend.set_calendar(FIRST, LAST, "100")
    for number, (available, reason) in taken.items():
        day = date(2027, 1, number)
        backend.calendar[day] = CalendarDay(day=day, price=Decimal("100"), min_stay=2,
                                            available=available, reason=reason)
    return backend


def test_nights_that_can_be_booked_give_no_line(store) -> None:
    assert prices.make_plan(calendar({}), store, ranges()).warnings == []


def test_a_night_reserved_on_the_platform_and_unknown_here_is_named(store) -> None:
    backend = calendar({3: (False, "reserved"), 4: (False, "reserved"), 8: (False, "reserved")})
    plan = prices.make_plan(backend, store, ranges())
    assert plan.warnings == [
        "3 night(s) of the file are reserved on the calendar of fake and belong to no "
        "reservation stored here (2027-01-03..2027-01-04, 2027-01-08): the new price does "
        "not change what was booked. `rentalkit reservations sync` reads the reservations."]
    assert plan.dates_changed == 10, "the price is written for these nights all the same"


def test_the_nights_of_a_reservation_stored_here_are_not_named_twice(store) -> None:
    store.upsert_reservations([
        make_reservation("1", "HMSYNTH001", arrival=date(2027, 1, 3), departure=date(2027, 1, 6))])
    backend = calendar({day: (False, "reserved") for day in (3, 4, 5)})
    (only,) = prices.make_plan(backend, store, ranges()).warnings
    assert "covers nights already reserved" in only and "HMSYNTH001" in only

    # One night more than the stored stay holds: that one is the calendar's own news.
    backend = calendar({day: (False, "reserved") for day in (3, 4, 5, 6)})
    first, second = prices.make_plan(backend, store, ranges()).warnings
    assert "HMSYNTH001" in first
    assert second.startswith("1 night(s) of the file are reserved on the calendar of fake")
    assert "(2027-01-06)" in second


def test_a_blocked_night_is_named_as_blocked(store) -> None:
    backend = calendar({2: (False, "blocked"), 9: (False, "blocked"), 10: (False, "blocked")})
    assert prices.make_plan(backend, store, ranges()).warnings == [
        "3 night(s) of the file are blocked on the calendar of fake (2027-01-02, "
        "2027-01-09..2027-01-10): the price is written and the nights stay blocked."]


def test_a_platform_that_only_says_no_gets_a_line_that_claims_no_more(store) -> None:
    backend = calendar({5: (False, None), 6: (False, None)})
    assert prices.make_plan(backend, store, ranges()).warnings == [
        "2 night(s) of the file cannot be booked on the calendar of fake, reserved or "
        "blocked there (2027-01-05..2027-01-06): the price is written, the nights stay as "
        "they are and a booking that exists keeps its price."]


def test_a_night_whose_state_the_platform_does_not_give_is_not_named(store) -> None:
    assert prices.make_plan(calendar({5: (None, None)}), store, ranges()).warnings == []


def test_reserved_and_blocked_nights_outside_the_file_are_left_alone(store) -> None:
    backend = calendar({1: (False, "reserved"), 10: (False, "blocked")})
    inner = [PriceRange(start=date(2027, 1, 2), end=date(2027, 1, 9), price=Decimal("130"))]
    assert prices.make_plan(backend, store, inner).warnings == []


def test_many_runs_are_cut_short(store) -> None:
    backend = FakeBackend()
    first, last = date(2027, 1, 1), date(2027, 1, 31)
    backend.set_calendar(first, last, "100")
    for number in range(1, 32, 2):  # every other night: sixteen runs of one night
        day = date(2027, 1, number)
        backend.calendar[day] = CalendarDay(day=day, price=Decimal("100"), available=False,
                                            reason="blocked")
    (line,) = prices.make_plan(
        backend, store, [PriceRange(start=first, end=last, price=Decimal("130"))]).warnings
    assert line.startswith("16 night(s) of the file are blocked")
    assert "2027-01-01, 2027-01-03, 2027-01-05, 2027-01-07, 2027-01-09, 2027-01-11 and 10 more" \
        in line
