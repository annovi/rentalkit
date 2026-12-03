"""The saved periods against the calendar of the platform: what it holds, taking its
prices over, and writing the ordinary price back over a period. All values are invented.

July 2027 begins on a Thursday: 2 and 3, 9 and 10, 16 and 17 are the nights of Friday
and Saturday.
"""

from __future__ import annotations

import hashlib
from datetime import date, timedelta
from decimal import Decimal

import pytest

from rentalkit.backends.base import CalendarDefaults
from rentalkit.backends.util import daterange
from rentalkit.errors import NotSentError, RentalkitError, WriteError
from rentalkit.models import CalendarDay, PricePeriod
from rentalkit.services import prices, saved_periods
from rentalkit.services.saved_periods import (
    Run,
    adopt,
    adopt_other,
    apply_removal,
    change,
    check,
    forget,
    removal,
    select,
)
from tests.fakes import FakeBackend, make_reservation

D = Decimal
TODAY = date(2026, 12, 3)
GUARDS = dict(min_price=D("50"), max_price=D("500"))
JULY = (date(2027, 7, 1), date(2027, 7, 31))


def day(text: str) -> date:
    return date.fromisoformat(text)


def period(start: str, end: str, price: str = "100", weekend: str | None = None,
           **more) -> PricePeriod:
    return PricePeriod(start=day(start), end=day(end), price=D(price),
                       weekend_price=D(weekend) if weekend else None, **more)


class Counting(FakeBackend):
    """A fake platform that counts its readings."""

    def __init__(self, **caps) -> None:
        super().__init__(**caps)
        self.readings: list[tuple[date, date]] = []
        self.asked_defaults = 0

    def get_calendar(self, start, end):
        self.readings.append((start, end))
        return super().get_calendar(start, end)

    def calendar_defaults(self):
        self.asked_defaults += 1
        return super().calendar_defaults()


def paint(backend: FakeBackend, start: str, end: str, price: str | None,
          weekend: str | None = None, min_stay: int | None = 2) -> None:
    """Fill the calendar: `weekend` on the nights of Friday and Saturday, `price` on the
    others (and on all of them without `weekend`); `price` None is a night without one."""
    for night in daterange(day(start), day(end)):
        amount = weekend if weekend and night.weekday() in (4, 5) else price
        backend.calendar[night] = CalendarDay(
            day=night, price=None if amount is None else D(amount), min_stay=min_stay)


def platform(**defaults) -> Counting:
    """A platform with an ordinary calendar for the year: 100 a night, 120 on the nights
    of Friday and Saturday, two nights at least."""
    backend = Counting(calendar_defaults=bool(defaults))
    backend.defaults = CalendarDefaults(**defaults)
    paint(backend, "2026-12-01", "2027-12-31", "100", "120")
    return backend


RATES = dict(nightly=D("100"), weekend=D("120"))


def spans(found) -> list[tuple[str, str, str]]:
    return [(p.start.isoformat(), p.end.isoformat(), p.name) for p in found]


def runs(found) -> list[tuple[str, str, str, int | None]]:
    return [(r.start.isoformat(), r.end.isoformat(), str(r.price), r.min_stay) for r in found]


# ----------------------------------------------------------------------- check


def test_a_period_that_shows_its_prices_is_fine(store) -> None:
    backend = platform()
    paint(backend, "2027-07-05", "2027-07-18", "150", "180", min_stay=3)
    store.save_periods([period("2027-07-05", "2027-07-18", "150", "180", min_stay=3,
                               name="Summer")], origin="push")
    found = check(backend, store, first=JULY[0], last=JULY[1], **RATES)
    (summer,) = found.periods
    assert (summer.period.name, summer.nights, summer.unpriced, summer.off, summer.first_off,
            summer.shown, summer.more_runs, summer.ok) == ("Summer", 14, 0, 0, None, (), 0, True)
    assert found.other == [] and found.notes == []
    assert (found.backend, found.first, found.last, found.nightly, found.weekend) == (
        "fake", *JULY, D("100"), D("120"))
    assert backend.readings == [JULY], "one reading of the calendar"
    assert backend.price_writes == [], "nothing is written"


def test_nights_that_do_not_show_the_price_of_their_period(store) -> None:
    backend = platform()
    # The period asks 150 and 180 at the weekend; the calendar shows 150 on every night.
    paint(backend, "2027-07-05", "2027-07-18", "150")
    store.save_periods([period("2027-07-05", "2027-07-18", "150", "180", name="Summer")],
                       origin="push")
    (summer,) = check(backend, store, first=JULY[0], last=JULY[1], **RATES).periods
    assert (summer.nights, summer.off, summer.first_off) == (14, 4, date(2027, 7, 9))
    assert runs(summer.shown) == [("2027-07-09", "2027-07-10", "150", 2),
                                  ("2027-07-16", "2027-07-17", "150", 2)]
    assert not summer.ok and summer.more_runs == 0
    # The other way round: the weekend price on a night of the week.
    paint(backend, "2027-07-05", "2027-07-18", "150", "180")
    paint(backend, "2027-07-13", "2027-07-13", "180")
    (again,) = check(backend, store, first=JULY[0], last=JULY[1], **RATES).periods
    assert (again.off, again.first_off) == (1, date(2027, 7, 13))
    assert again.shown == (Run(date(2027, 7, 13), date(2027, 7, 13), D("180"), 2),)


