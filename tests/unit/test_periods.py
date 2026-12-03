"""Periods for another year: Easter, the three ways a period moves, the file for a span.
All values are invented."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from rentalkit.errors import RentalkitError
from rentalkit.models import PricePeriod, SavedPeriod
from rentalkit.services import periods
from rentalkit.services.periods import easter, move, raised, reuse, write_csv
from rentalkit.services.prices import read_price_file

D = Decimal
TODAY = date(2026, 12, 3)
GUARDS = dict(min_price=D("50"), max_price=D("500"))


def period(start: str, end: str, price: str = "100", weekend: str | None = None,
           **more) -> PricePeriod:
    return PricePeriod(start=date.fromisoformat(start), end=date.fromisoformat(end),
                       price=D(price), weekend_price=D(weekend) if weekend else None, **more)


def spans(found: list[PricePeriod]) -> list[tuple[str, str, str]]:
    return [(p.start.isoformat(), p.end.isoformat(), p.name) for p in found]


def year(number: int) -> tuple[date, date]:
    return date(number, 1, 1), date(number, 12, 31)


# ---------------------------------------------------------------------- Easter


@pytest.mark.parametrize(("number", "month", "day"), [
    (1818, 3, 22), (1943, 4, 25), (1961, 4, 2), (2000, 4, 23), (2008, 3, 23), (2011, 4, 24),
    (2019, 4, 21), (2024, 3, 31), (2025, 4, 20), (2026, 4, 5), (2027, 3, 28), (2028, 4, 16),
    (2029, 4, 1), (2030, 4, 21), (2038, 4, 25), (2285, 3, 22),
])
def test_easter_sunday_of_known_years(number: int, month: int, day: int) -> None:
    assert easter(number) == date(number, month, day)


def another_reckoning(number: int) -> date:
    """Easter Sunday by another way of counting (Oudin, 1940), to compare with."""
    g = number % 19
    c = number // 100
    h = (c - c // 4 - (8 * c + 13) // 25 + 19 * g + 15) % 30
    i = h - (h // 28) * (1 - (h // 28) * (29 // (h + 1)) * ((21 - g) // 11))
    j = (number + number // 4 + i + 2 - c + c // 4) % 7
    p = i - j
    return date(number, 3 + (p + 26) // 30, 1 + (p + 27 + (p + 6) // 40) % 31)


def test_easter_is_a_sunday_between_22_march_and_25_april_in_every_year() -> None:
    for number in range(1583, 3000):
        sunday = easter(number)
        assert sunday.weekday() == 6, number
        assert date(number, 3, 22) <= sunday <= date(number, 4, 25), number
        assert sunday == another_reckoning(number), number


# ---------------------------------------------------------------------- moving


def test_a_period_that_keeps_its_dates() -> None:
    summer = period("2027-07-01", "2027-07-31", "150", "180", min_stay=3, name="Summer")
    assert move(summer, 1) == period("2028-07-01", "2028-07-31", "150", "180", min_stay=3,
                                     name="Summer")
    assert move(summer, 4).start == date(2031, 7, 1)
    assert move(summer, 0) == summer
    assert move(summer, 1).nights == 31, "the last night is included, as before"


def test_a_period_across_the_turn_of_the_year_keeps_both_ends() -> None:
    christmas = period("2026-12-20", "2027-01-06", name="Christmas")
    assert spans([move(christmas, 1)]) == [("2027-12-20", "2028-01-06", "Christmas")]
    assert spans([move(christmas, 2)]) == [("2028-12-20", "2029-01-06", "Christmas")]
    assert move(christmas, 1).nights == christmas.nights == 18
    # Sunday 20 December 2026: the nearest Sunday to 20 December 2027 is the 19th.
    weekday = move(christmas.model_copy(update={"moves": "weekday"}), 1)
    assert spans([weekday]) == [("2027-12-19", "2028-01-05", "Christmas")]
    # 259 days after Easter Sunday, wherever that leads: the length stays.
    with_easter = move(christmas.model_copy(update={"moves": "easter"}), 1)
    assert spans([with_easter]) == [("2027-12-12", "2027-12-29", "Christmas")]


@pytest.mark.parametrize(("start", "end", "years", "moved"), [
    ("2028-02-29", "2028-02-29", 1, ("2029-02-28", "2029-02-28")),   # the one night
    ("2028-02-25", "2028-02-29", 1, ("2029-02-25", "2029-02-28")),   # one night shorter
    ("2028-02-29", "2028-03-05", 1, ("2029-02-28", "2029-03-05")),   # one night longer
    ("2028-02-29", "2028-03-05", 4, ("2032-02-29", "2032-03-05")),   # a leap year again
    ("2027-02-25", "2027-03-02", 1, ("2028-02-25", "2028-03-02")),   # 29 February falls inside
    ("2027-02-28", "2027-02-28", 1, ("2028-02-28", "2028-02-28")),   # day and month stay
    ("2028-02-28", "2028-02-29", 1, ("2029-02-28", "2029-02-28")),   # both ends on one night
])
def test_29_february_becomes_28_february_in_a_year_without_it(start, end, years, moved) -> None:
    found = move(period(start, end), years)
    assert (found.start.isoformat(), found.end.isoformat()) == moved


def test_a_period_that_follows_easter() -> None:
    # Easter Sunday: 5 April 2026, 28 March 2027, 16 April 2028.
    easter_days = period("2026-04-03", "2026-04-06", "180", moves="easter", name="Easter")
    assert spans([move(easter_days, 1)]) == [("2027-03-26", "2027-03-29", "Easter")]
    assert spans([move(easter_days, 2)]) == [("2028-04-14", "2028-04-17", "Easter")]
    assert move(easter_days, 1).moves == "easter"
    # Seven weeks after Easter, and the week before it.
    whitsun = period("2026-05-22", "2026-05-25", moves="easter")
    assert (move(whitsun, 1).start, move(whitsun, 1).end) == (date(2027, 5, 14), date(2027, 5, 17))
    before = period("2026-03-28", "2026-04-02", moves="easter")
    assert (move(before, 1).start, move(before, 1).end) == (date(2027, 3, 20), date(2027, 3, 25))
    for years in range(0, 12):
        moved = move(easter_days, years)
        assert (moved.start - easter(2026 + years)).days == -2 and moved.nights == 4


def test_a_period_that_keeps_its_weekday() -> None:
    # Friday 2 July 2027; 2 July 2028 is a Sunday, the nearest Friday is 30 June.
    weekend = period("2027-07-02", "2027-07-04", moves="weekday", name="Long weekend")
    assert spans([move(weekend, 1)]) == [("2028-06-30", "2028-07-02", "Long weekend")]
    # 2 July 2029 is a Monday: the nearest Friday is three days before it.
    assert spans([move(weekend, 2)]) == [("2029-06-29", "2029-07-01", "Long weekend")]
    # 2 July 2032 is a Friday again.
    assert move(weekend, 5).start == date(2032, 7, 2)
    # Tuesday 29 February 2028: 28 February 2029 is a Wednesday.
    leap = period("2028-02-29", "2028-03-02", moves="weekday")
    assert (move(leap, 1).start, move(leap, 1).end) == (date(2029, 2, 27), date(2029, 3, 1))


def test_the_weekday_is_never_more_than_three_days_away() -> None:
    for offset in range(0, 366, 5):
        start = date(2027, 1, 1) + timedelta(days=offset)
        for years in range(1, 8):
            moved = move(PricePeriod(start=start, end=start + timedelta(days=9), price=D("100"),
                                     moves="weekday"), years)
            same_day = move(PricePeriod(start=start, end=start, price=D("100")), years).start
            assert moved.start.weekday() == start.weekday()
            assert abs((moved.start - same_day).days) <= 3 and moved.nights == 10


def test_a_saved_period_moves_as_a_plain_one() -> None:
    saved = SavedPeriod(id=7, start=date(2027, 7, 1), end=date(2027, 7, 31), price=D("150"),
                        name="Summer", origin="push", saved_at=datetime(2026, 12, 1, tzinfo=UTC))
    assert move(saved, 1) == period("2028-07-01", "2028-07-31", "150", name="Summer")


# ----------------------------------------------------------------------- reuse


def test_the_periods_of_one_year_for_the_next() -> None:
    saved = [
        period("2027-07-01", "2027-08-31", "150", "180", min_stay=3, name="Summer"),
        period("2027-03-26", "2027-03-29", "170", name="Easter", moves="easter"),
        period("2027-10-01", "2027-10-03", "140", name="Long weekend", moves="weekday"),
    ]
    found = reuse(saved, *year(2028), today=TODAY, **GUARDS)
    assert found.periods == [
        period("2028-04-14", "2028-04-17", "170", name="Easter", moves="easter"),
        period("2028-07-01", "2028-08-31", "150", "180", min_stay=3, name="Summer"),
        period("2028-09-29", "2028-10-01", "140", name="Long weekend", moves="weekday"),
    ]
    assert found.notes == []
    assert reuse(saved, *year(2029), years=2, today=TODAY, **GUARDS).periods[1].start == \
        date(2029, 7, 1)


def test_periods_are_cut_to_the_span() -> None:
    saved = [period("2025-12-20", "2026-01-06", "200", name="Christmas"),
             period("2026-12-20", "2027-01-06", "220", name="Christmas"),
             period("2026-07-01", "2026-07-31", "150", name="Summer")]
    found = reuse(saved, *year(2027), today=TODAY, **GUARDS)
    assert [(p.start.isoformat(), p.end.isoformat(), str(p.price)) for p in found.periods] == [
        ("2027-01-01", "2027-01-06", "200"), ("2027-07-01", "2027-07-31", "150"),
        ("2027-12-20", "2027-12-31", "220")]
    inside = reuse(saved, date(2027, 7, 10), date(2027, 7, 12), today=TODAY, **GUARDS)
    assert spans(inside.periods) == [("2027-07-10", "2027-07-12", "Summer")]
    # The ends of the span are nights of it.
    assert spans(reuse(saved, date(2027, 7, 31), date(2027, 12, 20), today=TODAY,
                       **GUARDS).periods) == [("2027-07-31", "2027-07-31", "Summer"),
                                              ("2027-12-20", "2027-12-20", "Christmas")]


def test_a_period_that_the_span_cuts_is_said_with_the_nights_left_out() -> None:
    christmas = [period("2026-12-20", "2027-01-06", "200", name="Christmas")]
    found = reuse(christmas, *year(2027), today=TODAY, **GUARDS)
    assert spans(found.periods) == [("2027-12-20", "2027-12-31", "Christmas")]
    assert found.notes == [
        "'Christmas' (2027-12-20..2028-01-06) reaches over the edge of the span "
        "2027-01-01..2027-12-31: its nights 2028-01-01..2028-01-06 are not in this file."]
    # The first night of the span cuts as well; a span that holds the period says nothing.
    after = reuse(christmas, *year(2028), today=TODAY, **GUARDS)
    assert spans(after.periods) == [("2028-01-01", "2028-01-06", "Christmas")]
    assert after.notes == [
        "'Christmas' (2027-12-20..2028-01-06) reaches over the edge of the span "
        "2028-01-01..2028-12-31: its nights 2027-12-20..2027-12-31 are not in this file."]
    whole = reuse(christmas, date(2027, 7, 1), date(2028, 6, 30), today=TODAY, **GUARDS)
    assert spans(whole.periods) == [("2027-12-20", "2028-01-06", "Christmas")]
    assert whole.notes == []
    # Both ends, and one night.
    inside = reuse(christmas, date(2027, 12, 21), date(2028, 1, 4), today=TODAY, **GUARDS)
    assert inside.notes == [
        "'Christmas' (2027-12-20..2028-01-06) reaches over the edge of the span "
        "2027-12-21..2028-01-04: its nights 2027-12-20 and 2028-01-05..2028-01-06 are not in "
        "this file."]
    # A period that keeps its weekday: Friday 1 January 2027 goes to Friday 31 December.
    new_year = [period("2027-01-01", "2027-01-03", "210", name="New Year", moves="weekday")]
    found = reuse(new_year, *year(2028), today=TODAY, **GUARDS)
    assert spans(found.periods) == [("2028-01-01", "2028-01-02", "New Year")]
    assert found.notes == [
        "'New Year' (2027-12-31..2028-01-02) reaches over the edge of the span "
        "2028-01-01..2028-12-31: its night 2027-12-31 is not in this file."]


def test_nights_the_span_cuts_off_before_today_are_not_spoken_of() -> None:
    christmas = [period("2025-12-20", "2026-01-06", "200", name="Christmas")]
    # Today is 3 December 2026: of the nights before the span, those from today on.
    late = reuse(christmas, date(2026, 12, 10), date(2026, 12, 31), today=TODAY, **GUARDS)
    assert late.notes == [
        "'Christmas' (2026-12-20..2027-01-06) reaches over the edge of the span "
        "2026-12-10..2026-12-31: its nights 2027-01-01..2027-01-06 are not in this file."]
    january = reuse(christmas, *year(2027), today=date(2026, 12, 25), **GUARDS)
    assert spans(january.periods) == [("2027-01-01", "2027-01-06", "Christmas")]
    assert january.notes == [
        "'Christmas' (2026-12-20..2027-01-06) reaches over the edge of the span "
        "2027-01-01..2027-12-31: its nights 2026-12-25..2026-12-31 are not in this file."]
    assert reuse(christmas, *year(2027), today=date(2027, 1, 1), **GUARDS).notes == []


def test_nights_that_are_saved_already_at_another_price_are_said() -> None:
    # The file for 2028 takes 1 to 6 January from the Christmas of the year before,
    # though these nights are saved with the Christmas they belong to.
    saved = [period("2026-12-20", "2027-01-06", "200", name="Christmas"),
             period("2027-12-20", "2028-01-06", "240", name="Christmas")]
    found = reuse(saved, *year(2028), raise_pct=3, today=TODAY, **GUARDS)
    assert [(str(p.start), str(p.end), str(p.price)) for p in found.periods] == [
        ("2028-01-01", "2028-01-06", "206"), ("2028-12-20", "2028-12-31", "247")]
    assert found.notes == [
        "'Christmas' (2027-12-20..2028-01-06) reaches over the edge of the span "
        "2028-01-01..2028-12-31: its nights 2027-12-20..2027-12-31 are not in this file.",
        "'Christmas' (2028-12-20..2029-01-06) reaches over the edge of the span "
        "2028-01-01..2028-12-31: its nights 2029-01-01..2029-01-06 are not in this file.",
        "6 nights of this file lie in a saved period already, at another price: "
        "2028-01-01..2028-01-06 in 'Christmas' (2027-12-20..2028-01-06). A push of this file "
        "writes the new price over them."]
    # The same price: nothing to say. Nor for the periods as they lie (0 years), raised.
    saved[1] = period("2027-12-20", "2028-01-06", "206", name="Christmas")
    assert len(reuse(saved, *year(2028), raise_pct=3, today=TODAY, **GUARDS).notes) == 2
    assert reuse(saved[:1], date(2026, 12, 1), date(2027, 1, 31), years=0, raise_pct=3,
                 today=TODAY, **GUARDS).notes == []
    # Only the weekend price differs, and only one night is a weekend night here.
    summer = [period("2027-07-05", "2027-07-11", "150", "180", name="Summer"),
              period("2028-07-06", "2028-07-07", "150", name="Two nights")]   # Thu, Fri
    found = reuse(summer, date(2028, 7, 1), date(2028, 7, 31), today=TODAY, **GUARDS)
    assert found.notes == [
        "1 night of this file lies in a saved period already, at another price: 2028-07-07 in "
        "'Two nights' (2028-07-06..2028-07-07). A push of this file writes the new price over "
        "it."]


def test_nothing_in_the_span_is_not_an_error() -> None:
    saved = [period("2026-07-01", "2026-07-31", name="Summer"),
             period("2024-12-20", "2025-01-06", name="Christmas")]
    found = reuse(saved, *year(2030), today=TODAY, **GUARDS)
    assert found.periods == [] and found.notes == []
    assert reuse([], *year(2027), today=TODAY, **GUARDS) == periods.Reuse([], [])
    assert periods.years_of(saved) == [2024, 2026]
    # What the caller says then: the years that have saved periods.
    assert periods.nothing_to_reuse(saved, *year(2030), 1) == (
        "Nothing to reuse for 2030-01-01..2030-12-31: moved by 1 year, no saved period has "
        "a night there (nights before today are left out). There are saved periods under "
        "2024, 2026.")
    assert "moved by 2 years, " in periods.nothing_to_reuse(saved, *year(2030), 2)
    assert periods.nothing_to_reuse([], *year(2030), 1) == (
        "Nothing to reuse: no period is saved yet.")


def test_easter_wins_over_a_period_that_keeps_its_dates_and_leaves_it_two_pieces() -> None:
    saved = [period("2026-03-20", "2026-04-10", "120", name="Spring", min_stay=2),
             period("2026-04-03", "2026-04-06", "180", name="Easter", moves="easter")]
    found = reuse(saved, *year(2027), today=TODAY, **GUARDS)
    assert found.periods == [
        period("2027-03-20", "2027-03-25", "120", name="Spring", min_stay=2),
        period("2027-03-26", "2027-03-29", "180", name="Easter", moves="easter"),
        period("2027-03-30", "2027-04-10", "120", name="Spring", min_stay=2),
    ]
    assert found.notes == [
        "'Easter' (2027-03-26..2027-03-29) takes the nights 2027-03-26..2027-03-29 from "
        "'Spring' (2027-03-20..2027-04-10): a period that moves with Easter comes first."]


def test_the_weekday_wins_over_the_dates_and_leaves_one_piece() -> None:
    # Friday 1 May 2026; 1 May 2027 is a Saturday, so the weekend starts on 30 April.
    saved = [period("2026-05-01", "2026-05-31", "120", name="May"),
             period("2026-05-01", "2026-05-03", "160", name="Long weekend", moves="weekday")]
    found = reuse(saved, *year(2027), today=TODAY, **GUARDS)
    assert spans(found.periods) == [("2027-04-30", "2027-05-02", "Long weekend"),
                                    ("2027-05-03", "2027-05-31", "May")]
    assert found.notes == [
        "'Long weekend' (2027-04-30..2027-05-02) takes the nights 2027-05-01..2027-05-02 from "
        "'May' (2027-05-01..2027-05-31): a period that keeps its weekday comes before one "
        "that keeps its dates."]


def test_easter_wins_over_the_weekday_and_may_leave_nothing() -> None:
    saved = [period("2026-04-18", "2026-04-19", "160", name="Weekend", moves="weekday"),
             period("2026-04-02", "2026-04-07", "180", name="Easter", moves="easter")]
    # 2027: the weekend moves to Saturday 17 April, Easter to 25..30 March: nothing shared.
    assert spans(reuse(saved, *year(2027), today=TODAY, **GUARDS).periods) == [
        ("2027-03-25", "2027-03-30", "Easter"), ("2027-04-17", "2027-04-18", "Weekend")]
    # Two years on, Easter Sunday is 16 April 2028 and the period 13..18 April; the
    # weekend goes to Saturday 15 April, three days before 18 April: inside it.
    found = reuse(saved, *year(2028), years=2, today=TODAY, **GUARDS)
    assert spans(found.periods) == [("2028-04-13", "2028-04-18", "Easter")]
    assert found.notes == [
        "'Easter' (2028-04-13..2028-04-18) takes the nights 2028-04-15..2028-04-16 from "
        "'Weekend' (2028-04-15..2028-04-16): a period that moves with Easter comes first."]


def test_of_two_that_move_the_same_way_the_later_one_wins() -> None:
    # Both keep their dates; 29 February 2028 becomes 28 February 2029, a night of both.
    saved = [period("2028-02-20", "2028-02-28", "120", name="Winter"),
             period("2028-02-29", "2028-03-05", "140", name="Carnival")]
    found = reuse(saved, *year(2029), today=TODAY, **GUARDS)
    assert spans(found.periods) == [("2029-02-20", "2029-02-27", "Winter"),
                                    ("2029-02-28", "2029-03-05", "Carnival")]
    assert found.notes == [
        "'Carnival' (2029-02-28..2029-03-05) takes the night 2029-02-28 from 'Winter' "
        "(2029-02-20..2029-02-28): of two periods that move the same way the one that "
        "starts later comes first."]
    # The same when both begin on that night: the one saved with the later first night.
    saved[0] = period("2028-02-28", "2028-02-28", "120", name="Winter")
    assert spans(reuse(saved, *year(2029), today=TODAY, **GUARDS).periods) == [
        ("2029-02-28", "2029-03-05", "Carnival")]


def test_three_periods_over_the_same_nights() -> None:
    saved = [period("2026-03-01", "2026-04-30", "110", name="Spring"),
             period("2026-04-03", "2026-04-12", "150", name="Holidays", moves="weekday"),
             period("2026-04-03", "2026-04-06", "180", moves="easter")]
    found = reuse(saved, *year(2027), today=TODAY, **GUARDS)
    # 2027: Easter 26..29 March; the holidays start on Friday 2 April.
    assert spans(found.periods) == [
        ("2027-03-01", "2027-03-25", "Spring"), ("2027-03-26", "2027-03-29", ""),
        ("2027-03-30", "2027-04-01", "Spring"), ("2027-04-02", "2027-04-11", "Holidays"),
        ("2027-04-12", "2027-04-30", "Spring")]
    assert found.notes == [
        "the period 2027-03-26..2027-03-29 takes the nights 2027-03-26..2027-03-29 from "
        "'Spring' (2027-03-01..2027-04-30): a period that moves with Easter comes first.",
        "'Holidays' (2027-04-02..2027-04-11) takes the nights 2027-04-02..2027-04-11 from "
        "'Spring' (2027-03-01..2027-04-30): a period that keeps its weekday comes before one "
        "that keeps its dates."]
    nights = [p.start + timedelta(days=i) for p in found.periods for i in range(p.nights)]
    assert len(nights) == len(set(nights)) == 61, "every night of the span once"


def nights_of(found: list[PricePeriod]) -> set[date]:
    return {p.start + timedelta(days=i) for p in found for i in range(p.nights)}


# As the store keeps them: the saved periods share no night, so Easter has cut the spring
# in two.
SPRING = [
    period("2026-02-01", "2026-02-28", "100", "120", name="Winter"),
    period("2026-03-01", "2026-04-01", "110", "130", name="Spring"),
    period("2026-04-02", "2026-04-07", "180", name="Easter", moves="easter"),
    period("2026-04-08", "2026-05-31", "110", "130", name="Spring"),
]


def test_the_nights_a_moved_period_leaves_go_back_to_the_period_around_it() -> None:
    found = reuse(SPRING, *year(2027), today=TODAY, **GUARDS)
    assert found.periods == [
        period("2027-02-01", "2027-02-28", "100", "120", name="Winter"),
        period("2027-03-01", "2027-03-24", "110", "130", name="Spring"),
        period("2027-03-25", "2027-03-30", "180", name="Easter", moves="easter"),
        period("2027-03-31", "2027-05-31", "110", "130", name="Spring"),
    ]
    assert found.notes == [
        "'Easter' (2027-03-25..2027-03-30) takes the nights 2027-03-25..2027-03-30 from "
        "'Spring' (2027-03-01..2027-04-01): a period that moves with Easter comes first.",
        "The nights 2027-04-02..2027-04-07, where 'Easter' (2026-04-02..2026-04-07) lay a "
        "year before, are nights of 'Spring' again: it lies on both sides of them."]
    # Nothing moves: nothing to give back, and nothing to say.
    same = reuse(SPRING, *year(2026), years=0, today=date(2026, 1, 1), **GUARDS)
    assert same.periods == SPRING and same.notes == []
    # Two years on: "2 years before".
    assert "lay 2 years before, are nights of 'Spring' again" in " ".join(reuse(
        SPRING, *year(2028), years=2, today=TODAY, **GUARDS).notes)


def test_year_after_year_no_night_inside_the_spring_is_lost() -> None:
    saved = list(SPRING)
    for number in range(2027, 2040):
        today = date(number - 1, 12, 1)
        found = reuse(saved, *year(number), today=today, **GUARDS)
        # What `prices push --apply` saves: the periods of the file, as it is read back.
        saved = read_price_file(write_csv(found.periods), today=today, **GUARDS).periods
        assert saved == found.periods
        missing = {date(number, 2, 1) + timedelta(days=i) for i in range(150)
                   if date(number, 2, 1) + timedelta(days=i) <= date(number, 5, 31)}
        missing -= nights_of(saved)
        leap = {date(number, 2, 29)} if number % 4 == 0 else set()
        assert missing == leap, number
        assert len(saved) == 4, "Winter, Spring, Easter, Spring: the pieces do not pile up"
        # The one night that no period can claim is said.
        said = [note for note in found.notes if "in no period" in note]
        assert said == ([
            f"1 night next to periods of this file is in no period now: {number}-02-29 (29 "
            "February: the periods on both sides of it followed each other a year before). A "
            "push of this file leaves it as the calendar has it: add a row to the file where "
            "a period price is wanted."] if leap else []), number


def test_nights_a_moved_period_leaves_between_two_other_periods_are_named() -> None:
    saved = [period("2027-01-07", "2027-03-24", "100", name="Winter"),
             period("2027-03-25", "2027-03-30", "180", name="Easter", moves="easter"),
             period("2027-03-31", "2027-05-31", "110", name="Spring")]
    found = reuse(saved, *year(2028), today=TODAY, **GUARDS)
    # Easter Sunday is 16 April 2028. Whether 25..30 March are winter or spring is not
    # for this tool to guess.
    assert spans(found.periods) == [
        ("2028-01-07", "2028-03-24", "Winter"), ("2028-03-31", "2028-04-12", "Spring"),
        ("2028-04-13", "2028-04-18", "Easter"), ("2028-04-19", "2028-05-31", "Spring")]
    assert found.notes == [
        "'Easter' (2028-04-13..2028-04-18) takes the nights 2028-04-13..2028-04-18 from "
        "'Spring' (2028-03-31..2028-05-31): a period that moves with Easter comes first.",
        "6 nights next to periods of this file are in no period now: 2028-03-25..2028-03-30 "
        "(where 'Easter' (2027-03-25..2027-03-30) lay a year before). A push of this file "
        "leaves them as the calendar has them: add a row to the file where a period price is "
        "wanted."]
    # Next to one period only: said as well, so that a period does not lose its end
    # unseen. The nights of a span that ends before Easter are found too.
    alone = reuse(saved[:2], date(2028, 1, 1), date(2028, 3, 31), today=TODAY, **GUARDS)
    assert spans(alone.periods) == [("2028-01-07", "2028-03-24", "Winter")]
    assert alone.notes == [
        "6 nights next to periods of this file are in no period now: 2028-03-25..2028-03-30 "
        "(where 'Easter' (2027-03-25..2027-03-30) lay a year before). A push of this file "
        "leaves them as the calendar has them: add a row to the file where a period price is "
        "wanted."]


def test_a_period_that_stands_alone_leaves_its_nights_without_a_word() -> None:
    saved = [period("2027-03-25", "2027-03-30", "180", name="Easter", moves="easter"),
             period("2027-05-28", "2027-05-30", "160", name="Long weekend", moves="weekday"),
             period("2027-07-01", "2027-08-31", "150", name="Summer")]
    found = reuse(saved, *year(2028), today=TODAY, **GUARDS)
    # The long weekend goes two days back: the two nights behind it touch nothing but
    # itself.
    assert spans(found.periods) == [
        ("2028-04-13", "2028-04-18", "Easter"), ("2028-05-26", "2028-05-28", "Long weekend"),
        ("2028-07-01", "2028-08-31", "Summer")]
    assert found.notes == []


def test_nights_between_two_halves_are_given_back_only_where_nothing_else_lies() -> None:
    # A long weekend inside the summer; the two halves differ by their minimum stay in
    # the second list, and by a night at the ordinary price in the third.
    summer = [period("2027-07-01", "2027-07-22", "150", "180", min_stay=3, name="Summer"),
              period("2027-07-23", "2027-07-25", "200", name="Feast", moves="weekday"),
              period("2027-07-26", "2027-08-31", "150", "180", min_stay=3, name=" summer")]
    found = reuse(summer, *year(2028), today=TODAY, **GUARDS)
    # Friday 23 July 2027; in 2028 the Friday next to it is 21 July.
    assert spans(found.periods) == [
        ("2028-07-01", "2028-07-20", "Summer"), ("2028-07-21", "2028-07-23", "Feast"),
        ("2028-07-24", "2028-08-31", "Summer")]
    assert found.notes == [
        "'Feast' (2028-07-21..2028-07-23) takes the nights 2028-07-21..2028-07-22 from "
        "'Summer' (2028-07-01..2028-07-22): a period that keeps its weekday comes before one "
        "that keeps its dates.",
        "The nights 2028-07-24..2028-07-25, where 'Feast' (2027-07-23..2027-07-25) lay a year "
        "before, are nights of 'Summer' again: it lies on both sides of them."]
    other = [summer[0], summer[1], summer[2].model_copy(update={"min_stay": 4})]
    found = reuse(other, *year(2028), today=TODAY, **GUARDS)
    assert spans(found.periods) == [
        ("2028-07-01", "2028-07-20", "Summer"), ("2028-07-21", "2028-07-23", "Feast"),
        ("2028-07-26", "2028-08-31", "summer")]
    assert found.notes[1].startswith(
        "2 nights next to periods of this file are in no period now: 2028-07-24..2028-07-25 "
        "(where 'Feast' (2027-07-23..2027-07-25) lay a year before).")
    apart = [summer[0], summer[1],
             summer[2].model_copy(update={"start": date(2027, 7, 27)})]
    assert spans(reuse(apart, *year(2028), today=TODAY, **GUARDS).periods)[2] == \
        ("2028-07-27", "2028-08-31", "summer")


def test_given_back_nights_before_today_are_not_spoken_of() -> None:
    found = reuse(SPRING, *year(2027), today=date(2027, 4, 5), **GUARDS)
    assert spans(found.periods) == [("2027-04-05", "2027-05-31", "Spring")]
    assert found.notes == [
        "'Easter' (2027-03-25..2027-03-30) takes the nights 2027-03-25..2027-03-30 from "
        "'Spring' (2027-03-01..2027-04-01): a period that moves with Easter comes first.",
        "The nights 2027-04-05..2027-04-07, where 'Easter' (2026-04-02..2026-04-07) lay a "
        "year before, are nights of 'Spring' again: it lies on both sides of them.",
        "63 nights before today (2027-04-05) were left out."]
    late = reuse(SPRING, *year(2027), today=date(2027, 4, 8), **GUARDS)
    assert spans(late.periods) == [("2027-04-08", "2027-05-31", "Spring")]
    assert len(late.notes) == 2 and "again" not in " ".join(late.notes)


def test_nights_before_today_are_dropped_and_counted() -> None:
    saved = [period("2025-11-01", "2025-11-10", name="Autumn"),       # wholly in the past
             period("2025-11-28", "2025-12-08", name="Advent"),       # today is its sixth night
             period("2025-12-20", "2026-01-06", name="Christmas")]
    found = reuse(saved, date(2026, 11, 1), date(2027, 1, 31), today=TODAY, **GUARDS)
    assert spans(found.periods) == [("2026-12-03", "2026-12-08", "Advent"),
                                    ("2026-12-20", "2027-01-06", "Christmas")]
    assert found.notes == ["15 nights before today (2026-12-03) were left out."]
    one = reuse(saved[1:2], date(2026, 12, 2), date(2026, 12, 31), today=TODAY, **GUARDS)
    assert one.notes == ["1 night before today (2026-12-03) was left out."]
    assert spans(one.periods) == [("2026-12-03", "2026-12-08", "Advent")]
    none = reuse(saved[:1], *year(2026), today=TODAY, **GUARDS)
    assert none.periods == [] and none.notes == [
        "10 nights before today (2026-12-03) were left out."]


@pytest.mark.parametrize(("price", "pct", "step", "result"), [
    ("100", "3", "1", "103"),
    ("150.50", "3", "1", "155"),          # 155.015
    ("110", "5", "1", "116"),             # 115.5: half goes up
    ("130", "5", "1", "137"),             # 136.5: half goes up, never to the even number
    ("72.5", "0", "1", "73"),             # no raise: rounded all the same, half up
    ("110", "5", "5", "115"),             # 115.5 to a multiple of 5
    ("112.5", "0", "5", "115"),           # half of the step goes up
    ("112.49", "0", "5", "110"),
    ("110", "5", "0.5", "115.5"),
    ("110.20", "5", "0.5", "115.5"),      # 115.71
    ("110.24", "5", "0.5", "116.0"),      # 115.752
    ("133.33", "3", "0.01", "137.33"),    # 137.3299
    ("100.50", "5", "0.01", "105.53"),    # 105.525: half goes up
    ("2.675", "0", "0.01", "2.68"),       # the binary number nearest to 2.675 is below it
    ("100", "-10", "1", "90"),
    ("100", "2.5", "0.01", "102.50"),
    ("123", "10", "10", "140"),           # 135.3 to a multiple of 10
    ("95", "0", "1E+1", "100"),           # written as 100, not as 1.0E+2
    ("120.00", "0", "1", "120.00"),       # nothing to change: as it was written
    ("120.00", "0", "0.5", "120.00"),
])
def test_the_raise_is_rounded_half_up_to_a_whole_multiple(price, pct, step, result) -> None:
    found = raised(D(price), D(pct), D(step))
    assert str(found) == result
    saved = [period("2027-07-01", "2027-07-31", price, name="Summer")]
    again = reuse(saved, *year(2028), raise_pct=D(pct), round_to=D(step), today=TODAY,
                  min_price=D("1"), max_price=D("500"))
    assert format(again.periods[0].price, "f") == result


def test_the_raise_and_the_step_may_be_given_as_text_whole_numbers_or_floats() -> None:
    saved = [period("2027-07-01", "2027-07-31", "100.50", name="Summer")]
    for pct, step in ((5, D("0.01")), ("5", "0.01"), (5.0, 0.01), (D("5"), "0.010")):
        found = reuse(saved, *year(2028), raise_pct=pct, round_to=step, today=TODAY, **GUARDS)
        assert found.periods[0].price == D("105.53"), (pct, step)


@pytest.mark.parametrize(("pct", "step"), [
    ("0", "1e-30"), ("1e30", "1"), ("1e30", "1e30"), ("0", "1e-999999"), ("1e999999", "1"),
    ("5", "0.000000000000000000000000001"),
])
def test_a_raise_or_a_step_that_cannot_be_reckoned_with_is_an_error_in_one_sentence(
        pct: str, step: str) -> None:
    with pytest.raises(RentalkitError, match="too many digits") as refused:
        raised(D("150"), D(pct), D(step))
    assert len(str(refused.value)) < 300 and "\n" not in str(refused.value)
    saved = [period("2027-07-01", "2027-07-31", "150", "180", name="Summer")]
    with pytest.raises(RentalkitError, match="Choose a smaller raise or a larger rounding step"):
        reuse(saved, *year(2028), raise_pct=pct, round_to=step, today=TODAY, **GUARDS)


def test_both_prices_are_raised_and_an_equal_weekend_price_goes() -> None:
    saved = [period("2027-07-01", "2027-07-31", "100", "104", name="Summer"),
             period("2027-08-01", "2027-08-31", "100", "130", name="August")]
    found = reuse(saved, *year(2028), raise_pct=10, round_to=5, today=TODAY, **GUARDS)
    # 110 and 114.4 are both 110 and 115 to the nearest five; 110 and 143 are 110 and 145.
    assert [(str(p.price), p.weekend_price) for p in found.periods] == [
        ("110", D("115")), ("110", D("145"))]
    same = reuse(saved, *year(2028), round_to=10, today=TODAY, **GUARDS)
    assert [(str(p.price), p.weekend_price) for p in same.periods] == [
        ("100", None), ("100", D("130"))]


def test_rounding_without_a_raise_is_said() -> None:
    saved = [period("2027-07-01", "2027-07-31", "120.50", "150", name="Summer"),
             period("2027-08-01", "2027-08-31", "99.90", name="August"),
             period("2027-09-01", "2027-09-30", "120.50", name="Autumn")]
    found = reuse(saved, *year(2028), today=TODAY, **GUARDS)
    assert [str(p.price) for p in found.periods] == ["121", "100", "121"]
    assert found.notes == [
        "The prices are rounded to whole multiples of 1, also without a raise: 120.50 became "
        "121, 99.90 became 100. With a rounding step of 0.01 they stay as they are."]
    kept = reuse(saved, *year(2028), round_to="0.01", today=TODAY, **GUARDS)
    assert [str(p.price) for p in kept.periods] == ["120.50", "99.90", "120.50"]
    assert kept.notes == []
    # With a raise the rounding is what was asked for: no note.
    assert reuse(saved, *year(2028), raise_pct=3, today=TODAY, **GUARDS).notes == []


def test_a_price_that_leaves_the_guard_rails_is_an_error_with_the_period_and_the_rail() -> None:
    saved = [period("2027-07-01", "2027-07-31", "480", "495", name="Summer"),
             period("2027-11-01", "2027-11-30", "52")]
    with pytest.raises(RentalkitError) as high:
        reuse(saved, *year(2028), raise_pct=5, today=TODAY, **GUARDS)
    assert str(high.value) == (
        "'Summer' (2028-07-01..2028-07-31): the price 504 (from 480) is above the guard rail "
        "500; 'Summer' (2028-07-01..2028-07-31): the price 520 (from 495) is above the guard "
        "rail 500. Choose a smaller raise, or change min_price and max_price under [prices] "
        "in the configuration.")
    with pytest.raises(RentalkitError) as low:
        reuse(saved, *year(2028), raise_pct=-10, today=TODAY, **GUARDS)
    assert str(low.value).startswith(
        "the period 2028-11-01..2028-11-30: the price 47 (from 52) is below the guard rail 50.")
    # At the rail itself it is inside; a saved price that is outside as it is, is named too.
    assert reuse(saved[:1], *year(2028), raise_pct=1, today=TODAY, **GUARDS).periods[0] \
        .weekend_price == D("500")
    with pytest.raises(RentalkitError, match=r"the price 40 is below the guard rail 50\."):
        reuse([period("2027-07-01", "2027-07-31", "40")], *year(2028), today=TODAY, **GUARDS)


def test_a_short_period_over_easter_that_keeps_its_dates_gets_a_note() -> None:
    saved = [
        period("2026-04-03", "2026-04-06", "180", name="Easter"),             # 5 April inside
        period("2026-03-29", "2026-04-08", "150", name="Eleven nights"),      # too long
        period("2026-04-09", "2026-04-12", "150", name="After Easter"),
    ]
    found = reuse(saved[:1] + saved[2:], *year(2027), today=TODAY, **GUARDS)
    assert found.notes == [
        "'Easter' (2026-04-03..2026-04-06) holds Easter Sunday of 2026 (2026-04-05) and keeps "
        "its dates, while Easter Sunday of 2027 is 2027-03-28. With moves = easter it would "
        "follow Easter."]
    assert spans(found.periods)[0] == ("2027-04-03", "2027-04-06", "Easter"), "it kept them"
    assert reuse(saved[1:], *year(2027), today=TODAY, **GUARDS).notes == []
    ten = [period("2026-03-27", "2026-04-05", "150")]
    assert len(reuse(ten, *year(2027), today=TODAY, **GUARDS).notes) == 1, "ten nights, the last"
    follows = [saved[0].model_copy(update={"moves": "easter"})]
    assert reuse(follows, *year(2027), today=TODAY, **GUARDS).notes == []
    weekday = [saved[0].model_copy(update={"moves": "weekday"})]
    assert reuse(weekday, *year(2027), today=TODAY, **GUARDS).notes == []
    assert reuse(saved[:1], *year(2026), years=0, today=date(2026, 1, 1), **GUARDS).notes == []
    # Not in the file at all: nothing to say about it.
    assert reuse(saved[:1], date(2027, 5, 1), date(2027, 5, 31), today=TODAY, **GUARDS) \
        .notes == []


def test_periods_of_weekend_nights_only_that_land_on_other_weekdays_are_said() -> None:
    # A minimum stay of its own at the weekend makes periods by weekday of a summer:
    # Friday 2 July 2027 is Sunday 2 July 2028.
    saved = [period("2027-07-02", "2027-07-03", "180", min_stay=3, name="Summer"),
             period("2027-07-04", "2027-07-08", "150", min_stay=2, name="Summer"),
             period("2027-07-09", "2027-07-10", "180", min_stay=3, name="Summer"),
             period("2027-07-11", "2027-07-15", "150", min_stay=2, name="Summer"),
             period("2027-07-16", "2027-07-17", "180", min_stay=3, name="Summer"),
             period("2027-07-18", "2027-07-22", "150", min_stay=2, name="Summer"),
             period("2027-07-23", "2027-07-24", "180", min_stay=3, name="Summer"),
             period("2027-07-30", "2027-07-30", "190")]
    found = reuse(saved, *year(2028), today=TODAY, **GUARDS)
    assert found.notes == [
        "5 periods had only nights of Friday and Saturday and lie on other weekdays now, "
        "because they keep their dates: 'Summer' (2028-07-02..2028-07-03), 'Summer' "
        "(2028-07-09..2028-07-10), 'Summer' (2028-07-16..2028-07-17) and 2 more. With moves = "
        "weekday they would keep their weekdays."]
    one = reuse(saved[-1:], *year(2028), today=TODAY, **GUARDS)
    assert one.notes == [
        "the period 2028-07-30..2028-07-30 had only nights of Friday and Saturday and lies on "
        "other weekdays now, because it keeps its dates. With moves = weekday it would keep "
        "its weekdays."]
    # Five years on the dates are Fridays and Saturdays again; a period that keeps its
    # weekday, one with a weekend price and one that is not moved have nothing to say.
    assert reuse(saved, *year(2032), years=5, today=TODAY, **GUARDS).notes == []
    for other in ({"moves": "weekday"}, {"weekend_price": D("200")},
                  {"end": date(2027, 8, 1)}):
        changed = [saved[-1].model_copy(update=other)]
        assert reuse(changed, *year(2028), today=TODAY, **GUARDS).notes == [], other
    assert reuse(saved, *year(2027), years=0, today=TODAY, **GUARDS).notes == []


@pytest.mark.parametrize("moves", ["date", "easter", "weekday"])
def test_a_period_at_the_end_of_the_calendar_is_left_out_with_a_note(moves: str) -> None:
    """A year typed wrongly, or 9999 for "from now on", must not stop every other file."""
    saved = [period("9999-12-20", "9999-12-31", "150", name="Far", moves=moves),
             period("9998-12-20", "9999-01-06", "150", name="Turn", moves=moves),
             period("2027-07-05", "2027-07-18", "150", name="Summer")]
    found = reuse(saved, *year(2028), today=TODAY, **GUARDS)
    assert [(p.name, str(p.start), str(p.end)) for p in found.periods] == [
        ("Summer", "2028-07-05", "2028-07-18")]
    assert found.notes == [
        "2 saved periods lie too near the end of the calendar (the year 9999) to be moved by "
        "1 year and are left out: 'Far' (9999-12-20..9999-12-31), 'Turn' "
        "(9998-12-20..9999-01-06). If such a year is a slip, `rentalkit prices periods "
        "forget` takes the period off the list."]
    # The span at the end of the calendar itself: no error either.
    late = reuse(saved, *year(9999), today=TODAY, **GUARDS)
    assert late.periods == [] and len(late.notes) == 1
    # Not moved, they are what they are.
    same = reuse(saved[:1], *year(9999), years=0, today=TODAY, **GUARDS)
    assert [(str(p.start), str(p.end)) for p in same.periods] == [("9999-12-20", "9999-12-31")]
    assert same.notes == []
    one = reuse(saved[:1], *year(2028), years=30, today=TODAY, **GUARDS)
    assert one.notes == [
        "1 saved period lies too near the end of the calendar (the year 9999) to be moved by "
        "30 years and is left out: 'Far' (9999-12-20..9999-12-31). If such a year is a slip, "
        "`rentalkit prices periods forget` takes the period off the list."]


def test_a_minimum_stay_that_a_price_file_cannot_say_is_left_out_with_a_note() -> None:
    # A calendar can show more than the 30 nights a price file takes; `adopt` saves what
    # it shows.
    saved = [period("2027-01-10", "2027-01-19", "150", min_stay=45, name="Long stays"),
             period("2027-02-01", "2027-02-10", "150", min_stay=30, name="Month"),
             period("2027-03-01", "2027-03-10", "150", min_stay=0)]
    found = reuse(saved, *year(2028), today=TODAY, **GUARDS)
    assert [p.min_stay for p in found.periods] == [None, 30, None]
    assert found.notes == [
        "The minimum stay of 2 periods is left out, because a price file takes 1 to 30 "
        "nights: 'Long stays' (2028-01-10..2028-01-19) had 45, the period "
        "2028-03-01..2028-03-10 had 0. A push of this file leaves the minimum stay of their "
        "nights as the calendar has it."]
    back = read_price_file(write_csv(found.periods), today=TODAY, **GUARDS)
    assert back.periods == found.periods, "the file can be read"
    one = reuse(saved[:1], *year(2028), today=TODAY, **GUARDS)
    assert one.notes == [
        "The minimum stay of 1 period is left out, because a price file takes 1 to 30 "
        "nights: 'Long stays' (2028-01-10..2028-01-19) had 45. A push of this file leaves "
        "the minimum stay of its nights as the calendar has it."]


def test_what_reuse_writes_is_read_back_as_the_same_periods() -> None:
    saved = [
        period("2026-12-20", "2027-01-06", "220.50", "260", min_stay=4, name="Christmas"),
        period("2027-03-20", "2027-03-25", "120", name='Spring, "early"', min_stay=2),
        period("2027-03-26", "2027-03-29", "170", "170.00", name="Easter", moves="easter"),
        period("2027-03-30", "2027-04-25", "120", name='Spring, "early"', min_stay=2),
        period("2027-07-02", "2027-07-04", "140", name=" Long weekend ", moves="weekday"),
        period("2027-08-01", "2027-08-31", "99.99", "131.5"),
    ]
    for options in ({}, {"raise_pct": "3.5", "round_to": "0.5"}, {"round_to": "0.01"},
                    {"raise_pct": 7, "round_to": 5}):
        found = reuse(saved, date(2027, 12, 1), date(2028, 12, 31), today=TODAY, **GUARDS,
                      **options)
        assert len(found.periods) == 6, "the spring is in two pieces around Easter"
        text = write_csv(found.periods)
        back = read_price_file(text, today=TODAY, **GUARDS)
        assert back.periods == found.periods, options
        assert not back.unused and set(back.columns) == set(periods.CSV_HEADER)
        assert write_csv(back.periods) == text


def test_what_cannot_be_asked_for() -> None:
    saved = [period("2027-07-01", "2027-07-31", name="Summer")]
    for options, said in (
        ({"years": -1}, "The number of years must be between 0 and 30."),
        ({"years": 31}, "The number of years must be between 0 and 30."),
        ({"round_to": 0}, "The rounding step must be greater than 0, for example 1 or 0.5."),
        ({"round_to": "-1"}, "The rounding step must be greater than 0"),
        ({"round_to": "x"}, "The rounding step 'x' is not a number. Use a decimal point."),
        ({"raise_pct": "1,5"}, "The raise '1,5' is not a number. Use a decimal point."),
        ({"raise_pct": "nan"}, "The raise 'nan' is not a number."),
        ({"raise_pct": -100}, "The raise must be more than -100 per cent."),
    ):
        with pytest.raises(RentalkitError) as refused:
            reuse(saved, *year(2028), today=TODAY, **GUARDS, **options)
        assert said in str(refused.value), options
    with pytest.raises(RentalkitError, match="The last night 2028-01-01 is before the first"):
        reuse(saved, date(2028, 12, 31), date(2028, 1, 1), today=TODAY, **GUARDS)


# ----------------------------------------------------------------- the file


def test_the_file_has_the_header_one_row_for_each_period_and_amounts_as_they_stand() -> None:
    text = write_csv([
        period("2026-12-20", "2027-01-06", "220.5", "260.00", min_stay=4, name="Christmas"),
        period("2027-03-26", "2027-03-29", "1E+2", name='Easter, "early"', moves="easter"),
        period("2027-07-02", "2027-07-04", "140", moves="weekday", name="  Long weekend "),
    ])
    assert text == (
        "start_date,end_date,price,weekend_price,min_stay,name,moves\n"
        "2026-12-20,2027-01-06,220.5,260.00,4,Christmas,date\n"
        '2027-03-26,2027-03-29,100,,,"Easter, ""early""",easter\n'
        "2027-07-02,2027-07-04,140,,,Long weekend,weekday\n")
    assert "\r" not in text
    assert write_csv([]) == "start_date,end_date,price,weekend_price,min_stay,name,moves\n"


