"""What the cleaner charged for a stay, in the ledger: the lines go where the cleaning
check puts them, and a cost that is not known is blank. All data here is synthetic."""

from __future__ import annotations

import csv
import io
from datetime import date
from decimal import Decimal

import pytest

from rentalkit.config import Config
from rentalkit.models import ReservationStatus
from rentalkit.services import cleaning, ledger
from rentalkit.store import Store
from tests.unit.ledger_harness import TODAY, full, line, statement, stay

YEAR = ledger.year_period(2026)
WHOLE = (date(2026, 1, 1), date(2026, 12, 31))


def build(store: Store, config: Config, period: ledger.Period = YEAR, **more) -> ledger.Ledger:
    return ledger.build(store, config, period, today=TODAY, **more)


def by_code(book: ledger.Ledger) -> dict[str, ledger.LedgerRow]:
    return {row.code: row for row in book.rows}


@pytest.fixture
def season(store) -> Store:
    """Stays from March to December with the money of each stored, and the statements of
    March, August, September and October: a line after a stay, a second cleaning, a
    cleaning during a stay, lines without a stay, stays without a line."""
    stays = [
        stay(1, date(2026, 3, 10), date(2026, 3, 12)),
        stay(2, date(2026, 7, 28), date(2026, 8, 2)),
        stay(3, date(2026, 8, 2), date(2026, 8, 9)),
        stay(4, date(2026, 8, 12), date(2026, 8, 20)),
        stay(5, date(2026, 8, 25), date(2026, 9, 3)),
        stay(6, date(2026, 9, 10), date(2026, 9, 14)),
        stay(7, date(2026, 10, 1), date(2026, 10, 5)),
        stay(8, date(2026, 10, 10), date(2026, 10, 12)),
        stay(9, date(2026, 11, 20), date(2026, 11, 25)),
        stay(10, date(2026, 12, 1), date(2026, 12, 10)),
    ]
    store.upsert_reservations(stays)
    for booked in stays:
        store.save_invoice(booked, full("500.00"))
    statement(store, "2026-03", (date(2026, 3, 5), "45.00"), (date(2026, 3, 12), "50.00"))
    statement(store, "2026-08",
              (date(2026, 8, 2), "60.00"),  # after HMSYNTH002, on the day the next arrive
              (date(2026, 8, 9), "70.00"), (date(2026, 8, 10), "20.00"),  # and a second one
              (date(2026, 8, 15), "30.00"),  # during HMSYNTH004
              (date(2026, 8, 21), "65.00"),
              (date(2026, 1, 15), "40.00"))  # long before any stay
    statement(store, "2026-09", (date(2026, 9, 3), "80.00"), (date(2026, 9, 20), "55.00"))
    statement(store, "2026-10", (date(2026, 10, 12), "50.00"), (date(2026, 10, 20), "33.00"))
    return store


def checked(store: Store, config: Config) -> tuple[dict[str, list[Decimal]], list[Decimal],
                                                   set[str]]:
    """What the checks of the stored months say: the amounts tied to each stay, the
    amounts tied to none, and the stays they list as missing."""
    tied: dict[str, list[Decimal]] = {}
    loose: list[Decimal] = []
    missing: set[str] = set()
    for found in store.cleaning_statements():
        result = cleaning.check(store, config, found.month, today=TODAY)
        for row in result.rows:
            if row.status == cleaning.NO_STAY:
                loose.append(row.line.amount)
            else:
                assert row.stay is not None
                tied.setdefault(row.stay.code, []).append(row.line.amount)
        missing |= {item.stay.code for item in result.missing}
    return tied, loose, missing


def test_the_lines_go_to_the_stays_the_check_ties_them_to(season, config) -> None:
    tied, loose, missing = checked(season, config)
    # The scenario holds every case, or this test would say little.
    assert sorted(tied) == ["HMSYNTH001", "HMSYNTH002", "HMSYNTH003", "HMSYNTH004",
                            "HMSYNTH005", "HMSYNTH006", "HMSYNTH008"]
    assert len(tied["HMSYNTH003"]) == 2 and len(tied["HMSYNTH004"]) == 2
    assert len(tied["HMSYNTH008"]) == 2 and sorted(loose) == [Decimal("40.00"), Decimal("45.00")]
    assert missing == {"HMSYNTH007"}

    costs, unclaimed = cleaning.costs(season, *WHOLE)
    assert {code: sorted(row.line.amount for row in rows) for code, rows in costs.items()
            if rows} == {code: sorted(amounts) for code, amounts in tied.items()}
    assert sorted(row.line.amount for row in unclaimed) == sorted(loose)
    # Every confirmed stay that ended in the window is there, with or without a line.
    assert sorted(code for code, rows in costs.items() if not rows) == [
        "HMSYNTH007", "HMSYNTH009", "HMSYNTH010"]

    rows = by_code(build(season, config))
    for code, amounts in tied.items():
        assert rows[code].cleaning_cost == sum(amounts, Decimal("0")), code
    assert rows["HMSYNTH007"].cleaning_cost is None