def test_the_minimum_stay_counts_when_the_period_has_one_and_the_platform_shows_one(
        store) -> None:
    backend = platform()
    paint(backend, "2027-07-05", "2027-07-11", "150", min_stay=2)
    paint(backend, "2027-07-12", "2027-07-18", "150", min_stay=None)
    store.save_periods([period("2027-07-05", "2027-07-18", "150", min_stay=3, name="Summer")],
                       origin="push")
    (summer,) = check(backend, store, first=JULY[0], last=JULY[1], **RATES).periods
    assert (summer.off, summer.first_off) == (7, date(2027, 7, 5))
    assert runs(summer.shown) == [("2027-07-05", "2027-07-11", "150", 2)]
    store.delete_periods([summer.period.id])
    store.save_periods([period("2027-07-05", "2027-07-18", "150", name="Summer")],
                       origin="push")
    (without,) = check(backend, store, first=JULY[0], last=JULY[1], **RATES).periods
    assert without.ok, "a period without a minimum stay does not ask for one"


def test_what_the_nights_show_instead_is_three_runs_at_most(store) -> None:
    backend = platform()
    store.save_periods([period("2027-07-01", "2027-07-31", "150", name="Summer")],
                       origin="push")
    # 100 and 120 at the weekend all month: nine runs that are not 150.
    (summer,) = check(backend, store, first=JULY[0], last=JULY[1], **RATES).periods
    assert (summer.off, summer.first_off) == (31, date(2027, 7, 1))
    assert runs(summer.shown) == [
        ("2027-07-01", "2027-07-01", "100", 2), ("2027-07-02", "2027-07-03", "120", 2),
        ("2027-07-04", "2027-07-08", "100", 2)]
    assert summer.more_runs == 7


def test_only_the_nights_of_a_period_inside_the_span_are_looked_at(store) -> None:
    backend = platform()
    paint(backend, "2026-12-20", "2027-01-06", "200")
    store.save_periods([period("2026-12-20", "2027-01-06", "200", name="Christmas"),
                        period("2027-03-01", "2027-03-10", "130", name="Spring")],
                       origin="push")
    found = check(backend, store, first=date(2027, 1, 1), last=date(2027, 1, 31), **RATES)
    (christmas,) = found.periods
    assert (christmas.period.name, christmas.nights, christmas.off) == ("Christmas", 6, 0)
    assert found.other == []
    one = check(backend, store, first=date(2027, 1, 6), last=date(2027, 1, 6), **RATES)
    assert [c.nights for c in one.periods] == [1], "the last night of the period is its night"


def test_nights_without_a_price_are_left_out(store) -> None:
    backend = platform()
    paint(backend, "2027-07-05", "2027-07-18", "150")
    paint(backend, "2027-07-08", "2027-07-09", None)
    del backend.calendar[date(2027, 7, 10)]
    paint(backend, "2027-07-20", "2027-07-21", None)
    store.save_periods([period("2027-07-05", "2027-07-18", "150", name="Summer")],
                       origin="push")
    found = check(backend, store, first=JULY[0], last=JULY[1], **RATES)
    (summer,) = found.periods
    assert (summer.nights, summer.unpriced, summer.off) == (14, 3, 0)
    assert found.other == [], "a night without a price is not another price"


def test_other_prices_are_the_runs_outside_the_periods_that_are_not_the_ordinary_price(
        store) -> None:
    backend = platform()
    paint(backend, "2027-07-05", "2027-07-11", "150")                 # a saved period
    paint(backend, "2027-07-12", "2027-07-13", "160")                 # right after it
    paint(backend, "2027-07-14", "2027-07-15", "160", min_stay=4)     # another minimum stay
    paint(backend, "2027-07-20", "2027-07-20", "120")                 # weekend rate, a Tuesday
    paint(backend, "2027-07-22", "2027-07-25", "170", "190")          # Thu, Fri, Sat, Sun
    store.save_periods([period("2027-07-05", "2027-07-11", "150", name="Summer")],
                       origin="push")
    found = check(backend, store, first=JULY[0], last=JULY[1], **RATES)
    assert runs(found.other) == [
        ("2027-07-12", "2027-07-13", "160", 2), ("2027-07-14", "2027-07-15", "160", 4),
        ("2027-07-22", "2027-07-22", "170", 2), ("2027-07-23", "2027-07-24", "190", 2),
        ("2027-07-25", "2027-07-25", "170", 2)]
    assert [r.nights for r in found.other] == [2, 2, 1, 2, 1]
    assert found.notes == []
    # Without a weekend rate the nights at 120 are other prices as well.
    only = check(backend, store, first=JULY[0], last=date(2027, 7, 4), nightly=D("100"))
    assert runs(only.other) == [("2027-07-02", "2027-07-03", "120", 2)]
    assert backend.asked_defaults == 0


def test_the_platform_is_asked_for_its_base_price_when_none_is_given(store) -> None:
    backend = platform(nightly=D("100.00"), weekend=D("120.00"), problems=(
        "fake did not give the default minimum stay (HTTP 404).",))
    paint(backend, "2027-07-12", "2027-07-13", "160")
    found = check(backend, store, first=JULY[0], last=JULY[1])
    assert runs(found.other) == [("2027-07-12", "2027-07-13", "160", 2)]
    assert (found.nightly, found.weekend) == (D("100"), D("120"))
    assert found.notes == ["fake did not give the default minimum stay (HTTP 404)."]
    assert found.defaults is backend.defaults and backend.asked_defaults == 1
    # A base price that is given is used, and the platform is not asked.
    given = check(backend, store, first=JULY[0], last=JULY[1], nightly=D("160"))
    assert backend.asked_defaults == 1 and given.defaults is None
    assert len(given.other) == 11 and given.notes == [], "100 and 120 are the other ones now"
    assert {str(run.price) for run in given.other} == {"100", "120"}
    # The weekend rate may be given alone: the nightly one comes from the platform.
    mixed = check(backend, store, first=JULY[0], last=JULY[1], weekend=D("160"))
    assert (mixed.nightly, mixed.weekend) == (D("100"), D("160"))
    assert runs(mixed.other)[0] == ("2027-07-02", "2027-07-03", "120", 2)


