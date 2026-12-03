"""The check of a cleaner's statement against the stays: which stay a line belongs to,
what fee is expected for it, which stays have no line, and the totals."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from rentalkit.config import Config
from rentalkit.errors import RentalkitError
from rentalkit.models import Reservation, ReservationStatus
from rentalkit.services import cleaning
from rentalkit.store import Store
from tests.fakes import make_reservation

TODAY = date(2026, 12, 15)
RULE = {"base": 50, "included_guests": 2, "per_extra_guest": 10}


def stay(code: str, arrival: str, departure: str, *, adults: int = 2, children: int = 0,
         infants: int | None = None,
         status: ReservationStatus = ReservationStatus.confirmed) -> Reservation:
    reservation = make_reservation(
        code[-3:], code, arrival=date.fromisoformat(arrival),
        departure=date.fromisoformat(departure), adults=adults, children=children,
        status=status)
    reservation.infants = infants
    return reservation


# One rental in November 2026: A and B change over on the 5th, C comes after a gap, D
# leaves on the last day but one.
A = ("HMSYNTH001", "2026-11-01", "2026-11-05")
B = ("HMSYNTH002", "2026-11-05", "2026-11-09")
C = ("HMSYNTH003", "2026-11-12", "2026-11-15")
D = ("HMSYNTH004", "2026-11-20", "2026-11-29")


def november(store: Store) -> None:
    store.upsert_reservations([
        stay(*A), stay(*B, children=2), stay(*C, adults=3), stay(*D)])


def keep(store: Store, config: Config, month: str, text: str, *, replace: bool = False) -> None:
    draft = cleaning.parse_statement(text, month=month, day_first=True, today=TODAY)
    cleaning.save_statement(store, config, draft, source="csv", replace=replace)


def look(store: Store, config: Config, month: str = "2026-11") -> cleaning.Check:
    return cleaning.check(store, config, month, today=TODAY)


def rule(**settings) -> Config:
    return Config(cleaning={**RULE, **settings})


def shown(result: cleaning.Check) -> list[tuple[str, str, str | None]]:
    """(day, status, code of the stay) of every row."""
    return [(row.line.day.isoformat(), row.status, row.stay.code if row.stay else None)
            for row in result.rows]


# ------------------------------------------------------------- which stay a line has


def test_a_cleaning_on_a_changeover_day_belongs_to_the_stay_that_left(store: Store) -> None:
    november(store)
    config = rule()
    keep(store, config, "2026-11", "2026-11-05;50\n2026-11-09;70\n")
    first, second = look(store, config).rows
    assert first.status == "ok" and first.stay == cleaning.Stay(
        code="HMSYNTH001", arrival=date(2026, 11, 1), departure=date(2026, 11, 5), guests=2,
        infants=0)
    # Both stays stand in the row, with their numbers: the one that left sets the fee.
    assert first.arriving is not None and (first.arriving.code, first.arriving.guests) == (
        "HMSYNTH002", 4)
    assert (first.guests, first.expected, first.difference) == (2, 50, 0)
    assert second.status == "ok" and second.stay.code == "HMSYNTH002"
    assert (second.guests, second.expected, second.difference) == (4, 70, 0)
    assert second.arriving.code == "HMSYNTH003" and second.arriving.guests == 3
    assert first.remarks == () and second.remarks == ()


def test_after_a_gap_the_cleaning_belongs_to_the_stay_that_ended_last(store: Store) -> None:
    november(store)
    config = rule()
    # The day after C left; and for B, the day the next guests (C) arrive.
    keep(store, config, "2026-11", "2026-11-16;60\n2026-11-12;70\n2026-11-05;50\n")
    result = look(store, config)
    assert shown(result) == [
        ("2026-11-16", "ok", "HMSYNTH003"), ("2026-11-12", "ok", "HMSYNTH002"),
        ("2026-11-05", "ok", "HMSYNTH001")], "the rows keep the order of the statement"
    assert [row.expected for row in result.rows] == [60, 70, 50]
    assert result.rows[0].arriving.code == "HMSYNTH004"
    assert result.rows[1].arriving.code == "HMSYNTH003"


def test_a_second_line_after_one_stay_is_a_second_cleaning_and_takes_no_older_stay(
        store: Store) -> None:
    store.upsert_reservations([stay("HMSYNTH009", "2026-10-24", "2026-10-28"), stay(*A)])
    config = rule()
    keep(store, config, "2026-11", "2026-11-07;50\n2026-11-05;50\n2026-11-05;20\n")
    late, first, same_day = look(store, config).rows
    assert first.status == "ok" and first.stay.code == "HMSYNTH001"
    # An earlier line of the same day has the stay, and so has a line of an earlier day.
    for row in (same_day, late):
        assert row.status == "second cleaning" and row.stay.code == "HMSYNTH001"
        assert (row.guests, row.expected, row.difference) == (None, None, None)
        assert row.remarks == ("the stay HMSYNTH001 already has the cleaning of 2026-11-05; "
                               "a second cleaning has no expected fee",)


def test_a_cleaning_during_a_stay_has_no_expected_fee(store: Store) -> None:
    november(store)
    config = rule()
    keep(store, config, "2026-11", "2026-11-22;30;2\n2026-11-20;60\n2026-11-29;50\n")
    during, arrival_day, departure_day = look(store, config).rows
    assert during.status == "during a stay" and during.stay.code == "HMSYNTH004"
    assert (during.guests, during.expected, during.difference) == (None, None, None)
    assert during.remarks == ("falls inside the stay HMSYNTH004 (2026-11-20 to 2026-11-29); a "
                              "cleaning during a stay has no expected fee",)
    # The days a stay begins and ends on are not inside it.
    assert (arrival_day.status, arrival_day.stay.code) == ("ok", "HMSYNTH003")
    assert (departure_day.status, departure_day.stay.code) == ("ok", "HMSYNTH004")


@pytest.mark.parametrize(("day", "status"), [("2026-11-02", "ok"), ("2026-11-03", "no stay")])
def test_a_stay_that_ended_more_than_62_days_before_is_no_stay_to_match(
        store: Store, day: str, status: str) -> None:
    store.upsert_reservations([stay("HMSYNTH009", "2026-08-28", "2026-09-01")])
    config = rule()
    keep(store, config, "2026-11", f"{day};50\n")
    [row] = look(store, config).rows
    assert row.status == status
    if status == "no stay":
        assert row.stay is None and row.expected is None
        assert row.remarks == ("no stay ended in the 62 days before this day",)


def test_a_line_before_any_stay_has_no_stay(store: Store) -> None:
    store.upsert_reservations([stay(*C)])
    config = rule()
    keep(store, config, "2026-11", "2026-11-10;50\n2026-11-12;50\n")
    result = look(store, config)
    assert [row.status for row in result.rows] == ["no stay", "no stay"]
    assert result.rows[0].arriving.code == "HMSYNTH003", "the next arrival is still shown"
    # The stay is stored, and listed as one without a line: reading the reservations
    # again would find nothing new.
    assert result.notes == () and [item.stay.code for item in result.missing] == ["HMSYNTH003"]


def test_without_any_stay_around_the_lines_the_check_says_to_read_the_reservations(
        store: Store) -> None:
    store.upsert_reservations([stay("HMSYNTH009", "2026-03-01", "2026-03-05")])
    config = rule()
    keep(store, config, "2026-11", "2026-11-10;50\n2026-11-12;50\n")
    result = look(store, config)
    assert [row.status for row in result.rows] == ["no stay", "no stay"]
    assert result.notes == (
        "No confirmed stay is stored for the days of these lines. Read the reservations "
        'first: `rentalkit reservations sync`, or "Sync now" on the Overview page.',)


@pytest.mark.parametrize("status", [
    ReservationStatus.cancelled, ReservationStatus.blocked, ReservationStatus.request])
def test_only_confirmed_stays_count(store: Store, status: ReservationStatus) -> None:
    november(store)
    store.upsert_reservations([stay("HMSYNTH008", "2026-11-09", "2026-11-11", status=status)])
    config = rule()
    keep(store, config, "2026-11", "2026-11-11;70\n2026-11-10;70\n")
    result = look(store, config)
    # Neither inside it nor after it: both lines go to B, which left on the 9th.
    assert shown(result) == [("2026-11-11", "second cleaning", "HMSYNTH002"),
                             ("2026-11-10", "ok", "HMSYNTH002")]
    assert "HMSYNTH008" not in [item.stay.code for item in result.missing]
    assert result.totals.stays == 4


# ------------------------------------------------------------- two statements, one stay


def test_a_line_of_the_next_statement_claims_a_stay_of_this_month(store: Store) -> None:
    store.upsert_reservations([
        stay(*A), stay("HMSYNTH004", "2026-11-24", "2026-11-30"),
        stay("HMSYNTH005", "2026-12-04", "2026-12-08")])
    config = rule()
    keep(store, config, "2026-11", "2026-11-05;50\n")
    [left_out] = look(store, config).missing
    assert left_out.stay.code == "HMSYNTH004" and left_out.remarks == (
        "it ended in the last days of the month: its cleaning may be on the next statement",)

    keep(store, config, "2026-12", "2026-12-01;50\n2026-12-08;50\n")
    assert look(store, config).missing == (), "the line of 1 December has it"
    assert shown(look(store, config, "2026-12")) == [
        ("2026-12-01", "ok", "HMSYNTH004"), ("2026-12-08", "ok", "HMSYNTH005")]
    # And what November shows for its own line is what it showed before.
    assert shown(look(store, config)) == [("2026-11-05", "ok", "HMSYNTH001")]


def test_a_stay_the_statement_before_has_is_a_second_cleaning_here(store: Store) -> None:
    store.upsert_reservations([stay("HMSYNTH009", "2026-10-27", "2026-10-31"), stay(*A)])
    config = rule()
    keep(store, config, "2026-11", "2026-11-01;50\n2026-11-05;50\n")
    assert shown(look(store, config)) == [
        ("2026-11-01", "ok", "HMSYNTH009"), ("2026-11-05", "ok", "HMSYNTH001")]

    keep(store, config, "2026-10", "2026-10-31;50\n")
    again, unchanged = look(store, config).rows
    assert again.status == "second cleaning" and again.remarks == (
        "the stay HMSYNTH009 already has the cleaning of 2026-10-31, on the statement of "
        "2026-10; a second cleaning has no expected fee",)
    assert unchanged.status == "ok"
    # Whichever month is looked at, each line has the same stay.
    assert shown(look(store, config, "2026-10")) == [("2026-10-31", "ok", "HMSYNTH009")]


def test_a_line_far_outside_its_month_is_still_matched(store: Store) -> None:
    """The lines read with a month reach 31 days past it; a statement may hold a line
    that lies later, and it is a row of that statement all the same."""
    store.upsert_reservations([stay(*A), stay("HMSYNTH007", "2027-01-05", "2027-01-09")])
    config = rule()
    keep(store, config, "2026-11", "2026-11-05;50\n2027-01-10;50\n")
    keep(store, config, "2027-01", "2027-01-09;50\n")
    assert shown(look(store, config)) == [
        ("2026-11-05", "ok", "HMSYNTH001"), ("2027-01-10", "second cleaning", "HMSYNTH007")]


def test_a_line_before_its_month_sees_the_lines_stored_before_it(store: Store) -> None:
    """A line of 20 October on the statement of November looks 62 days back from its own
    day, not from the first of the month: the stay it finds has its cleaning already."""
    store.upsert_reservations([stay("HMSYNTH008", "2026-08-20", "2026-08-25"), stay(*A)])
    config = rule()
    keep(store, config, "2026-08", "2026-08-25;50\n")
    keep(store, config, "2026-11", "2026-10-20;50\n2026-11-05;50\n")
    early, usual = look(store, config).rows
    assert shown(look(store, config)) == [
        ("2026-10-20", "second cleaning", "HMSYNTH008"), ("2026-11-05", "ok", "HMSYNTH001")]
    assert early.remarks == (
        "the stay HMSYNTH008 already has the cleaning of 2026-08-25, on the statement of "
        "2026-08; a second cleaning has no expected fee",)
    assert usual.remarks == ()


# ----------------------------------------------------------- whose number sets the fee


def test_with_arriving_the_next_guests_set_the_fee(store: Store) -> None:
    november(store)
    config = rule(counts="arriving")
    keep(store, config, "2026-11", "2026-11-05;70\n2026-11-16;50\n2026-11-30;50\n")
    turnover, gap, last = look(store, config).rows
    assert (turnover.stay.code, turnover.arriving.code) == ("HMSYNTH001", "HMSYNTH002")
    assert (turnover.status, turnover.guests, turnover.expected) == ("ok", 4, 70)
    assert (gap.status, gap.guests, gap.expected) == ("ok", 2, 50), "D comes next, with two"
    # Nobody is known to arrive after D: nothing can be expected, and the row says so.
    assert (last.status, last.stay.code, last.arriving) == ("not compared", "HMSYNTH004", None)
    assert (last.guests, last.expected, last.difference) == (None, None, None)
    assert last.remarks == ("no next arrival is known, so there is no expected fee",)


def test_infants_count_only_when_the_setting_says_so(store: Store) -> None:
    store.upsert_reservations([stay(*A, infants=1), stay(*B, infants=None)])
    keep(store, rule(), "2026-11", "2026-11-05;60\n2026-11-09;50\n")
    with_infant, without = look(store, rule()).rows
    assert (with_infant.status, with_infant.guests, with_infant.expected) == ("differs", 2, 50)
    assert with_infant.stay.infants == 1 and with_infant.difference == 10
    assert with_infant.remarks == (
        "60.00 is the fee for 3 guests; the booking has 2",
        "with its 1 infant(s) the booking has 3; infants = false under [cleaning] leaves "
        "them out")
    assert without.status == "ok"

    counted = look(store, rule(infants=True)).rows[0]
    assert (counted.status, counted.guests, counted.expected) == ("ok", 3, 60)
    assert counted.stay.guests == 3 and counted.stay.infants == 0


# ------------------------------------------------------------------------- statuses


def test_a_difference_is_reported_only_beyond_the_tolerance(store: Store) -> None:
    november(store)
    config = rule(tolerance=2)
    keep(store, config, "2026-11", "2026-11-05;52\n2026-11-09;67.99\n2026-11-16;62.01\n")
    within, below, above = look(store, config).rows
    assert (within.status, within.difference) == ("ok", 2)
    assert (below.status, below.difference) == ("differs", Decimal("-2.01"))
    assert (above.status, above.difference) == ("differs", Decimal("2.01"))
    assert [row.status for row in look(store, rule()).rows] == ["differs"] * 3


def test_a_number_of_guests_on_the_statement_that_is_not_the_bookings(store: Store) -> None:
    november(store)
    config = rule()
    keep(store, config, "2026-11",
         "2026-11-05;50;3\n2026-11-09;70;4\n2026-11-16;70;4\n2026-11-29;65;4\n")
    other_number, same, explained, unexplained = look(store, config).rows
    # The amount is as expected for the booking: only the numbers differ.
    assert (other_number.status, other_number.expected, other_number.difference) == (
        "guests differ", 50, 0)
    assert other_number.remarks == ("the statement says 3 guests, the booking 2",)
    assert same.status == "ok" and same.remarks == ()
    # The amount differs, and the number on the statement says why.
    assert (explained.status, explained.guests, explained.difference) == ("differs", 3, 10)
    assert explained.remarks == (
        "70.00 is the fee for 4 guests; the booking has 3",
        "the statement says 4 guests, the booking 3")
    assert unexplained.status == "differs"
    assert unexplained.remarks == ("the statement says 4 guests, the booking 2",)


def test_a_difference_that_is_the_fee_for_the_other_stay_says_so(store: Store) -> None:
    november(store)
    keep(store, rule(), "2026-11", "2026-11-05;70\n2026-11-09;50\n")
    charged_for_next, charged_for_last = look(store, rule()).rows
    assert charged_for_next.status == "differs" and charged_for_next.remarks == (
        "70.00 is the fee for 4 guests; the booking has 2",
        "the guests who arrive next are 4 (HMSYNTH002)")
    # 50 is the fee for nobody the row shows: C, who arrive next, are three.
    assert charged_for_last.status == "differs" and charged_for_last.remarks == (
        "50.00 is the fee for up to 2 guests; the booking has 4",)
    by_arrival = look(store, rule(counts="arriving")).rows
    assert by_arrival[0].status == "ok"
    assert by_arrival[1].remarks == ("50.00 is the fee for up to 2 guests; the booking has 3",)
    keep(store, rule(), "2026-11", "2026-11-05;50\n", replace=True)
    [row] = look(store, rule(counts="arriving")).rows
    assert row.status == "differs" and row.remarks == (
        "50.00 is the fee for up to 2 guests; the booking has 4",
        "the guests who left were 2 (HMSYNTH001)")


def test_a_booking_without_a_number_of_guests_is_not_compared(store: Store) -> None:
    store.upsert_reservations([stay(*A, adults=0)])
    config = rule()
    keep(store, config, "2026-11", "2026-11-05;50;2\n")
    [row] = look(store, config).rows
    assert (row.status, row.guests, row.expected, row.difference) == (
        "not compared", None, None, None)
    assert row.remarks == ("the booking HMSYNTH001 gives no number of guests, so there is no "
                           "expected fee",)


def test_the_statuses_in_their_order_of_precedence(store: Store) -> None:
    """What kind of cleaning it is comes before what it costs, and a difference in the
    amount before one in the number of guests."""
    november(store)
    config = rule()
    keep(store, config, "2026-11",
         "2026-11-01;99;9\n2026-11-05;50;2\n2026-11-16;60\n2026-11-17;99;9\n"
         "2026-11-22;99;9\n2026-11-09;99;9\n2026-11-29;50;9\n")
    assert [row.status for row in look(store, config).rows] == [
        "no stay", "ok", "ok", "second cleaning", "during a stay", "differs", "guests differ"]
    # Without a fee to compare with, another number on the statement is still pointed out.
    assert [row.status for row in look(store, Config()).rows] == [
        "no stay", "not compared", "not compared", "second cleaning", "during a stay",
        "guests differ", "guests differ"]
    assert cleaning.STATUSES == ("no stay", "during a stay", "second cleaning", "differs",
                                 "guests differ", "not compared", "ok")


# --------------------------------------------------------------- stays without a line


def test_stays_that_ended_in_the_month_and_have_no_line(store: Store) -> None:
    store.upsert_reservations([
        stay("HMSYNTH001", "2026-10-28", "2026-10-31"),            # ended the month before
        stay("HMSYNTH002", "2026-11-02", "2026-11-06", adults=4),  # has a line
        stay("HMSYNTH003", "2026-11-10", "2026-11-14", adults=3),
        stay("HMSYNTH004", "2026-11-25", "2026-11-27"),
        stay("HMSYNTH005", "2026-11-27", "2026-11-28", adults=0),
        stay("HMSYNTH006", "2026-11-28", "2026-11-30", adults=5),
        stay("HMSYNTH007", "2026-11-30", "2026-12-02"),            # ends the month after
        stay("HMSYNTH008", "2026-11-14", "2026-11-17",
             status=ReservationStatus.cancelled),
    ])
    config = rule()
    keep(store, config, "2026-11", "2026-11-06;70\n")
    result = look(store, config)
    last_days = ("it ended in the last days of the month: its cleaning may be on the next "
                 "statement",)
    assert [(item.stay.code, item.stay.arrival.day, item.stay.departure.day, item.guests,
             item.expected, item.remarks) for item in result.missing] == [
        ("HMSYNTH003", 10, 14, 3, 60, ()),
        ("HMSYNTH004", 25, 27, 2, 50, ()),               # the fourth day from the end
        ("HMSYNTH005", 27, 28, None, None, last_days),   # no number, so no fee
        ("HMSYNTH006", 28, 30, 5, 80, last_days),
    ]
    assert result.missing[0].arriving.code == "HMSYNTH004"
    assert result.totals.stays == 5 and result.totals.lines == 1


def test_a_stay_that_has_not_ended_yet_is_not_missing(store: Store) -> None:
    november(store)
    config = rule()
    keep(store, config, "2026-11", "2026-11-05;50\n")
    early = cleaning.check(store, config, "2026-11", today=date(2026, 11, 14))
    assert [item.stay.code for item in early.missing] == ["HMSYNTH002"]
    assert early.totals.stays == 2
    # On the day the guests leave their stay has ended: its cleaning is due.
    that_day = cleaning.check(store, config, "2026-11", today=date(2026, 11, 15))
    assert [item.stay.code for item in that_day.missing] == ["HMSYNTH002", "HMSYNTH003"]
    assert that_day.totals.stays == 3
    assert [item.stay.code for item in look(store, config).missing] == [
        "HMSYNTH002", "HMSYNTH003", "HMSYNTH004"]


def test_the_remark_for_the_last_days_is_not_made_once_the_next_statement_is_stored(
        store: Store) -> None:
    november(store)
    store.upsert_reservations([stay("HMSYNTH005", "2026-12-06", "2026-12-10")])
    config = rule()
    keep(store, config, "2026-11", "2026-11-05;50\n2026-11-09;70\n2026-11-15;60\n")
    keep(store, config, "2026-12", "2026-12-10;50\n")
    [left_out] = look(store, config).missing
    assert left_out.stay.code == "HMSYNTH004" and left_out.remarks == (
        "the statement of 2026-12 is stored and has no line for it either",)


def test_with_arriving_a_stay_without_a_line_gets_the_fee_of_the_next_guests(
        store: Store) -> None:
    november(store)
    config = rule(counts="arriving")
    keep(store, config, "2026-11", "2026-11-05;70\n")
    after_b, after_c, after_d = look(store, config).missing
    assert (after_b.stay.code, after_b.arriving.code, after_b.guests, after_b.expected) == (
        "HMSYNTH002", "HMSYNTH003", 3, 60)
    assert (after_c.guests, after_c.expected) == (2, 50)
    assert (after_d.arriving, after_d.guests, after_d.expected) == (None, None, None)
    assert after_d.remarks[0] == "no next arrival is known"


# ---------------------------------------------------------------------------- totals


def test_the_totals_and_the_statements_own_total(store: Store) -> None:
    november(store)
    config = rule()
    keep(store, config, "2026-11",
         "2026-11-05;50\n2026-11-09;75\n2026-11-22;30\ntotal;155\n")
    result = look(store, config)
    assert result.totals == cleaning.Totals(
        lines=3, stays=4, charged=Decimal("155"), compared=2, charged_compared=Decimal("125"),
        expected=Decimal("120"), difference=Decimal("5"), stated_total=Decimal("155"),
        adds_up=True, more=1, charged_more=Decimal("5"), less=0, charged_less=Decimal("0"),
        other_guests=0, without_fee=(("during a stay", 1),), missing=2,
        missing_expected=Decimal("110"), missing_with_fee=2, lines_elsewhere=0,
        stays_elsewhere=0)
    assert cleaning.summary(result) == [
        "3 line(s) charge 155.00 EUR; 4 stay(s) ended in 2026-11.",
        "The 2 line(s) with an expected fee charge 125.00 EUR, where 120.00 EUR were "
        "expected: 1 line(s) differ, 1 charges 5.00 EUR more; in all, 5.00 EUR more than "
        "expected.",
        "1 line(s), 30.00 EUR in all, have no expected fee: 1 during a stay.",
        "2 stay(s) that ended in 2026-11 have no line, so their cleaning is not on this "
        "statement: 110.00 EUR were expected for them.",
        "The lines add up to the statement's own total of 155.00 EUR.",
    ]


def test_lines_that_do_not_add_up_to_the_statements_own_total(store: Store) -> None:
    november(store)
    config = rule()
    keep(store, config, "2026-11", "2026-11-05;50\n2026-11-09;60\nTotal;180\n")
    result = look(store, config)
    assert result.totals.adds_up is False and result.totals.difference == -10
    assert cleaning.summary(result)[1:] == [
        "The 2 line(s) with an expected fee charge 110.00 EUR, where 120.00 EUR were "
        "expected: 1 line(s) differ, 1 charges 10.00 EUR less; in all, 10.00 EUR less than "
        "expected.",
        "2 stay(s) that ended in 2026-11 have no line, so their cleaning is not on this "
        "statement: 110.00 EUR were expected for them.",
        "The lines add up to 110.00 EUR, but the statement's own total is 180.00 EUR: a line "
        "may have been lost or misread.",
    ]
    keep(store, config, "2026-11", "2026-11-05;50\n2026-11-09;70\n", replace=True)
    result = look(store, config)
    assert result.totals.adds_up is None and result.totals.stated_total is None
    assert cleaning.summary(result)[1:] == [
        "The 2 line(s) with an expected fee charge 120.00 EUR, where 120.00 EUR were "
        "expected: no difference.",
        "2 stay(s) that ended in 2026-11 have no line, so their cleaning is not on this "
        "statement: 110.00 EUR were expected for them."]


def test_two_lines_that_cancel_are_two_lines_that_differ(store: Store) -> None:
    """10 more on one line and 10 less on another add up to what was expected. Said as
    "no difference", it read as an all-clear."""
    november(store)
    config = rule()
    keep(store, config, "2026-11",
         "2026-11-05;60\n2026-11-09;60\n2026-11-15;60;4\n2026-11-16;20\n2026-11-29;50\n")
    result = look(store, config)
    assert [row.status for row in result.rows] == [
        "differs", "differs", "guests differ", "second cleaning", "ok"]
    totals = result.totals
    assert (totals.difference, totals.more, totals.charged_more, totals.less,
            totals.charged_less, totals.other_guests) == (0, 1, 10, 1, 10, 1)
    said = cleaning.summary(result)
    assert said == [
        "5 line(s) charge 250.00 EUR; 4 stay(s) ended in 2026-11.",
        "The 4 line(s) with an expected fee charge 230.00 EUR, where 230.00 EUR were "
        "expected: 2 line(s) differ, 1 charges 10.00 EUR more and 1 charges 10.00 EUR less; "
        "in all, no difference.",
        "1 line(s) give another number of guests than the booking has.",
        "1 line(s), 20.00 EUR in all, have no expected fee: 1 second cleaning.",
    ]
    assert not any(sentence.endswith(": no difference.") for sentence in said)
    # The same sums stand in the file, each in a row of its own.
    rows = [row.split(",") for row in cleaning.check_csv(result).splitlines()]
    assert rows[0].index("expected") == 11
    total, compared = (next(row for row in rows if row[0] == name)
                       for name in ("total", "compared"))
    assert (total[1], total[11], total[12]) == ("250.00", "", "")
    assert (compared[1], compared[11], compared[12]) == ("230.00", "230.00", "0.00")


def test_a_difference_within_the_tolerance_is_said_as_that(store: Store) -> None:
    november(store)
    config = rule(tolerance="1")
    keep(store, config, "2026-11", "2026-11-05;50.50\n2026-11-09;70\n")
    assert cleaning.summary(look(store, config))[1] == (
        "The 2 line(s) with an expected fee charge 120.50 EUR, where 120.00 EUR were "
        "expected: 0.50 EUR more than expected, every line within the tolerance.")


def test_lines_and_stays_of_the_neighbouring_month_are_counted_in_words(store: Store) -> None:
    """"2 line(s) ...; 1 stay(s) ended" without a word looked like a line too many."""
    store.upsert_reservations([
        stay("HMSYNTH001", "2026-10-28", "2026-10-31"),
        stay("HMSYNTH002", "2026-11-10", "2026-11-14"),
        stay("HMSYNTH003", "2026-11-27", "2026-11-30")])
    config = rule()
    keep(store, config, "2026-11", "2026-11-01;50\n2026-11-14;50\n")
    keep(store, config, "2026-12", "2026-12-01;50\n")
    said = cleaning.summary(look(store, config))
    assert said[:3] == [
        "2 line(s) charge 100.00 EUR; 2 stay(s) ended in 2026-11.",
        "1 of the line(s) clean after a stay that ended in another month.",
        "1 of the stay(s) have their line on the statement of another month."]
    assert not look(store, config).missing
    december = cleaning.summary(look(store, config, "2026-12"))
    assert december[:2] == [
        "1 line(s) charge 50.00 EUR; 0 stay(s) ended in 2026-12.",
        "1 of the line(s) clean after a stay that ended in another month."]


def test_the_file_holds_the_statements_own_total_and_the_notes(store: Store) -> None:
    november(store)
    config = rule(counts="arriving")
    keep(store, config, "2026-11", "2026-11-05;50\n2026-11-09;70\ntotal;180\n")
    result = look(store, config)
    assert result.notes, "the hint about counts"
    rows = cleaning.check_csv(result).splitlines()
    assert ("statement's own total,180.00,,,,,,,,,,,-60.00,,,,the lines do not add up to "
            "it: a line may have been lost or misread") in rows
    said = [row for row in rows if row.startswith("note,")]
    assert len(said) == len(cleaning.summary(result)) + len(result.notes)
    assert any('With counts = ""departing"" under [cleaning]' in row for row in said)
    # With counts = "arriving" both numbers stand in the row: the stay's own guests, and
    # the number that sets the fee.
    header = rows[0].split(",")
    first = dict(zip(header, rows[1].split(",")[:len(header)], strict=True))
    assert (first["stay"], first["guests"], first["guests counted"], first["next guests"]) == (
        "HMSYNTH001", "2", "4", "4")
    keep(store, config, "2026-11", "2026-11-05;50\n2026-11-09;70\ntotal;120\n", replace=True)
    assert ("statement's own total,120.00,,,,,,,,,,,0.00,,,,the lines add up to it"
            ) in cleaning.check_csv(look(store, config)).splitlines()


def test_one_booking_read_through_two_backends_is_one_stay(store: Store) -> None:
    """Without a platform code the two rows share nothing but their days."""
    first = make_reservation("5", None, arrival=date(2026, 11, 1), departure=date(2026, 11, 5),
                             adults=2, backend="beds24")
    second = make_reservation("88", None, arrival=date(2026, 11, 1),
                              departure=date(2026, 11, 5), adults=2, backend="smoobu")
    store.upsert_reservations([first, second, stay(*C, adults=3)])
    config = rule()
    keep(store, config, "2026-11", "2026-11-05;50\n2026-11-15;60\n")
    result = look(store, config)
    assert result.totals.stays == 2 and result.missing == ()
    assert [row.status for row in result.rows] == ["ok", "ok"]
    assert result.notes == (
        "The stays beds24:5 and smoobu:88 have the same arrival and departure and were "
        "counted as one booking that was read through two backends.",)
    # Two bookings that each have a code are two bookings, whatever their days.
    store.upsert_reservations([stay("HMSYNTH007", "2026-11-12", "2026-11-15")])
    assert look(store, config).totals.stays == 3


def test_a_month_without_a_statement_names_the_import_and_the_stored_months(
        store: Store) -> None:
    config = rule()
    with pytest.raises(RentalkitError) as caught:
        look(store, config)
    assert str(caught.value) == (
        "no cleaning statement is stored for 2026-11. Import one with `rentalkit cleaning "
        "import FILE --month 2026-11`, or on the Cleaning page. No statement is stored yet.")
    keep(store, config, "2026-09", "2026-09-05;50\n")
    keep(store, config, "2026-10", "2026-10-05;50\n")
    with pytest.raises(RentalkitError, match=r"on the Cleaning page\. Stored: 2026-09, 2026-10\."):
        look(store, config)
    with pytest.raises(RentalkitError, match="'11/2026' is not a month written as YYYY-MM"):
        look(store, config, "11/2026")


# --------------------------------------------------------------------- without a rule


def five_stays_of_two(store: Store) -> None:
    store.upsert_reservations([
        stay(f"HMSYNTH00{n}", f"2026-11-{4 * n - 3:02d}", f"2026-11-{4 * n:02d}")
        for n in range(1, 6)] + [stay("HMSYNTH010", "2026-11-24", "2026-11-28", adults=4)])


def test_without_a_rule_a_line_is_compared_with_the_fee_charged_most_often(
        store: Store) -> None:
    five_stays_of_two(store)
    config = Config()
    keep(store, config, "2026-11",
         "2026-11-04;50\n2026-11-08;50\n2026-11-12;55\n2026-11-28;80\n")
    result = look(store, config)
    assert not result.has_rule
    assert [(row.status, row.guests, row.expected, row.difference) for row in result.rows] == [
        ("ok", 2, 50, 0), ("ok", 2, 50, 0), ("differs", 2, 50, 5),
        ("not compared", 4, None, None)]
    assert result.rows[0].remarks == ("compared with the fee charged most often for 2 guests",)
    assert result.rows[3].remarks == (
        "no fee to compare with: that takes three stored lines for 4 guests, and one fee "
        "charged more often than any other",)
    assert result.notes == (
        "No fee is set, so each line is compared with the fee charged most often for the "
        "same number of guests in the stored statements. To compare with what was agreed, "
        "write it under [cleaning] in the config file, for example base = 50 and "
        "per_extra_guest = 10.",)
    assert result.rule.startswith("No fee is set. Write what was agreed under [cleaning]")
    assert result.missing[0].expected is None, "no rule, no fee for a stay without a line"


def test_without_a_rule_two_lines_are_not_enough_and_a_tie_is_no_usual_fee(
        store: Store) -> None:
    five_stays_of_two(store)
    config = Config()
    keep(store, config, "2026-11", "2026-11-04;50\n2026-11-08;55\n")
    assert [row.status for row in look(store, config).rows] == ["not compared"] * 2
    keep(store, config, "2026-11",
         "2026-11-04;50\n2026-11-08;55\n2026-11-12;50\n2026-11-16;55\n", replace=True)
    assert [row.status for row in look(store, config).rows] == ["not compared"] * 4


def test_without_a_rule_the_lines_of_every_stored_statement_count(store: Store) -> None:
    five_stays_of_two(store)
    store.upsert_reservations([stay("HMSYNTH011", "2026-06-01", "2026-06-05"),
                               stay("HMSYNTH012", "2026-06-10", "2026-06-15")])
    config = Config()
    keep(store, config, "2026-06", "2026-06-05;50\n2026-06-15;50\n2026-06-16;50\n")
    keep(store, config, "2026-11", "2026-11-04;65\n")
    [row] = look(store, config).rows
    # Two lines of June after a stay of two guests, and this one: the second cleaning of
    # June is not a fee for a number of guests.
    assert (row.status, row.expected, row.difference) == ("differs", 50, 15)


# -------------------------------------------------------------------- written as CSV


def test_the_check_as_csv(store: Store) -> None:
    november(store)
    config = rule()
    keep(store, config, "2026-11",
         "2026-11-05;40+10;;=1+1\n2026-11-09;60;3;two beds only\n2026-11-22;30\n")
    text = cleaning.check_csv(look(store, config))
    assert text.splitlines() == [
        "day,amount,parts,guests on the statement,note,status,stay,arrival,departure,guests,"
        "guests counted,expected,difference,next stay,next arrival,next guests,remarks",
        "2026-11-05,50.00,40+10,,'=1+1,ok,HMSYNTH001,2026-11-01,2026-11-05,2,2,50.00,0.00,"
        "HMSYNTH002,2026-11-05,4,",
        "2026-11-09,60.00,,3,two beds only,differs,HMSYNTH002,2026-11-05,2026-11-09,4,4,70.00,"
        '-10.00,HMSYNTH003,2026-11-12,3,"60.00 is the fee for 3 guests; the booking has 4; '
        "the statement says 3 guests, the booking 4; the guests who arrive next are 3 "
        '(HMSYNTH003)"',
        "2026-11-22,30.00,,,,during a stay,HMSYNTH004,2026-11-20,2026-11-29,2,,,,,,,falls "
        "inside the stay HMSYNTH004 (2026-11-20 to 2026-11-29); a cleaning during a stay has "
        "no expected fee",
        ",,,,,no line,HMSYNTH003,2026-11-12,2026-11-15,3,3,60.00,,HMSYNTH004,2026-11-20,2,",
        ",,,,,no line,HMSYNTH004,2026-11-20,2026-11-29,2,2,50.00,,,,,it ended in the last "
        "days of the month: its cleaning may be on the next statement",
        "total,140.00,,,,,,,,,,,,,,,all 3 line(s); 4 stay(s) ended in 2026-11",
        "compared,110.00,,,,,,,,,,120.00,-10.00,,,,the 2 line(s) with an expected fee",
        "note,,,,,,,,,,,,,,,,3 line(s) charge 140.00 EUR; 4 stay(s) ended in 2026-11.",
        'note,,,,,,,,,,,,,,,,"The 2 line(s) with an expected fee charge 110.00 EUR, where '
        "120.00 EUR were expected: 1 line(s) differ, 1 charges 10.00 EUR less; in all, 10.00 "
        'EUR less than expected."',
        'note,,,,,,,,,,,,,,,,"1 line(s), 30.00 EUR in all, have no expected fee: 1 during a '
        'stay."',
        'note,,,,,,,,,,,,,,,,"2 stay(s) that ended in 2026-11 have no line, so their cleaning '
        'is not on this statement: 110.00 EUR were expected for them."',
    ]
    for line in text.splitlines():
        for cell in line.split(","):
            assert not cell.startswith(("=", "+", "@")), cell
            assert not cell.startswith("-") or cell.lstrip("-").replace(".", "").isdigit(), cell


# ------------------------------------------------------------------ the rule in words


def test_the_rule_in_words() -> None:
    assert cleaning.rule_in_words(rule()) == (
        "One cleaning costs 50.00 EUR for up to 2 guests, and 10.00 EUR more for each guest "
        "beyond them. The number that counts is that of the guests who left: adults and "
        "children; infants are not counted.")
    tiers = Config(currency="CHF", cleaning={
        "by_guests": {1: 40, 2: 50, 4: 60}, "per_extra_guest": 15, "counts": "arriving",
        "infants": True, "tolerance": "0.5"})
    assert cleaning.rule_in_words(tiers) == (
        "One cleaning costs 40.00 CHF for up to 1 guest, 50.00 CHF for up to 2 guests, 60.00 "
        "CHF for up to 4 guests; 15.00 CHF more for each guest beyond 4. The number that "
        "counts is that of the next guests to arrive: adults and children, and infants. A "
        "difference of up to 0.50 CHF is not reported.")
    assert cleaning.rule_in_words(Config(cleaning={"base": 45, "included_guests": 1})) == (
        "One cleaning costs 45.00 EUR for up to 1 guest, and the same for more. The number "
        "that counts is that of the guests who left: adults and children; infants are not "
        "counted.")
    assert "60.00 EUR for up to 4 guests; the same for more than 4." in cleaning.rule_in_words(
        Config(cleaning={"by_guests": {4: 60}}))
    assert cleaning.rule_in_words(Config()) == (
        "No fee is set. Write what was agreed under [cleaning] in the config file, for "
        'example base = 50 and per_extra_guest = 10 (README, "Cleaning statement").')
    # A fixed part and an amount for every guest.
    assert cleaning.rule_in_words(Config(cleaning={
        "base": 60, "included_guests": 0, "per_extra_guest": 15})) == (
        "One cleaning costs 60.00 plus 15.00 for each guest, in EUR. The number that counts "
        "is that of the guests who left: adults and children; infants are not counted.")
    assert cleaning.rule_in_words(Config(cleaning={"base": 60, "included_guests": 0})).startswith(
        "One cleaning costs 60.00 EUR, whatever the number of guests. The number that")
    assert cleaning.fees(rule(), up_to=4) == [(1, 50), (2, 50), (3, 60), (4, 70)]
    assert cleaning.fees(Config(), up_to=2) == [(1, None), (2, None)]


# ------------------------------------------ what a differing amount would fit, and why


def test_an_amount_that_is_the_fee_for_another_number_of_guests_says_so(store: Store) -> None:
    november(store)
    config = Config(cleaning={"base": 50, "included_guests": 0, "per_extra_guest": 15})
    # C are three: 95. The statement charges for four, then the fixed part alone.
    keep(store, config, "2026-11", "2026-11-16;50+60\n2026-11-05;50\n2026-11-09;111\n")
    for_four, fixed_part, fits_nothing = look(store, config).rows
    assert (for_four.status, for_four.expected, for_four.difference) == ("differs", 95, 15)
    assert for_four.remarks == ("110.00 is the fee for 4 guests; the booking has 3",)
    assert fixed_part.remarks == ("50.00 is the fee for 0 guests; the booking has 2",)
    assert fits_nothing.status == "differs" and fits_nothing.remarks == ()


def test_a_fee_that_several_numbers_of_guests_have_names_them_all(store: Store) -> None:
    november(store)
    tiers = Config(cleaning={"by_guests": {2: 50, 4: 60}})
    keep(store, tiers, "2026-11", "2026-11-05;60\n2026-11-09;50\n")
    low, high = look(store, tiers).rows
    assert low.remarks[0] == "60.00 is the fee for 3 guests or more; the booking has 2"
    assert high.remarks[0] == "50.00 is the fee for up to 2 guests; the booking has 4"
    stepped = Config(cleaning={"by_guests": {2: 50, 4: 60}, "per_extra_guest": 10})
    assert look(store, stepped).rows[0].remarks[0] == (
        "60.00 is the fee for 3 to 4 guests; the booking has 2")
    odd = Config(cleaning={"by_guests": {1: 60, 2: 50, 3: 60, 4: 70}})
    assert look(store, odd).rows[0].remarks[0] == (
        "60.00 is the fee for 0, 1 or 3 guests; the booking has 2")


def test_without_a_rule_the_fee_charged_most_often_for_another_number_is_named(
        store: Store) -> None:
    five_stays_of_two(store)
    store.upsert_reservations([
        stay(f"HMSYNTH02{n}", f"2026-10-{4 * n - 3:02d}", f"2026-10-{4 * n:02d}", adults=4)
        for n in range(1, 4)])
    config = Config()
    keep(store, config, "2026-10", "2026-10-04;80\n2026-10-08;80\n2026-10-12;80\n")
    keep(store, config, "2026-11", "2026-11-04;50\n2026-11-08;50\n2026-11-12;80\n")
    assert look(store, config).rows[2].remarks == (
        "compared with the fee charged most often for 2 guests",
        "80.00 is the fee charged most often for 4 guests; the booking has 2")


def test_the_check_says_when_the_other_number_of_guests_would_fit_more_lines(
        store: Store) -> None:
    november(store)
    # What the next guests are: B four, C three, D two.
    text = "2026-11-05;70\n2026-11-09;60\n2026-11-16;50\n2026-11-22;30\n"
    config = rule()
    keep(store, config, "2026-11", text)
    result = look(store, config)
    assert [row.status for row in result.rows] == ["differs"] * 3 + ["during a stay"]
    assert result.notes == (
        'With counts = "arriving" under [cleaning] in the config file, 3 of the 4 line(s) of '
        "this statement would be as expected, not 0: the cleaner may count the guests who "
        "arrive next. The setting was not changed.",)
    assert config.cleaning.counts == "departing", "it never switches by itself"

    arriving = look(store, rule(counts="arriving"))
    assert [row.status for row in arriving.rows] == ["ok"] * 3 + ["during a stay"]
    assert arriving.notes == ()
    # The other way round, and only when it would fit more lines than now.
    keep(store, config, "2026-11", "2026-11-05;50\n2026-11-09;70\n2026-11-16;55\n",
         replace=True)
    assert look(store, rule(counts="arriving")).notes == (
        'With counts = "departing" under [cleaning] in the config file, 2 of the 3 line(s) of '
        "this statement would be as expected, not 0: the cleaner may count the guests who "
        "left. The setting was not changed.",)
    assert look(store, config).notes == ()
    keep(store, config, "2026-11", "2026-11-05;55\n2026-11-16;55\n", replace=True)
    assert look(store, config).notes == (), "neither setting fits a line"
    # A line without a fee to compare with is no line that differs: nothing is said, though
    # the guests who left would give it one.
    keep(store, config, "2026-11", "2026-11-29;50\n", replace=True)
    waiting = look(store, rule(counts="arriving"))
    assert [row.status for row in waiting.rows] == ["not compared"] and waiting.notes == ()
    assert [row.status for row in look(store, config).rows] == ["ok"]


def test_without_a_rule_the_other_number_of_guests_is_tried_with_its_own_usual_fees(
        store: Store) -> None:
    """The fee charged most often belongs to a number of guests: with the other number
    it is counted again, or the lines before three guests would have no fee to fit."""
    store.upsert_reservations([
        stay("HMSYNTH001", "2026-11-01", "2026-11-04"),
        stay("HMSYNTH002", "2026-11-04", "2026-11-08"),
        stay("HMSYNTH003", "2026-11-08", "2026-11-11"),
        stay("HMSYNTH004", "2026-11-11", "2026-11-15"),
        stay("HMSYNTH005", "2026-11-15", "2026-11-19", adults=3),
        stay("HMSYNTH006", "2026-11-19", "2026-11-23", adults=3),
        stay("HMSYNTH007", "2026-11-23", "2026-11-27", adults=3)])
    # 75 before two guests arrive, 90 before three.
    text = ("2026-11-04;75\n2026-11-08;75\n2026-11-11;75\n2026-11-15;90\n2026-11-19;90\n"
            "2026-11-23;90\n")
    departing = Config()
    keep(store, departing, "2026-11", text)
    result = look(store, departing)
    assert [(row.status, row.guests, row.expected) for row in result.rows] == [
        ("ok", 2, 75), ("ok", 2, 75), ("ok", 2, 75), ("differs", 2, 75),
        ("not compared", 3, None), ("not compared", 3, None)]
    no_rule, hint = result.notes
    assert no_rule.startswith("No fee is set, so each line is compared with the fee charged")
    assert hint == (
        'With counts = "arriving" under [cleaning] in the config file, 6 of the 6 line(s) of '
        "this statement would be as expected, not 3: the cleaner may count the guests who "
        "arrive next. The setting was not changed.")

    arriving = look(store, Config(cleaning={"counts": "arriving"}))
    assert [(row.status, row.guests, row.expected) for row in arriving.rows] == [
        ("ok", 2, 75)] * 3 + [("ok", 3, 90)] * 3
    assert arriving.notes == (no_rule,)


def test_a_statement_written_as_sums_is_checked_against_a_fee_for_every_guest(
        store: Store) -> None:
    """The shape of a sheet: a day without a year, a fixed part plus a part for the guests,
    and under the lines the total with its result."""
    store.upsert_reservations([
        stay("HMSYNTH001", "2026-10-30", "2026-11-03", adults=1),
        stay("HMSYNTH002", "2026-11-04", "2026-11-08"),
        stay("HMSYNTH003", "2026-11-10", "2026-11-14", adults=2)])
    config = Config(cleaning={"base": 60, "included_guests": 0, "per_extra_guest": 15})
    draft = cleaning.parse_statement(
        "3/11 - 60+15\n8/11 - 60+30\n14/11 - 60+15\n---------\n180+60 = 240 €\n",
        month=None, day_first=True, today=TODAY)
    cleaning.save_statement(store, config, draft, source="typed")
    result = look(store, config)
    assert [(row.line.parts, row.status, row.expected) for row in result.rows] == [
        ("60+15", "ok", 75), ("60+30", "ok", 90), ("60+15", "differs", 90)]
    assert result.rows[2].remarks == ("75.00 is the fee for 1 guest; the booking has 2",)
    assert result.totals.adds_up is True and result.totals.stated_total == 240
    assert cleaning.check_csv(result).splitlines()[1].startswith("2026-11-03,75.00,60+15,,,ok,")
    assert cleaning.statement_csv(store.cleaning_statement("2026-11").lines,
                                  Decimal("240")) == (
        "date,amount,guests,note\n2026-11-03,60+15,,\n2026-11-08,60+30,,\n"
        "2026-11-14,60+15,,\ntotal,240.00,,\n")