# ------------------------------------------------------------------ the list


def test_names_years_and_groups_of_a_list() -> None:
    listed = [
        period("2027-07-01", "2027-07-31", name="Summer"),
        period("2026-12-20", "2027-01-06", name="Christmas"),
        period("2027-12-20", "2028-01-06", name=" christmas"),
        period("2027-03-26", "2027-03-29"),
        period("2027-08-01", "2027-08-31", name="SUMMER"),
        period("2028-07-01", "2028-07-31", name="summer"),
    ]
    assert periods.names_of(listed) == ["Christmas", "Summer"]
    assert periods.years_of(listed) == [2026, 2027, 2028]
    assert periods.names_of([]) == [] and periods.years_of([]) == []
    groups = periods.by_name_and_year(listed)
    assert [(name, number, spans(found)) for name, number, found in groups] == [
        ("Christmas", 2026, [("2026-12-20", "2027-01-06", "Christmas")]),
        ("Christmas", 2027, [("2027-12-20", "2028-01-06", " christmas")]),
        ("Summer", 2027, [("2027-07-01", "2027-07-31", "Summer"),
                          ("2027-08-01", "2027-08-31", "SUMMER")]),
        ("Summer", 2028, [("2028-07-01", "2028-07-31", "summer")]),
        ("", 2027, [("2027-03-26", "2027-03-29", "")]),
    ]
    assert periods.label(listed[0]) == "'Summer' (2027-07-01..2027-07-31)"
    assert periods.label(listed[3]) == "the period 2027-03-26..2027-03-29"