def test_with_no_base_price_known_every_run_is_listed_and_a_note_says_so(store) -> None:
    said = ("The ordinary price of fake is not known here, so the nights at that price are "
            "in the list of other prices too. Give it with --base (and --weekend-base, where "
            "the weekend costs more) to leave them out.")
    backend = platform()   # a platform that has no defaults
    store.save_periods([period("2027-07-05", "2027-07-11", "100", "120")], origin="push")
    found = check(backend, store, first=date(2027, 7, 1), last=date(2027, 7, 14))
    assert runs(found.other) == [
        ("2027-07-01", "2027-07-01", "100", 2), ("2027-07-02", "2027-07-03", "120", 2),
        ("2027-07-04", "2027-07-04", "100", 2), ("2027-07-12", "2027-07-14", "100", 2)]
    assert found.notes == [said] and found.nightly is None and found.defaults is None
    # A platform that has them, but could not read them now.
    unread = platform(problems=("fake did not give the nightly and the weekend rate "
                                "(HTTP 403).",))
    found = check(unread, store, first=date(2027, 7, 1), last=date(2027, 7, 4))
    assert len(found.other) == 3
    assert found.notes == [
        "fake did not give the nightly and the weekend rate (HTTP 403).", said]
    # A weekend rate alone is no base price.
    assert check(backend, store, first=date(2027, 7, 1), last=date(2027, 7, 4),
                 weekend=D("120")).notes == [said]


def test_a_span_the_platform_has_no_prices_for_and_a_span_the_wrong_way_round(store) -> None:
    backend = Counting()
    found = check(backend, store, first=JULY[0], last=JULY[1], **RATES)
    assert found.periods == [] and found.other == []
    assert found.notes == ["fake gave no price for any night of this span."]
    with pytest.raises(RentalkitError, match="The last night 2027-07-01 is before the first"):
        check(backend, store, first=JULY[1], last=JULY[0])


# ----------------------------------------------------------------------- adopt


def test_the_calendar_of_a_span_becomes_periods(store) -> None:
    backend = platform()
    paint(backend, "2027-07-05", "2027-07-18", "150", "180", min_stay=3)
    saved = adopt(backend, store, date(2027, 7, 5), date(2027, 7, 18), name=" Summer ")
    assert [p.period() for p in saved] == [
        period("2027-07-05", "2027-07-18", "150", "180", min_stay=3, name="Summer")]
    assert saved[0].origin == "calendar" and store.periods() == saved
    assert backend.readings == [(date(2027, 7, 5), date(2027, 7, 18))]
    assert backend.price_writes == []


def test_adopt_groups_by_minimum_stay_and_splits_where_a_price_changes(store) -> None:
    backend = Counting()
    paint(backend, "2027-07-01", "2027-07-04", "100", "120", min_stay=2)   # Thu..Sun
    paint(backend, "2027-07-05", "2027-07-08", "100", min_stay=3)          # Mon..Thu
    paint(backend, "2027-07-09", "2027-07-10", "130", min_stay=3)          # Fri, Sat
    paint(backend, "2027-07-11", "2027-07-11", "110", min_stay=3)          # Sun: a third price
    paint(backend, "2027-07-12", "2027-07-12", None)                       # no price
    paint(backend, "2027-07-13", "2027-07-15", "100", min_stay=None)
    paint(backend, "2027-07-17", "2027-07-17", "140", min_stay=None)       # a Saturday alone
    saved = adopt(backend, store, *JULY)
    assert [(p.start.day, p.end.day, str(p.price), p.weekend_price, p.min_stay)
            for p in saved] == [
        (1, 4, "100", D("120"), 2),
        (5, 10, "100", D("130"), 3), (11, 11, "110", None, 3),
        (13, 15, "100", None, None),
        (17, 17, "140", None, None),
    ]
    assert all(p.name == "" and p.moves == "date" and p.origin == "calendar" for p in saved)


def test_adopting_cuts_the_periods_that_were_saved_for_these_nights(store) -> None:
    backend = platform()
    store.save_periods([period("2027-07-01", "2027-07-31", "150", name="Summer")],
                       origin="file")
    adopt(backend, store, date(2027, 7, 12), date(2027, 7, 15), name="Midweek")
    assert spans(store.periods()) == [
        ("2027-07-01", "2027-07-11", "Summer"), ("2027-07-12", "2027-07-15", "Midweek"),
        ("2027-07-16", "2027-07-31", "Summer")]
    assert [p.origin for p in store.periods()] == ["file", "calendar", "file"]


def test_adopting_the_nights_of_a_saved_period_keeps_what_a_calendar_does_not_say(store) -> None:
    backend = platform()
    paint(backend, "2027-07-05", "2027-07-18", "150", "180", min_stay=3)
    store.save_periods([period("2027-07-05", "2027-07-18", "140", name="Summer",
                               moves="weekday")], origin="file")
    span = (date(2027, 7, 5), date(2027, 7, 18))
    # The prices are the calendar's; the name and the way to move stay as they were set.
    assert [p.period() for p in adopt(backend, store, *span)] == [
        period("2027-07-05", "2027-07-18", "150", "180", min_stay=3, name="Summer",
               moves="weekday")]
    # A name that is given is taken.
    assert [(p.name, p.moves, p.origin) for p in adopt(backend, store, *span, name="High")] == [
        ("High", "weekday", "calendar")]
    # Other nights are another period: nothing is kept.
    assert [(p.name, p.moves) for p in adopt(backend, store, span[0], date(2027, 7, 11))] == [
        ("", "date")]


def test_adopt_refuses_a_name_that_cannot_be_one_and_saves_nothing_without_prices(
        store) -> None:
    backend = platform()
    for name, said in (("x" * 81, "The name is longer than 80 characters."),
                       ("Sum\tmer", "The name holds a control character")):
        with pytest.raises(RentalkitError) as refused:
            adopt(backend, store, *JULY, name=name)
        assert said in str(refused.value)
    assert backend.readings == [], "refused before the platform is read"
    assert adopt(Counting(), store, *JULY) == [] and store.periods() == []
    with pytest.raises(RentalkitError, match="is before the first night"):
        adopt(backend, store, JULY[1], JULY[0])