def test_a_window_gives_what_the_whole_gives_for_its_stays(season) -> None:
    whole, _ = cleaning.costs(season, *WHOLE)
    for first, last in ((date(2026, 8, 1), date(2026, 8, 31)),
                        (date(2026, 9, 3), date(2026, 9, 3)),
                        (date(2026, 10, 1), date(2026, 12, 31))):
        part, loose = cleaning.costs(season, first, last)
        ended = [code for code, row in by_code(
            ledger.build(season, Config(), YEAR, by="departure", today=TODAY)).items()
            if first <= row.departure <= last]
        assert sorted(part) == sorted(ended)
        assert all(part[code] == whole[code] for code in part)
        assert all(first <= row.line.day <= last for row in loose)
    assert cleaning.costs(season, date(2026, 8, 1), date(2026, 8, 31))[1] == ()
    assert [row.line.amount for row in cleaning.costs(
        season, date(2026, 1, 1), date(2026, 3, 31))[1]] == [Decimal("40.00"), Decimal("45.00")]


def test_only_confirmed_stays_have_a_cleaning(store) -> None:
    store.upsert_reservations([
        stay(1, date(2026, 8, 1), date(2026, 8, 5), status=ReservationStatus.cancelled)])
    statement(store, "2026-08", (date(2026, 8, 5), "60.00"))
    tied, loose = cleaning.costs(store, *WHOLE)
    assert tied == {} and [row.line.amount for row in loose] == [Decimal("60.00")]


def test_the_cost_of_a_stay_is_the_sum_of_its_lines(season, config) -> None:
    rows = by_code(build(season, config))
    one = rows["HMSYNTH002"]
    assert (one.cleaning_cost, one.left, one.remarks) == (
        Decimal("60.00"), Decimal("440.00"), ())
    second = rows["HMSYNTH003"]  # the cleaning after it and a second one
    assert (second.cleaning_cost, second.left) == (Decimal("90.00"), Decimal("410.00"))
    assert second.remarks == ("2 cleaning lines",)
    during = rows["HMSYNTH004"]  # a cleaning during it and the one after it
    assert (during.cleaning_cost, during.remarks) == (Decimal("95.00"), ("2 cleaning lines",))
    # The line of 3 September is on the statement of September and belongs to the stay
    # that arrived in August: the row of August has it.
    assert (rows["HMSYNTH005"].month, rows["HMSYNTH005"].cleaning_cost) == (
        "2026-08", Decimal("80.00"))


def test_a_cost_that_is_not_known_is_blank_and_the_row_says_why(season, config) -> None:
    rows = by_code(build(season, config))
    missing = rows["HMSYNTH007"]
    assert (missing.cleaning_cost, missing.left) == (None, None)
    assert missing.remarks == ("no cleaning on the statement of 2026-10",)
    absent = rows["HMSYNTH009"]
    assert (absent.cleaning_cost, absent.left) == (None, None)
    assert absent.remarks == ("cleaning statement of 2026-11 not stored yet",)
    running = rows["HMSYNTH010"]
    assert (running.cleaning_cost, running.left) == (None, None)
    assert running.remarks == (ledger.NOT_ENDED,) == ("not ended yet",)
    # None of them is a zero anywhere.
    written = {row["code"]: row for row in csv.DictReader(io.StringIO(
        ledger.to_csv(build(season, config))))}
    for code in ("HMSYNTH007", "HMSYNTH009", "HMSYNTH010"):
        assert (written[code]["cleaning_cost"], written[code]["left"]) == ("", "")
        assert written[code]["payout"] == "500.00"
    total = build(season, config).total[0]
    assert total.cleaning_cost == ledger.Sum(Decimal("513.00"), 7)
    assert total.left == ledger.Sum(Decimal("2987.00"), 7)
    assert ledger.coverage(total, ["payout", "cleaning_cost", "left"]) == [
        "cleaning cost: 7 of 10 stays", "left: 7 of 10 stays"]
    assert ("No cleaning statement is stored for 2026-11: the stays that ended then have no "
            "cleaning cost, and nothing is taken off their payout.") in build(
                season, config).notes


def test_a_stay_that_has_not_ended_has_no_cost_even_with_a_line_during_it(
        store, config) -> None:
    booked = stay(1, date(2026, 11, 28), date(2026, 12, 10))
    store.upsert_reservations([booked])
    store.save_invoice(booked, full())
    statement(store, "2026-12", (date(2026, 12, 2), "30.00"))
    row = build(store, config).rows[0]
    assert (row.cleaning_cost, row.left, row.remarks) == (None, None, ("not ended yet",))
    ended = ledger.build(store, config, YEAR, today=date(2026, 12, 10)).rows[0]
    assert (ended.cleaning_cost, ended.left) == (Decimal("30.00"), Decimal("571.40"))


def test_what_is_left_needs_both_the_payout_and_the_cost(store, config) -> None:
    unread = stay(1, date(2026, 8, 1), date(2026, 8, 5))
    store.upsert_reservations([unread])
    statement(store, "2026-08", (date(2026, 8, 5), "60.00"))
    row = build(store, config).rows[0]
    assert (row.payout, row.cleaning_cost, row.left) == (None, Decimal("60.00"), None)
    assert row.remarks == ("money not read yet",)
    total = build(store, config).total[0]
    assert total.cleaning_cost == ledger.Sum(Decimal("60.00"), 1)
    assert total.left == ledger.Sum(None, 0)


