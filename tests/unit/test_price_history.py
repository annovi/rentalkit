"""The price history: what every night cost and what it cost before. A row is added
whenever a night is written or read with another price or minimum stay; nothing is ever
changed or taken away. All values are invented.

July 2027 begins on a Thursday: 2 and 3, 9 and 10 are the nights of Friday and Saturday.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from rentalkit.backends.util import daterange
from rentalkit.errors import BackendError, RentalkitError, WriteError
from rentalkit.models import PricePeriod, PriceRange
from rentalkit.services import periods, price_history, prices, saved_periods
from rentalkit.store import Store
from tests.fakes import FakeBackend

D = Decimal
FIRST, LAST = date(2027, 7, 1), date(2027, 7, 10)
GUARDS = dict(min_price=D("50"), max_price=D("500"))


def day(text: str) -> date:
    return date.fromisoformat(text)


def ranges(price: str = "130", start: date = FIRST, end: date = LAST,
           min_stay: int | None = 3) -> list[PriceRange]:
    return [PriceRange(start=start, end=end, price=D(price), min_stay=min_stay)]


def push(backend: FakeBackend, store: Store, wanted: list[PriceRange], **more):
    plan = prices.make_plan(backend, store, wanted)
    return prices.apply_plan(backend, store, plan, csv_sha256="0" * 64,
                             sleep=lambda seconds: None, **more)


def held(store: Store, night: str, backend: str = "fake") -> list[tuple[str, int | None, str]]:
    """The versions of a night, oldest first: price, minimum stay, source."""
    return [(str(v.price), v.min_stay, v.source)
            for v in store.price_history(backend, first=day(night), last=day(night))]


@pytest.fixture
def backend() -> FakeBackend:
    made = FakeBackend()
    made.set_calendar(FIRST, LAST, "100")
    return made


# ------------------------------------------------------------------------ the table


def test_a_night_gets_a_row_only_when_it_costs_something_else(store) -> None:
    night = day("2027-07-01")
    assert store.record_prices("fake", [(night, D("100"), 2)], source="calendar") == 1
    assert store.record_prices("fake", [(night, D("100.00"), 2)], source="calendar") == 0
    # A reading that does not say the minimum stay says nothing about it.
    assert store.record_prices("fake", [(night, D("100"), None)], source="calendar") == 0
    assert store.record_prices("fake", [(night, D("120"), 2)], source="csv", audit_id=7) == 1
    assert store.record_prices("fake", [(night, D("120"), 4)], source="csv", audit_id=8) == 1
    # Back to an earlier price is a version of its own: the earlier rows stay.
    assert store.record_prices("fake", [(night, D("100"), 4)], source="calendar") == 1
    assert held(store, "2027-07-01") == [
        ("100", 2, "calendar"), ("120", 2, "csv"), ("120", 4, "csv"), ("100", 4, "calendar")]
    assert [v.audit_id for v in store.price_history("fake")] == [None, 7, 8, None]


def test_a_night_without_a_price_is_left_out_and_backends_are_kept_apart(store) -> None:
    night = day("2027-07-01")
    assert store.record_prices("fake", [(night, None, 2)], source="calendar") == 0
    store.record_prices("fake", [(night, D("100"), 2)], source="calendar")
    assert store.record_prices("other", [(night, D("100"), 2)], source="calendar") == 1
    assert len(store.price_history("fake")) == len(store.price_history("other")) == 1


def test_the_history_stays_in_the_file_of_the_database(tmp_path) -> None:
    path = tmp_path / "r.db"
    Store(path).record_prices("fake", [(day("2027-07-01"), D("100"), 2)], source="calendar")
    assert held(Store(path), "2027-07-01") == [("100", 2, "calendar")]


# -------------------------------------------------------------------------- writing


def test_a_write_keeps_what_the_nights_cost_before_and_after(store, backend) -> None:
    done = push(backend, store, ranges("130"))
    assert held(store, "2027-07-01") == [("100", 2, "calendar"), ("130", 3, "csv")]
    after = store.price_history("fake")[-1]
    assert after.audit_id == done.audit_id and after.seen_at.tzinfo is not None
    # A second file over some of the nights: only those get a third version.
    push(backend, store, ranges("150", end=day("2027-07-03")))
    assert held(store, "2027-07-03") == [
        ("100", 2, "calendar"), ("130", 3, "csv"), ("150", 3, "csv")]
    assert held(store, "2027-07-04") == [("100", 2, "calendar"), ("130", 3, "csv")]


def test_a_price_changed_on_the_platform_is_seen_at_the_next_reading(store, backend) -> None:
    push(backend, store, ranges("130"))
    backend.set_calendar(day("2027-07-05"), day("2027-07-05"), "175", min_stay=3)
    # The dry run of any file reads the calendar: that is a reading like another.
    prices.make_plan(backend, store, ranges("130"))
    assert held(store, "2027-07-05") == [
        ("100", 2, "calendar"), ("130", 3, "csv"), ("175", 3, "calendar")]


def test_a_write_the_platform_shows_later_is_kept_as_written(store) -> None:
    backend = FakeBackend(write_settle_seconds=60)
    backend.set_calendar(FIRST, LAST, "100")
    backend.stale_reads = 50  # the write never shows while the command waits
    done = push(backend, store, ranges("130"))
    assert not done.verified
    assert held(store, "2027-07-01") == [("100", 2, "calendar"), ("130", 3, "csv")]


def test_a_write_that_failed_keeps_only_what_the_calendar_showed(store, backend) -> None:
    class Refusing(FakeBackend):
        def set_prices(self, wanted):
            raise BackendError("the platform said no")

    refusing = Refusing()
    refusing.calendar = backend.calendar
    with pytest.raises(WriteError):
        push(refusing, store, ranges("130"))
    assert held(store, "2027-07-01") == [("100", 2, "calendar")]


def test_taking_a_period_out_of_the_calendar_is_a_version_too(store, backend) -> None:
    push(backend, store, ranges("130"))
    plan = prices.make_plan(backend, store, ranges("100", min_stay=2))
    prices.apply_plan(backend, store, plan, csv_sha256="0" * 64,
                      origin=saved_periods.REMOVE_ORIGIN)
    assert held(store, "2027-07-01") == [
        ("100", 2, "calendar"), ("130", 3, "csv"), ("100", 2, "periods.remove")]


def test_a_history_that_cannot_be_written_does_not_hide_the_write(
        store, backend, monkeypatch, caplog) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("secret text that must not be logged")

    plan = prices.make_plan(backend, store, ranges("130"))
    monkeypatch.setattr(price_history, "note_write", broken)
    done = prices.apply_plan(backend, store, plan, csv_sha256="0" * 64)
    assert done.verified
    assert "RuntimeError" in caplog.text and "secret text" not in caplog.text


# ---------------------------------------------------------- writes made before it


def test_the_writes_made_before_the_history_existed_are_read_once(store) -> None:
    old = {"origin": "csv", "ranges": [["2027-07-01", "2027-07-04", "130", 3]],
           "before": [["2027-07-01", "2027-07-04", "100", 2]],
           "after": [["2027-07-01", "2027-07-04", "130", 3]],
           "write_error": None, "verified": True, "pending": False}
    newer = {"ranges": [["2027-07-03", "2027-07-04", "150", None]],  # an early record
             "before": [["2027-07-01", "2027-07-04", "130", 3]],
             "after": [["2027-07-01", "2027-07-02", "130", 3],
                       ["2027-07-03", "2027-07-04", "150", 3]],
             "write_error": None}
    first = store.audit("fake", "prices.apply", old)
    second = store.audit("fake", "prices.apply", newer)
    store.audit("fake", "something.else", {"before": [["2027-07-01", "2027-07-01", "9", 1]]})
    found = price_history.versions(store, "fake")
    assert held(store, "2027-07-01") == [("100", 2, "calendar"), ("130", 3, "csv")]
    assert held(store, "2027-07-04") == [
        ("100", 2, "calendar"), ("130", 3, "csv"), ("150", 3, "csv")]
    assert {v.audit_id for v in found} == {first, second}
    # Dated as the audit records are, and not read a second time.
    stamps = {row["id"]: row["ts"] for row in store.audit_actions("prices.apply")}
    assert {v.seen_at.isoformat() for v in found if v.audit_id == first} == {stamps[first]}
    assert price_history.backfill(store) is False
    assert len(price_history.versions(store, "fake")) == len(found)


def test_the_first_write_after_the_update_is_not_kept_twice(store, backend) -> None:
    push(backend, store, ranges("130"))  # its record is read with the earlier ones
    assert len(store.price_history("fake")) == 20
    push(backend, store, ranges("130"))  # nothing has changed: no row
    assert len(store.price_history("fake")) == 20


# -------------------------------------------------------------------------- reading


def test_record_reads_the_calendar_and_keeps_what_differs(store, backend) -> None:
    done = price_history.record(backend, store, FIRST, LAST)
    assert (done.nights, done.added) == (10, 10)
    backend.set_calendar(day("2027-07-02"), day("2027-07-03"), "140")
    again = price_history.record(backend, store, FIRST, LAST)
    assert (again.nights, again.added) == (10, 2)
    assert backend.price_writes == []
    with pytest.raises(RentalkitError, match="before the first"):
        price_history.record(backend, store, LAST, FIRST)


def test_the_check_of_the_saved_periods_is_a_reading_too(store, backend) -> None:
    saved_periods.check(backend, store, first=FIRST, last=LAST, nightly=D("100"),
                        weekend=D("100"))
    assert len(store.price_history("fake")) == 10


def changed(store: Store, backend: FakeBackend) -> list[price_history.Change]:
    """Two writes: all ten nights to 130, then the weekend 2 and 3 July to 150."""
    push(backend, store, ranges("130"))
    push(backend, store, ranges("150", start=day("2027-07-02"), end=day("2027-07-03")))
    return price_history.changes(price_history.versions(store, "fake"))


def test_the_changes_are_runs_of_nights_newest_first(store, backend) -> None:
    rows = changed(store, backend)
    assert [(r.start.isoformat(), r.end.isoformat(), str(r.old_price), str(r.price),
             r.old_min_stay, r.min_stay, r.source, r.nights) for r in rows] == [
        ("2027-07-02", "2027-07-03", "130", "150", 3, 3, "csv", 2),
        ("2027-07-01", "2027-07-10", "100", "130", 2, 3, "csv", 10),
    ]
    assert rows[1].change_pct == D("30.0") and not rows[1].first_seen
    with_first = price_history.changes(price_history.versions(store, "fake"), first_seen=True)
    assert with_first[-1].first_seen and with_first[-1].old_price is None
    assert with_first[-1].change_pct is None and with_first[-1].nights == 10


def test_the_numbers_of_a_month_and_of_a_saved_period(store, backend) -> None:
    backend.set_calendar(day("2027-08-01"), day("2027-08-02"), "200")
    changed(store, backend)
    price_history.record(backend, store, day("2027-08-01"), day("2027-08-02"))
    found = price_history.versions(store, "fake")
    july, august = price_history.by_month(found)
    assert (july.label, july.nights, july.start, july.end) == ("2027-07", 10, FIRST, LAST)
    assert (july.average, july.lowest, july.highest) == (D("134.00"), D("130"), D("150"))
    assert (july.first_average, july.change_pct) == (D("100.00"), D("34.0"))
    assert (july.changed, july.versions) == (10, 2)
    assert (august.label, august.nights, august.average, august.changed, august.versions,
            august.change_pct) == ("2027-08", 2, D("200.00"), 0, 0, None)

    saved = store.save_periods([PricePeriod(start=day("2027-07-02"), end=day("2027-07-03"),
                                            price=D("150"), name="Long weekend")],
                               origin="push")
    weekend, others = price_history.by_period(found, saved)
    assert (weekend.label, weekend.nights, weekend.average, weekend.first_average,
            weekend.versions) == ("Long weekend", 2, D("150.00"), D("100.00"), 2)
    assert (others.label, others.nights, others.average) == (
        price_history.NO_PERIOD, 10, D("144.00"))


def test_the_prices_as_they_were_on_a_day_are_a_price_file(store, backend) -> None:
    store.record_prices("fake", [(n, D("100"), 2) for n in daterange(FIRST, LAST)],
                        source="calendar", at="2026-12-01T09:00:00+00:00")
    store.record_prices("fake", [(n, D("130"), 3) for n in daterange(FIRST, LAST)],
                        source="csv", at="2026-12-03T09:00:00+00:00")
    store.record_prices("fake", [(day("2027-07-02"), D("150"), 3),
                                 (day("2027-07-03"), D("150"), 3)],
                        source="csv", at="2026-12-05T09:00:00+00:00")
    store.set_meta(price_history.BACKFILL_KEY, "done")
    saved = store.save_periods([PricePeriod(start=FIRST, end=LAST, price=D("130"),
                                            name="Summer", moves="weekday")], origin="push")
    found = price_history.versions(store, "fake")

    def file(when: str) -> list[tuple]:
        made = price_history.periods_as_of(found, saved, price_history.moment(when))
        if made:  # the file is one that the price reader reads
            assert prices.read_price_file(periods.write_csv(made), **GUARDS).periods == made
        return [(p.start.isoformat(), p.end.isoformat(), str(p.price),
                 None if p.weekend_price is None else str(p.weekend_price), p.min_stay,
                 p.name, p.moves) for p in made]

    assert file("2026-11-30") == []  # nothing was known then
    assert file("2026-12-02") == [("2027-07-01", "2027-07-10", "100", None, 2, "Summer",
                                   "weekday")]
    assert file("2026-12-03T08:59") == file("2026-12-02")
    assert file("2026-12-04") == [("2027-07-01", "2027-07-10", "130", None, 3, "Summer",
                                   "weekday")]
    # The second weekend still costs 130: the period is split where that changes.
    assert file("9999-12-31") == [
        ("2027-07-01", "2027-07-08", "130", "150", 3, "Summer", "weekday"),
        ("2027-07-09", "2027-07-10", "130", None, 3, "Summer", "weekday")]


def test_a_day_ends_in_the_time_zone_of_the_owner() -> None:
    rome = ZoneInfo("Europe/Rome")
    assert price_history.moment("2026-12-03", rome) == datetime(
        2026, 12, 3, 22, 59, 59, tzinfo=UTC)
    assert price_history.moment(" 2026-12-03T10:15 ") == datetime(
        2026, 12, 3, 10, 15, tzinfo=UTC)
    assert price_history.moment("2026-12-03T10:15+01:00") == datetime(
        2026, 12, 3, 9, 15, tzinfo=UTC)
    with pytest.raises(RentalkitError, match="not a day or a moment"):
        price_history.moment("yesterday")


def test_every_version_is_a_row_of_the_csv(store, backend) -> None:
    done = push(backend, store, ranges("130", end=day("2027-07-02")))
    saved = store.save_periods([PricePeriod(start=day("2027-07-02"), end=day("2027-07-02"),
                                            price=D("130"), name="Fair, the long one")],
                               origin="push")
    lines = price_history.write_csv(
        price_history.versions(store, "fake", last=day("2027-07-02")), saved).splitlines()
    assert lines[0] == "night,weekday,price,min_stay,period,seen_at,source,audit_record"
    cells = [line.split(",") for line in lines[1:]]
    assert [c[:4] for c in cells] == [
        ["2027-07-01", "Thu", "100", "2"], ["2027-07-01", "Thu", "130", "3"],
        ["2027-07-02", "Fri", "100", "2"], ["2027-07-02", "Fri", "130", "3"]]
    assert lines[4].startswith('2027-07-02,Fri,130,3,"Fair, the long one",2')
    # What the nights cost before was already seen by the dry run: no write stands
    # behind those rows.
    assert lines[4].endswith(f",csv,{done.audit_id}") and lines[1].endswith(",calendar,")