def test_the_other_prices_of_a_check_become_periods(store) -> None:
    backend = platform()
    paint(backend, "2027-07-05", "2027-07-11", "150")                 # a saved period
    paint(backend, "2027-07-12", "2027-07-18", "170", "190")          # Mon..Sun, one period
    paint(backend, "2027-07-22", "2027-07-23", "160", min_stay=4)     # Thu, Fri
    store.save_periods([period("2027-07-05", "2027-07-11", "150", name="Summer")],
                       origin="push")
    saved = adopt_other(backend, store, first=JULY[0], last=JULY[1], **RATES)
    assert [p.period() for p in saved] == [
        period("2027-07-12", "2027-07-18", "170", "190", min_stay=2),
        period("2027-07-22", "2027-07-23", "160", min_stay=4)]
    assert all(p.origin == "calendar" for p in saved)
    assert spans(store.periods(name="Summer")) == [("2027-07-05", "2027-07-11", "Summer")]
    assert len(store.periods()) == 3, "the ordinary nights are not saved"
    # Done twice, nothing is left to take over: the nights are in saved periods now.
    assert adopt_other(backend, store, first=JULY[0], last=JULY[1], **RATES) == []
    assert backend.price_writes == []


def test_the_other_prices_get_a_name_and_the_base_price_of_the_platform(store) -> None:
    backend = platform(nightly=D("100"), weekend=D("120"))
    paint(backend, "2027-07-12", "2027-07-13", "160")
    saved = adopt_other(backend, store, first=JULY[0], last=JULY[1], name="Taken over")
    assert spans(saved) == [("2027-07-12", "2027-07-13", "Taken over")]


def test_without_a_base_price_the_other_prices_are_not_taken_over(store) -> None:
    backend = platform()
    with pytest.raises(RentalkitError) as refused:
        adopt_other(backend, store, first=JULY[0], last=JULY[1])
    assert str(refused.value) == (
        "The ordinary price of fake is not known here, so its ordinary nights cannot be "
        "told from the others and all of them would become periods. Give it with --base "
        "(and --weekend-base, where the weekend costs more), or take over one span with "
        "--from and --to.")
    assert store.periods() == []


# ------------------------------------------------------- choosing and changing


@pytest.fixture
def listed(store):
    store.save_periods([
        period("2026-12-20", "2027-01-06", "200", name="Christmas"),
        period("2027-03-26", "2027-03-29", "170"),
        period("2027-07-01", "2027-07-31", "150", name="Summer"),
        period("2027-12-20", "2028-01-06", "210", name="christmas"),
    ], origin="file")
    return store


def test_periods_are_chosen_by_name_or_by_id(listed) -> None:
    assert spans(select(listed, name=" CHRISTMAS ")) == [
        ("2026-12-20", "2027-01-06", "Christmas"), ("2027-12-20", "2028-01-06", "christmas")]
    assert spans(select(listed, name="christmas", year=2027)) == [
        ("2027-12-20", "2028-01-06", "christmas")]
    unnamed = listed.periods(name="")[0]
    assert select(listed, ids=[unnamed.id, 1]) == [listed.periods()[0], unnamed]
    assert select(listed, ids=[unnamed.id], year=2027) == [unnamed]


def test_choosing_what_is_not_there_says_what_is(listed) -> None:
    for options, said in (
        ({"name": "Easter"}, "No saved period is named 'Easter'. The names there are: "
                             "Christmas, Summer."),
        ({"name": "Summer", "year": 2028}, "'Summer' has no period in 2028. It has periods "
                                           "in 2027."),
        ({"name": "christmas", "year": 2025}, "It has periods in 2026, 2027."),
        ({"ids": [2, 98, 99]}, "There is no saved period with the id 98, 99. `rentalkit "
                               "prices periods` lists them with their ids."),
        ({"ids": [3], "year": 2028}, "The period with the id 3 is listed under 2027, not "
                                     "under 2028."),
        ({}, "Say which periods: either their name or --id"),
        ({"name": "  "}, "Say which periods"),
        ({"name": "Summer", "ids": [1]}, "Say which periods"),
    ):
        with pytest.raises(RentalkitError) as refused:
            select(listed, **options)
        assert said in str(refused.value), options


def test_a_list_without_names_says_so(store) -> None:
    with pytest.raises(RentalkitError, match="No saved period has a name; choose them with"):
        select(store, name="Summer")


def test_name_and_moves_of_chosen_periods_are_changed(listed) -> None:
    assert change(listed, select(listed, name="christmas"), moves="weekday") == 2
    assert change(listed, listed.periods(name=""), name=" Easter ", moves="easter") == 1
    assert [(p.name, p.moves) for p in listed.periods()] == [
        ("Christmas", "weekday"), ("Easter", "easter"), ("Summer", "date"),
        ("christmas", "weekday")]
    for options, said in (
        ({}, "Nothing to change: give a new name, or how the period moves (date, easter, "
             "weekday), or both."),
        ({"moves": "yearly"}, "A period moves in one of these ways: date, easter, weekday."),
        ({"name": "y" * 81}, "The name is longer than 80 characters. Choose another one."),
    ):
        with pytest.raises(RentalkitError) as refused:
            change(listed, listed.periods(), **options)
        assert str(refused.value) == said
    assert [p.name for p in listed.periods()][2] == "Summer", "a refused change changes nothing"


def test_forgetting_takes_periods_off_the_list_only(listed) -> None:
    assert forget(listed, select(listed, name="christmas")) == 2
    assert spans(listed.periods()) == [("2027-03-26", "2027-03-29", ""),
                                       ("2027-07-01", "2027-07-31", "Summer")]