def test_a_cancelled_booking_that_paid_out_has_no_cleaning(store, config) -> None:
    gone = stay(1, date(2026, 8, 1), date(2026, 8, 5), status=ReservationStatus.cancelled)
    store.upsert_reservations([gone])
    store.save_invoice(gone, [line("payout", "100.00")])
    statement(store, "2026-08", (date(2026, 8, 5), "60.00"))
    row = build(store, config).rows[0]
    assert (row.cleaning_cost, row.left, row.remarks) == (None, None, ("cancelled, paid out",))


def test_without_any_statement_the_cleaning_is_left_out_and_the_file_keeps_its_columns(
        store, config) -> None:
    booked = stay(1, date(2026, 8, 1), date(2026, 8, 5))
    store.upsert_reservations([booked])
    store.save_invoice(booked, full())
    book = build(store, config)
    assert not book.cleaning
    assert book.money_columns == tuple(
        name for name in ledger.MONEY_COLUMNS if name not in ("cleaning_cost", "left"))
    row = book.rows[0]
    assert (row.cleaning_cost, row.left, row.remarks) == (None, None, ())
    assert not any("cleaning" in note for note in book.notes)
    text = ledger.to_csv(book)
    assert text.splitlines()[0] == ",".join(ledger.CSV_HEADER)
    written = next(csv.DictReader(io.StringIO(text)))
    assert (written["cleaning_cost"], written["left"]) == ("", "")
    statement(store, "2026-01", (date(2026, 1, 3), "10.00"))
    assert build(store, config).cleaning
    assert build(store, config).money_columns == ledger.MONEY_COLUMNS


def test_lines_without_a_stay_are_shown_with_the_month_and_taken_off_only_when_asked(
        season, config) -> None:
    book = build(season, config)
    march = next(total for total in book.months if total.label == "2026-03")
    assert (march.cleaning_unassigned, march.unassigned_lines) == (Decimal("45.00"), 1)
    assert not march.unassigned_subtracted
    assert march.cleaning_cost == ledger.Sum(Decimal("50.00"), 1)
    assert march.left == ledger.Sum(Decimal("450.00"), 1)
    assert ledger.unassigned_sentence(march) == (
        "1 cleaning line(s) belong to no stay: 45.00 EUR, not taken off what is left")
    august = next(total for total in book.months if total.label == "2026-08")
    assert august.cleaning_unassigned is None and ledger.unassigned_sentence(august) is None
    # The line of January is in a month without a stay: a note names it, and the total
    # of the period has both.
    total = book.total[0]
    assert (total.cleaning_unassigned, total.unassigned_lines) == (Decimal("85.00"), 2)
    assert total.left == ledger.Sum(Decimal("2987.00"), 7)
    assert ("1 cleaning line(s) of 2026-01 belong to no stay (40.00 EUR) and no stay in EUR "
            "falls in that month: they are on no month's total line.") in book.notes
    assert any("are not taken off what is left" in note for note in book.notes)

    asked = build(season, config, all_cleaning=True)
    march = next(total for total in asked.months if total.label == "2026-03")
    assert march.left == ledger.Sum(Decimal("405.00"), 1) and march.unassigned_subtracted
    assert ledger.unassigned_sentence(march) == (
        "1 cleaning line(s) belong to no stay: 45.00 EUR, taken off what is left")
    assert asked.total[0].left == ledger.Sum(Decimal("2902.00"), 7)
    assert asked.total[0].cleaning_cost == total.cleaning_cost
    # The rows are the same either way.
    assert asked.rows == book.rows
    assert any("are taken off what is left" in note for note in asked.notes)


def test_lines_outside_the_period_are_not_in_its_totals(season, config) -> None:
    autumn = build(season, config, ledger.dates_period(date(2026, 9, 1), date(2026, 12, 31)))
    assert all(total.cleaning_unassigned is None for total in (*autumn.months, *autumn.total))
    assert not any("belong to no stay" in note for note in autumn.notes)


def test_a_statement_in_another_currency_is_not_counted_for_the_stay(store, config) -> None:
    booked = stay(1, date(2026, 8, 1), date(2026, 8, 5))
    store.upsert_reservations([booked])
    store.save_invoice(booked, full())
    statement(store, "2026-08", (date(2026, 8, 5), "60.00"), (date(2026, 2, 1), "20.00"),
              currency="CHF")
    book = build(store, config)
    row = book.rows[0]
    assert (row.cleaning_cost, row.left) == (None, None)
    assert row.remarks == ("cleaning charged in CHF, not in EUR: not counted",)
    # And a line without a stay in a currency no stay has is on no total line.
    assert all(total.cleaning_unassigned is None for total in (*book.months, *book.total))
    assert any("1 cleaning line(s) of 2026-02 belong to no stay (20.00 CHF)" in note
               for note in book.notes)
