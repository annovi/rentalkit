"""The saved price periods in the store: they never share a night, so a new one cuts the
older ones it meets into no piece, one or two. All values are invented."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from rentalkit import store as store_module
from rentalkit.models import PricePeriod, SavedPeriod
from rentalkit.store import Store

D = Decimal


def period(start: str, end: str, price: str = "100", weekend: str | None = None,
           **more) -> PricePeriod:
    return PricePeriod(start=date.fromisoformat(start), end=date.fromisoformat(end),
                       price=D(price), weekend_price=D(weekend) if weekend else None, **more)


def spans(found: list[SavedPeriod]) -> list[tuple[str, str, str]]:
    return [(p.start.isoformat(), p.end.isoformat(), p.name) for p in found]


@pytest.fixture
def clock(monkeypatch):
    """The time the store stamps a saved period with."""
    now = {"at": "2026-12-01T10:00:00+00:00"}
    monkeypatch.setattr(store_module, "_now", lambda: now["at"])
    return now


def test_a_period_comes_back_as_it_was_saved(store, clock) -> None:
    (saved,) = store.save_periods(
        [period("2026-12-20", "2027-01-06", "170.50", "210", min_stay=4, name="Christmas",
                moves="date")], origin="push")
    assert saved == SavedPeriod(
        id=1, start=date(2026, 12, 20), end=date(2027, 1, 6), price=D("170.50"),
        weekend_price=D("210"), min_stay=4, name="Christmas", moves="date", origin="push",
        saved_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC))
    assert str(saved.price) == "170.50", "the amount as it was written, not padded or cut"
    assert (saved.year, saved.nights) == (2026, 18), "the year of the first night"
    assert store.periods() == [saved]
    (plain,) = store.save_periods([period("2027-07-01", "2027-07-31", "120")], origin="file")
    assert (plain.weekend_price, plain.min_stay, plain.name, plain.moves, plain.origin) == (
        None, None, "", "date", "file")
    assert plain.period() == period("2027-07-01", "2027-07-31", "120")


def test_a_new_period_inside_an_old_one_leaves_two_pieces(store, clock) -> None:
    (old,) = store.save_periods(
        [period("2027-07-01", "2027-07-31", "150", "180", min_stay=3, name="Summer",
                moves="weekday")], origin="file")
    clock["at"] = "2026-12-02T09:00:00+00:00"
    (new,) = store.save_periods([period("2027-07-10", "2027-07-12", "200", name="Long weekend")],
                                origin="push")
    before, middle, after = store.periods()
    assert spans([before, middle, after]) == [
        ("2027-07-01", "2027-07-09", "Summer"), ("2027-07-10", "2027-07-12", "Long weekend"),
        ("2027-07-13", "2027-07-31", "Summer")]
    assert middle == new and new.origin == "push"
    assert before.id == old.id, "the first piece is the old row"
    assert after.id not in (old.id, new.id)
    for piece in (before, after):
        assert (piece.price, piece.weekend_price, piece.min_stay, piece.moves, piece.origin,
                piece.saved_at) == (D("150"), D("180"), 3, "weekday", "file", old.saved_at)
    assert new.saved_at > old.saved_at


@pytest.mark.parametrize(("new", "left"), [
    (("2027-06-20", "2027-07-05"), ("2027-07-06", "2027-07-31")),   # over its first nights
    (("2027-07-25", "2027-08-10"), ("2027-07-01", "2027-07-24")),   # over its last nights
    (("2027-07-01", "2027-07-01"), ("2027-07-02", "2027-07-31")),   # its first night alone
    (("2027-07-31", "2027-07-31"), ("2027-07-01", "2027-07-30")),   # its last night alone
])
def test_a_new_period_over_one_end_leaves_one_piece(store, new, left) -> None:
    (old,) = store.save_periods([period("2027-07-01", "2027-07-31", name="Summer")],
                                origin="file")
    store.save_periods([period(*new, "200", name="New")], origin="push")
    (piece,) = store.periods(name="Summer")
    assert (piece.start.isoformat(), piece.end.isoformat()) == left
    assert piece.id == old.id and piece.saved_at == old.saved_at
    assert len(store.periods()) == 2


@pytest.mark.parametrize("new", [
    ("2027-07-01", "2027-07-31"), ("2027-06-30", "2027-08-01"), ("2027-07-01", "2027-08-01"),
])
def test_a_new_period_over_all_of_an_old_one_leaves_no_piece(store, new) -> None:
    store.save_periods([period("2027-07-01", "2027-07-31", name="Summer")], origin="file")
    store.save_periods([period(*new, "200", name="New")], origin="push")
    assert spans(store.periods()) == [(*new, "New")]


def test_neighbours_are_not_cut(store) -> None:
    store.save_periods([period("2027-07-01", "2027-07-31", name="Summer")], origin="file")
    store.save_periods([period("2027-06-20", "2027-06-30", name="Before"),
                        period("2027-08-01", "2027-08-10", name="After")], origin="file")
    assert spans(store.periods()) == [
        ("2027-06-20", "2027-06-30", "Before"), ("2027-07-01", "2027-07-31", "Summer"),
        ("2027-08-01", "2027-08-10", "After")]


def test_one_new_period_cuts_every_old_one_it_meets(store) -> None:
    store.save_periods([
        period("2026-12-01", "2026-12-19", name="Advent"),
        period("2026-12-20", "2027-01-06", name="Christmas"),
        period("2027-01-07", "2027-01-31", name="January"),
    ], origin="file")
    store.save_periods([period("2026-12-15", "2027-01-10", "300", name="Holidays")],
                       origin="push")
    assert spans(store.periods()) == [
        ("2026-12-01", "2026-12-14", "Advent"), ("2026-12-15", "2027-01-10", "Holidays"),
        ("2027-01-11", "2027-01-31", "January")]


def test_a_period_across_the_turn_of_the_year_is_cut_in_two_years(store) -> None:
    store.save_periods([period("2026-12-20", "2027-01-06", name="Christmas")], origin="file")
    store.save_periods([period("2026-12-31", "2027-01-01", "400", name="New Year")],
                       origin="file")
    assert spans(store.periods()) == [
        ("2026-12-20", "2026-12-30", "Christmas"), ("2026-12-31", "2027-01-01", "New Year"),
        ("2027-01-02", "2027-01-06", "Christmas")]
    assert [p.year for p in store.periods()] == [2026, 2026, 2027]


def test_the_new_periods_of_one_list_cut_each_other_too(store) -> None:
    saved = store.save_periods([period("2027-07-01", "2027-07-31", name="Summer"),
                                period("2027-07-20", "2027-08-05", name="Late")], origin="file")
    assert spans(store.periods()) == [("2027-07-01", "2027-07-19", "Summer"),
                                      ("2027-07-20", "2027-08-05", "Late")]
    assert spans(saved) == spans(store.periods()), "returned as they were saved"


def test_what_the_source_does_not_say_is_kept_from_the_period_with_the_same_nights(
        store) -> None:
    store.save_periods([period("2027-03-25", "2027-03-30", "150", name="Easter week",
                               moves="easter"),
                        period("2027-07-05", "2027-07-18", "150", name="Summer",
                               moves="weekday")], origin="push")
    new = [period("2027-03-25", "2027-03-30", "160", name="Easter"),     # the same nights
           period("2027-07-05", "2027-07-17", "160", name="July")]       # one night less
    saved = store.save_periods(new, origin="push", keep=("moves",))
    assert [(p.name, str(p.price), p.moves) for p in saved] == [
        ("Easter", "160", "easter"), ("July", "160", "date")]
    assert [p.name for p in store.periods()] == ["Easter", "July", "Summer"]
    # The name too, where the source has none to give.
    (named,) = store.save_periods([period("2027-03-25", "2027-03-30", "170")], origin="file",
                                  keep=("name", "moves"))
    assert (named.name, named.moves, named.origin) == ("Easter", "easter", "file")
    # Without it, a new period is what it says.
    (plain,) = store.save_periods([period("2027-03-25", "2027-03-30", "170")], origin="file")
    assert (plain.name, plain.moves) == ("", "date")
    with pytest.raises(ValueError, match="keep"):
        store.save_periods(new, origin="push", keep=("price",))


def test_saving_is_one_transaction(store) -> None:
    store.save_periods([period("2027-07-01", "2027-07-31", name="Summer")], origin="file")

    def half_a_list():
        yield period("2027-07-10", "2027-07-12", name="Long weekend")
        raise RuntimeError("the list broke off")

    with pytest.raises(RuntimeError):
        store.save_periods(half_a_list(), origin="push")
    assert spans(store.periods()) == [("2027-07-01", "2027-07-31", "Summer")], \
        "neither the new period nor the cut it made"
    with pytest.raises(ValueError, match="origin must be one of push, file, calendar"):
        store.save_periods([period("2027-08-01", "2027-08-02")], origin="guess")
    assert len(store.periods()) == 1


def test_listing_by_span_name_year_and_id(store) -> None:
    store.save_periods([
        period("2027-07-01", "2027-07-31", name="Summer"),
        period("2026-12-20", "2027-01-06", name="Christmas"),
        period("2027-12-20", "2028-01-06", name="christmas "),
        period("2027-03-26", "2027-03-29"),
        period("2028-07-01", "2028-07-31", name="SUMMER"),
    ], origin="file")
    everything = store.periods()
    assert [p.start.isoformat() for p in everything] == [
        "2026-12-20", "2027-03-26", "2027-07-01", "2027-12-20", "2028-07-01"], "by first night"
    # A span: every period with a night in it, the ends included.
    assert spans(store.periods(first=date(2027, 1, 6), last=date(2027, 3, 26))) == [
        ("2026-12-20", "2027-01-06", "Christmas"), ("2027-03-26", "2027-03-29", "")]
    assert spans(store.periods(first=date(2027, 1, 7), last=date(2027, 3, 25))) == []
    assert len(store.periods(first=date(2027, 7, 31))) == 3
    assert len(store.periods(last=date(2027, 7, 1))) == 3
    # A name: without regard to case and surrounding blanks; stored as written.
    assert [p.name for p in store.periods(name=" CHRISTMAS")] == ["Christmas", "christmas "]
    assert [p.year for p in store.periods(name="summer")] == [2027, 2028]
    assert spans(store.periods(name="")) == [("2027-03-26", "2027-03-29", "")]
    assert store.periods(name="Easter") == []
    # A year: the year of the first night.
    assert [p.name for p in store.periods(year=2027)] == ["", "Summer", "christmas "]
    assert [p.name for p in store.periods(year=2026)] == ["Christmas"]
    assert spans(store.periods(name="christmas", year=2027)) == [
        ("2027-12-20", "2028-01-06", "christmas ")]
    ids = [everything[0].id, everything[4].id, 999]
    assert store.periods(ids=ids) == [everything[0], everything[4]]
    assert store.periods(ids=[]) == []


def test_name_and_moves_are_set_for_given_ids(store) -> None:
    a, b, c = store.save_periods([
        period("2027-03-26", "2027-03-29"), period("2027-07-01", "2027-07-31", name="Summer"),
        period("2028-04-14", "2028-04-17")], origin="calendar")
    assert store.set_periods([a.id, c.id, c.id, 999], name="  Easter ", moves="easter") == 2
    assert [(p.name, p.moves) for p in store.periods()] == [
        ("Easter", "easter"), ("Summer", "date"), ("Easter", "easter")]
    assert store.set_periods([b.id], moves="weekday") == 1
    assert store.set_periods([b.id], name="") == 1
    (changed,) = store.periods(ids=[b.id])
    assert (changed.name, changed.moves, changed.price, changed.origin) == (
        "", "weekday", b.price, "calendar"), "nothing else changes"
    with pytest.raises(ValueError, match="moves must be one of date, easter, weekday"):
        store.set_periods([a.id], moves="yearly")


def test_periods_are_deleted_by_id(store) -> None:
    a, b = store.save_periods([period("2027-03-26", "2027-03-29"),
                               period("2027-07-01", "2027-07-31")], origin="file")
    assert store.delete_periods([a.id, a.id, 999]) == 1
    assert store.periods() == [b]
    assert store.delete_periods([]) == 0


def test_an_existing_database_gets_the_table_on_the_next_start(tmp_path) -> None:
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE meta (backend TEXT NOT NULL DEFAULT '', key TEXT NOT NULL, "
               "value TEXT NOT NULL, PRIMARY KEY (backend, key))")
    db.execute("INSERT INTO meta VALUES ('', 'kept', 'yes')")
    db.commit()
    db.close()
    store = Store(path)
    assert store.periods() == [] and store.get_meta("kept") == "yes"
    store.save_periods([period("2027-07-01", "2027-07-31", name="Summer")], origin="file")
    store.close()
    again = Store(path)
    assert spans(again.periods()) == [("2027-07-01", "2027-07-31", "Summer")]
    again.close()