# --------------------------------------------------------------------- removal


def ranges(plan) -> list[tuple[str, str, str, int | None]]:
    return [(r.start.isoformat(), r.end.isoformat(), str(r.price), r.min_stay)
            for r in plan.ranges]


def summer(store, backend, start="2027-07-01", end="2027-07-12", **more):
    """A saved period that the calendar shows: 150 a night, 180 at the weekend."""
    paint(backend, start, end, "150", "180", min_stay=3)
    return store.save_periods([period(start, end, "150", "180", name="Summer", **more)],
                              origin="push")


def test_removing_writes_the_rates_of_the_platform_back_weekend_nights_included(store) -> None:
    backend = platform(nightly=D("100"), weekend=D("120"))
    chosen = summer(store, backend)   # Thursday 1 July .. Monday 12 July
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    assert ranges(plan) == [
        ("2027-07-01", "2027-07-01", "100", None),   # Thursday
        ("2027-07-02", "2027-07-03", "120", None),   # Friday, Saturday
        ("2027-07-04", "2027-07-08", "100", None),   # Sunday .. Thursday
        ("2027-07-09", "2027-07-10", "120", None),   # Friday, Saturday
        ("2027-07-11", "2027-07-12", "100", None)]   # Sunday, Monday: the last night
    assert (plan.dates_total, plan.dates_changed) == (12, 12)
    assert [(str(r.old_price), str(r.new_price)) for r in plan.rows[:2]] == [
        ("150", "100"), ("180", "120")]
    assert plan.warnings == []
    assert backend.price_writes == [] and store.periods() == chosen, "a plan changes nothing"


def test_a_platform_without_a_weekend_rate_gets_the_nightly_rate_on_every_night(store) -> None:
    backend = platform(nightly=D("100"))
    plan = removal(backend, store, summer(store, backend), today=TODAY, **GUARDS)
    assert ranges(plan) == [("2027-07-01", "2027-07-12", "100", None)]


def test_a_price_given_by_hand_is_written_and_the_platform_is_not_asked(store) -> None:
    backend = platform(nightly=D("100"), weekend=D("120"))
    chosen = summer(store, backend)
    plan = removal(backend, store, chosen, today=TODAY, price=D("90"), **GUARDS)
    assert ranges(plan) == [("2027-07-01", "2027-07-12", "90", None)], \
        "the weekend rate of the platform is not mixed with a price given by hand"
    both = removal(backend, store, chosen, today=TODAY, price="90", weekend_price="110.50",
                   **GUARDS)
    assert ranges(both)[:3] == [("2027-07-01", "2027-07-01", "90", None),
                                ("2027-07-02", "2027-07-03", "110.50", None),
                                ("2027-07-04", "2027-07-08", "90", None)]
    assert backend.asked_defaults == 0
    # Only the weekend price by hand: the nightly rate is the one of the platform.
    mixed = removal(backend, store, chosen, today=TODAY, weekend_price=D("140"), **GUARDS)
    assert ranges(mixed)[:2] == [("2027-07-01", "2027-07-01", "100", None),
                                 ("2027-07-02", "2027-07-03", "140", None)]


def test_a_price_by_hand_must_be_inside_the_guard_rails_the_platform_s_own_need_not(
        store) -> None:
    backend = platform(nightly=D("40"), weekend=D("600"))
    chosen = summer(store, backend)
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    assert {str(r.price) for r in plan.ranges} == {"40", "600"}
    for options, said in (
        ({"price": D("40")}, "The price 40 is outside the guard rails 50..500 of [prices] in "
                             "the configuration."),
        ({"price": D("100"), "weekend_price": D("500.01")},
         "The weekend price 500.01 is outside the guard rails 50..500"),
        ({"price": "1,5"}, "The price '1,5' is not a number. Use a decimal point."),
    ):
        with pytest.raises(RentalkitError) as refused:
            removal(backend, store, chosen, today=TODAY, **GUARDS, **options)
        assert said in str(refused.value)
    assert removal(backend, store, chosen, today=TODAY, price=D("50"), weekend_price=D("500"),
                   **GUARDS).dates_total == 12, "the rails themselves are inside"


def test_neither_given_nor_known_is_an_error_that_names_the_option(store) -> None:
    option = ("Give it with --price (and --weekend-price for the nights of Friday and "
              "Saturday).")
    plain = platform()
    chosen = summer(store, plain)
    with pytest.raises(RentalkitError) as refused:
        removal(plain, store, chosen, today=TODAY, **GUARDS)
    assert str(refused.value) == (
        "The ordinary price to write back is not known here. fake does not say what a night "
        f"costs when no price is set for it. {option}")
    no_rates = "fake did not give the nightly and the weekend rate (HTTP 404)."
    unread = platform(problems=(no_rates,), price_problem=no_rates)
    with pytest.raises(RentalkitError) as refused:
        removal(unread, store, chosen, today=TODAY, **GUARDS)
    assert str(refused.value) == (
        "The ordinary price to write back is not known here. fake did not give the nightly "
        f"and the weekend rate (HTTP 404). {option}")
    unset = platform(min_stay=(2,) * 7)
    with pytest.raises(RentalkitError, match="fake has no base price for this property"):
        removal(unset, store, chosen, today=TODAY, **GUARDS)
    # A weekend price alone does not say what the other nights cost.
    with pytest.raises(RentalkitError, match="--price"):
        removal(plain, store, chosen, today=TODAY, weekend_price=D("120"), **GUARDS)
    assert removal(plain, store, chosen, today=TODAY, price=D("100"), **GUARDS).dates_total == 12


def test_only_the_nights_from_today_on_are_written(store) -> None:
    backend = platform(nightly=D("100"), weekend=D("120"))
    chosen = summer(store, backend, "2026-11-25", "2026-12-06")   # today is Thursday 3 Dec
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    assert ranges(plan) == [("2026-12-03", "2026-12-03", "100", None),
                            ("2026-12-04", "2026-12-05", "120", None),
                            ("2026-12-06", "2026-12-06", "100", None)]
    last = removal(backend, store, chosen, today=date(2026, 12, 6), **GUARDS)
    assert ranges(last) == [("2026-12-06", "2026-12-06", "100", None)], "today is a night"


def test_a_period_that_ends_on_the_last_day_there_is_can_be_checked_and_removed(store) -> None:
    backend = platform(nightly=D("100"))
    chosen = store.save_periods([period("9999-12-20", "9999-12-31", "150", name="Far")],
                                origin="file")
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    assert ranges(plan) == [("9999-12-20", "9999-12-31", "100", None)]
    found = check(backend, store, first=date(9999, 12, 1), last=date(9999, 12, 31))
    assert [(item.nights, item.unpriced) for item in found.periods] == [(12, 12)]
    assert list(daterange(date(9999, 12, 30), date.max)) == [date(9999, 12, 30), date.max]


def test_periods_in_the_past_leave_nothing_to_change(store) -> None:
    backend = platform(nightly=D("100"))
    chosen = store.save_periods([period("2026-11-01", "2026-11-10", name="Autumn"),
                                 period("2026-11-20", "2026-12-02", name="Autumn")],
                                origin="push")
    with pytest.raises(RentalkitError) as refused:
        removal(backend, store, chosen, today=TODAY, **GUARDS)
    assert str(refused.value) == (
        "These periods lie in the past (the last night is 2026-12-02), so there is nothing "
        "to change in the calendar. `rentalkit prices periods forget` takes them off the "
        "list.")
    with pytest.raises(RentalkitError, match="This period lies in the past .* takes it off"):
        removal(backend, store, chosen[:1], today=TODAY, **GUARDS)
    assert backend.readings == [] and backend.asked_defaults == 0
    with pytest.raises(RentalkitError, match="No period was chosen"):
        removal(backend, store, [], today=TODAY, **GUARDS)


def test_the_default_minimum_stay_of_the_weekday_is_written_for_a_period_that_had_one(
        store) -> None:
    # Monday first: two nights, three on Friday and Saturday.
    backend = platform(nightly=D("100"), min_stay=(2, 2, 2, 2, 3, 3, 2))
    chosen = summer(store, backend, min_stay=5)
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    assert ranges(plan) == [
        ("2027-07-01", "2027-07-01", "100", 2), ("2027-07-02", "2027-07-03", "100", 3),
        ("2027-07-04", "2027-07-08", "100", 2), ("2027-07-09", "2027-07-10", "100", 3),
        ("2027-07-11", "2027-07-12", "100", 2)]
    assert plan.warnings == []
    assert plan.rows[0].old_min_stay == 3 and plan.rows[0].new_min_stay == 2


def test_a_minimum_stay_by_hand_or_none_at_all(store) -> None:
    backend = platform(nightly=D("100"), min_stay=(2,) * 7, own_min_stay=("airbnb",))
    chosen = summer(store, backend, min_stay=5)
    by_hand = removal(backend, store, chosen, today=TODAY, min_stay=1, **GUARDS)
    assert ranges(by_hand) == [("2027-07-01", "2027-07-12", "100", 1)]
    assert by_hand.warnings == [], "no default is written, so nothing to say about channels"
    kept = removal(backend, store, chosen, today=TODAY, keep_min_stay=True, **GUARDS)
    assert ranges(kept) == [("2027-07-01", "2027-07-12", "100", None)] and kept.warnings == []
    for stay in (0, 31):
        with pytest.raises(RentalkitError, match=f"The minimum stay {stay} is outside 1..30"):
            removal(backend, store, chosen, today=TODAY, min_stay=stay, **GUARDS)
    with pytest.raises(RentalkitError, match=r"\(--min-stay\) or keep .* not both"):
        removal(backend, store, chosen, today=TODAY, min_stay=2, keep_min_stay=True, **GUARDS)


def test_the_minimum_stay_is_left_alone_for_a_period_that_had_none(store) -> None:
    backend = platform(nightly=D("100"), min_stay=(2,) * 7, own_min_stay=("airbnb",))
    with_stay = summer(store, backend, "2027-07-01", "2027-07-04", min_stay=5)
    without = store.save_periods([period("2027-07-05", "2027-07-08", "150", name="Summer")],
                                 origin="push")
    plan = removal(backend, store, with_stay + without, today=TODAY, **GUARDS)
    assert ranges(plan) == [("2027-07-01", "2027-07-04", "100", 2),
                            ("2027-07-05", "2027-07-08", "100", None)]
    only = removal(backend, store, without, today=TODAY, min_stay=4, **GUARDS)
    assert ranges(only) == [("2027-07-05", "2027-07-08", "100", None)]
    assert only.warnings == []


def test_a_default_minimum_stay_that_is_not_known_is_not_written_and_a_warning_says_so(
        store) -> None:
    no_stay = "fake did not give the default minimum stay (HTTP 403)."
    backend = platform(nightly=D("100"), problems=(no_stay,), min_stay_problem=no_stay)
    chosen = summer(store, backend, min_stay=5)
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    assert ranges(plan) == [("2027-07-01", "2027-07-12", "100", None)]
    assert plan.warnings == [
        "the minimum stay of 12 nights (2027-07-01..2027-07-12) stays as it is: fake did "
        "not give the default minimum stay (HTTP 403). Give the one to write with --min-stay"]
    # A platform that has no defaults at all, with the price given by hand.
    plain = platform()
    plan = removal(plain, store, chosen, today=TODAY, price=D("100"), **GUARDS)
    assert plan.warnings == [
        "the minimum stay of 12 nights (2027-07-01..2027-07-12) stays as it is: fake does "
        "not say what its default is. Give the one to write with --min-stay"]
    assert removal(plain, store, chosen, today=TODAY, price=D("100"), min_stay=2,
                   **GUARDS).warnings == []


NO_RATES = "fake did not give the nightly and the weekend rate (HTTP 403)."
NO_STAY = "fake did not give the default minimum stay (HTTP 403)."


def test_a_removal_names_the_reading_that_failed_for_what_it_misses_and_no_other(store) -> None:
    option = ("Give it with --price (and --weekend-price for the nights of Friday and "
              "Saturday).")
    # The minimum stay could not be read, and the platform has no base price: the price
    # is not missing because of the reading that failed.
    no_base = platform(problems=(NO_STAY,), min_stay_problem=NO_STAY)
    chosen = summer(store, no_base, min_stay=5)
    with pytest.raises(RentalkitError) as refused:
        removal(no_base, store, chosen, today=TODAY, **GUARDS)
    assert str(refused.value) == (
        "The ordinary price to write back is not known here. fake has no base price for this "
        f"property. {option}")

    # The rates could not be read, and the platform has no default minimum stay.
    no_default = platform(problems=(NO_RATES,), price_problem=NO_RATES)
    plan = removal(no_default, store, chosen, today=TODAY, price=D("100"), **GUARDS)
    assert plan.warnings == [
        "the minimum stay of 12 nights (2027-07-01..2027-07-12) stays as it is: fake gave no "
        "default for it. Give the one to write with --min-stay"]

    # Neither could be read: each message names its own reading.
    neither = platform(problems=(NO_RATES, NO_STAY), price_problem=NO_RATES,
                       min_stay_problem=NO_STAY)
    with pytest.raises(RentalkitError) as refused:
        removal(neither, store, chosen, today=TODAY, **GUARDS)
    assert str(refused.value) == (
        f"The ordinary price to write back is not known here. {NO_RATES} {option}")
    plan = removal(neither, store, chosen, today=TODAY, price=D("100"), **GUARDS)
    assert plan.warnings == [
        "the minimum stay of 12 nights (2027-07-01..2027-07-12) stays as it is: "
        f"{NO_STAY} Give the one to write with --min-stay"]

    # A sentence that stands under no part is the reason for neither.
    loose = platform(problems=(NO_RATES, NO_STAY))
    with pytest.raises(RentalkitError, match="fake has no base price for this property"):
        removal(loose, store, chosen, today=TODAY, **GUARDS)
    plan = removal(loose, store, chosen, today=TODAY, price=D("100"), **GUARDS)
    assert "fake gave no default for it." in plan.warnings[0] and "HTTP" not in plan.warnings[0]


def test_channels_with_a_minimum_stay_of_their_own_are_named_when_a_default_is_written(
        store) -> None:
    backend = platform(nightly=D("100"), min_stay=(2,) * 7, own_min_stay=("airbnb", "vrbo"))
    chosen = summer(store, backend, min_stay=5)
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    assert plan.warnings == [
        "airbnb, vrbo have a minimum stay of their own on fake: the value written is the "
        "default; look at the calendar of fake afterwards"]
    backend.defaults = CalendarDefaults(nightly=D("100"), min_stay=(2,) * 7,
                                        own_min_stay=("airbnb",))
    assert removal(backend, store, chosen, today=TODAY, **GUARDS).warnings == [
        "airbnb has a minimum stay of its own on fake: the value written is the default; "
        "look at the calendar of fake afterwards"]
    # A platform that cannot write a minimum stay writes no default: one warning, its own.
    cannot = Counting(calendar_defaults=True, set_min_stay=False)
    cannot.defaults = backend.defaults
    paint(cannot, "2027-07-01", "2027-07-12", "150")
    plan = removal(cannot, store, chosen, today=TODAY, **GUARDS)
    assert plan.warnings == ["fake cannot write min stay; the min_stay column is skipped"]
    assert all(r.min_stay is None for r in plan.ranges)


def test_a_weekend_rate_on_other_nights_than_friday_and_saturday_is_a_warning(store) -> None:
    backend = platform(nightly=D("100"), weekend=D("120"))
    chosen = summer(store, backend)
    assert removal(backend, store, chosen, today=TODAY, **GUARDS).warnings == []
    assert backend.readings[-1] == (TODAY, TODAY + timedelta(days=55)), "the coming weeks"
    # This platform asks its weekend rate on Saturday and Sunday.
    for night in daterange(TODAY, TODAY + timedelta(days=60)):
        backend.calendar[night] = CalendarDay(
            day=night, price=D("120") if night.weekday() in (5, 6) else D("100"), min_stay=2)
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    assert plan.warnings == [
        "the calendar of fake shows the weekend rate 120.00 on other nights than Friday and "
        "Saturday (Sun 2026-12-06, Sun 2026-12-13, Sun 2026-12-20 ...) and the nightly rate "
        "100.00 on nights of Friday or Saturday (Fri 2026-12-04, Fri 2026-12-11, "
        "Fri 2026-12-18 ...): the weekend nights of this platform then differ from what is "
        "assumed here (Friday and Saturday). Give --price and --weekend-price, or look at "
        "the calendar afterwards"]
    # Nights inside saved periods, and nights at other prices, say nothing about it.
    store.save_periods([period(TODAY.isoformat(), "2027-02-28", "100", "120")], origin="push")
    paint(backend, "2026-12-13", "2026-12-13", "170")
    assert removal(backend, store, chosen, today=TODAY, **GUARDS).warnings == []
    # With prices given by hand the weekend rate of the platform is not used: no look.
    before = len(backend.readings)
    removal(backend, store, chosen, today=TODAY, price=D("100"), weekend_price=D("120"),
            **GUARDS)
    assert len(backend.readings) == before + 1, "only the reading of the plan"


def test_the_plan_carries_the_warnings_of_every_price_plan(store) -> None:
    backend = platform(nightly=D("100"))
    chosen = summer(store, backend)
    store.upsert_reservations([make_reservation(
        "1", "HMSYNTH001", arrival=date(2027, 7, 3), departure=date(2027, 7, 6))])
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    assert len(plan.warnings) == 1 and "covers nights already reserved" in plan.warnings[0]
    limited = platform(nightly=D("100"))
    limited._caps = Counting(calendar_defaults=True, price_horizon_days=30).capabilities()
    with pytest.raises(RentalkitError, match="takes prices up to 30 days ahead"):
        removal(limited, store, chosen, today=TODAY, **GUARDS)


# -------------------------------------------------------------------- applying


def test_applying_writes_the_plan_records_it_and_deletes_the_periods_whole(store) -> None:
    backend = platform(nightly=D("100"), weekend=D("120"), min_stay=(2,) * 7)
    chosen = summer(store, backend, "2026-11-25", "2026-12-06", min_stay=3)
    other = store.save_periods([period("2027-07-01", "2027-07-31", "150", name="Summer")],
                               origin="push")
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    done = apply_removal(backend, store, plan, chosen)
    assert done is not None and done.verified
    assert backend.calendar[date(2026, 12, 4)].price == D("120")
    assert backend.calendar[date(2026, 12, 6)] == CalendarDay(
        day=date(2026, 12, 6), price=D("100"), min_stay=2, available=True)
    assert backend.calendar[date(2026, 12, 2)].price == D("150"), "the past is not written"
    assert store.periods() == other, "gone with its past nights; the other one stays"
    (record,) = store.audit_log()
    detail = record["detail"]
    assert record["id"] == done.audit_id and record["action"] == "prices.apply"
    assert detail["origin"] == "periods.remove" and detail["verified"] is True
    assert detail["ranges"] == [["2026-12-03", "2026-12-03", "100", 2],
                                ["2026-12-04", "2026-12-05", "120", 2],
                                ["2026-12-06", "2026-12-06", "100", 2]]
    text = ("start_date,end_date,price,min_stay\n2026-12-03,2026-12-03,100,2\n"
            "2026-12-04,2026-12-05,120,2\n2026-12-06,2026-12-06,100,2\n")
    assert saved_periods.ranges_text(plan.ranges) == text
    assert detail["csv_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert "Summer" not in str(record), "a name is not written into the record"
    # What was written reads as a price file again.
    assert prices.parse_price_csv(text, today=TODAY, **GUARDS) == plan.ranges


def test_a_write_the_platform_took_and_does_not_show_yet_deletes_the_periods_too(store) -> None:
    backend = platform(nightly=D("100"))
    backend._caps = Counting(calendar_defaults=True, write_settle_seconds=60).capabilities()
    chosen = summer(store, backend)
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    backend.ignore_writes = True
    pauses: list[float] = []
    done = apply_removal(backend, store, plan, chosen, sleep=pauses.append)
    assert done is not None and not done.verified and len(done.unseen) == 12
    assert sum(pauses) == 60 and store.periods() == []
    assert store.audit_log()[0]["detail"]["pending"] is True


def test_when_the_write_fails_the_saved_periods_stay(store) -> None:
    backend = platform(nightly=D("100"))
    chosen = summer(store, backend)
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    backend.ignore_writes = True   # a platform that writes at once and does not show it
    with pytest.raises(WriteError, match="12 date") as failed:
        apply_removal(backend, store, plan, chosen)
    assert str(failed.value).endswith(" (audit record 1). The periods stay on the list.")
    assert store.periods() == chosen
    assert store.audit_log()[0]["detail"]["origin"] == "periods.remove"

    class Refusing(Counting):
        def set_prices(self, ranges):
            raise WriteError("the platform said no")

    refusing = Refusing(calendar_defaults=True)
    refusing.defaults = backend.defaults
    paint(refusing, "2027-07-01", "2027-07-12", "150")
    plan = removal(refusing, store, chosen, today=TODAY, **GUARDS)
    with pytest.raises(WriteError, match="the platform said no") as failed:
        apply_removal(refusing, store, plan, chosen)
    assert str(failed.value).endswith(". The periods stay on the list.")
    assert store.periods() == chosen

    class NotSending(Counting):
        def set_prices(self, ranges):
            raise NotSentError("refused before anything was sent")

    unsent = NotSending(calendar_defaults=True)
    unsent.defaults = backend.defaults
    paint(unsent, "2027-07-01", "2027-07-12", "150")
    plan = removal(unsent, store, chosen, today=TODAY, **GUARDS)
    with pytest.raises(NotSentError, match="before anything was sent. The periods stay"):
        apply_removal(unsent, store, plan, chosen)
    assert store.periods() == chosen


def test_a_calendar_that_shows_the_ordinary_price_already_is_not_written(store) -> None:
    backend = platform(nightly=D("100"), weekend=D("120"))
    chosen = store.save_periods([period("2027-07-01", "2027-07-12", "150", name="Summer")],
                                origin="file")
    plan = removal(backend, store, chosen, today=TODAY, **GUARDS)
    assert (plan.dates_total, plan.dates_changed) == (12, 0)
    assert apply_removal(backend, store, plan, chosen) is None
    assert backend.price_writes == [] and store.audit_log() == []
    assert store.periods() == [], "off the list all the same"


def test_a_price_file_is_recorded_with_its_own_origin(store) -> None:
    backend = platform()
    wanted = prices.expand([period("2027-07-01", "2027-07-12", "150", "180")])
    plan = prices.make_plan(backend, store, wanted)
    prices.apply_plan(backend, store, plan, csv_sha256="abc")
    assert store.audit_log()[0]["detail"]["origin"] == "csv"
    assert backend.calendar[date(2027, 7, 2)].price == D("180")
    assert backend.calendar[date(2027, 7, 4)].price == D("150")
