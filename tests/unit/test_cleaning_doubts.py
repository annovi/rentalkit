"""What the reader of a statement must not take: a number that could be another one, a
date that could be another day, a month that is not the statement's. Each of these was
once read without a word, and the amount or the match that came out was wrong."""

from __future__ import annotations

import contextlib
import time
from datetime import date
from decimal import Decimal

import pytest

from rentalkit.errors import RentalkitError
from rentalkit.models import CleaningLine
from rentalkit.services import cleaning
from rentalkit.services.cleaning import StatementError, parse_statement, read_statement

TODAY = date(2026, 12, 3)
NOV3 = date(2026, 11, 3)
EITHER_SIDE = "a number stands on either side of"
NOT_A_NUMBER = "is not a number: a letter stands among its digits, or a sum breaks off"


def read(text: str, *, month: str | None = "2026-11", today: date = TODAY,
         currency: str = "EUR") -> cleaning.Draft:
    return parse_statement(text, month=month, day_first=True, today=today, currency=currency)


def refused(text: str, **options) -> str:
    with pytest.raises(RentalkitError) as caught:
        read(text, **options)
    return str(caught.value)


def one(text: str, **options) -> CleaningLine:
    [line] = read(text, **options).lines
    return line


def recognised(text: str, *, month: str | None = "2026-11") -> tuple[cleaning.Draft, list[str]]:
    """The text as a recogniser would have found it in a picture: what is proposed, and
    what is listed as not understood."""
    draft, issues = cleaning._read_lines(
        text, asked=cleaning.month_window(month) if month else None, day_first=True,
        today=TODAY, typed=False, unit=cleaning._unit("EUR"))
    return draft, [issue.message for issue in issues]


def shape(line: CleaningLine) -> tuple[str, str | None, int | None, str]:
    return str(line.amount), line.parts, line.guests, line.note


# ------------------------------------------------ the fee, the guests, and their word


@pytest.mark.parametrize("written", [
    "22/11 50 pers 2", "22/11 45 pax 3", "22/11 50 ospiti 1", "22/11 2 guests 50",
])
def test_a_number_on_either_side_of_the_guests_word_is_never_guessed(written: str) -> None:
    """Read as "50 guests, and 2 is charged", a fee of 50 became a fee of 2."""
    assert f'line 1: {EITHER_SIDE} "{written.split()[2]}"' in refused(written)
    draft, unread = recognised(written)
    assert draft.lines == () and len(unread) == 1 and EITHER_SIDE in unread[0]


@pytest.mark.parametrize(("written", "amount", "parts", "guests"), [
    ("17/11 - 60 + 15 pax 2", "75", "60+15", 2),            # the 15 is charged
    ("17/11 60+ 15 ospiti 6", "75", "60+15", 6),
    ("17/11 - 60 + 10 pers 3", "70", "60+10", 3),
    ("17/11 € 60,50 + 15 guests: 3", "75.50", "60.50+15", 3),
    ("17/11 50 guests: 2", "50", None, 2),                  # the colon says whose it is
    ("17/11 50 € pers 2", "50", None, 2),                   # so does the currency
    ("17/11 50.00 pers 2", "50.00", None, 2),
    ("17/11 2 Personen 50,-", "50", None, 2),
    ("17/11 - 47.05 EUR - pers. 6", "47.05", None, 6),      # a dot after the word
    ("17/11 - 60 - pers.: 2", "60", None, 2),
    ("17/11 - 60 - 2 pers.", "60", None, 2),
    ("17/11 51 pers 2", "51", None, 2),                     # 51 is no number of guests
])
def test_what_says_which_number_are_the_guests(written, amount, parts, guests) -> None:
    line = one(written)
    assert shape(line) == (amount, parts, guests, ""), written
    draft, unread = recognised(written)
    assert [shape(found) for found in draft.lines] == [(amount, parts, guests, "")]
    assert unread == [] and draft.notices == ()


@pytest.mark.parametrize(("written", "amount", "parts", "guests"), [
    ("17/11 60 € 3 pers", "60", None, 3),
    ("17/11 60€ 3 pers", "60", None, 3),
    ("17/11 60 EUR 3 guests", "60", None, 3),
    ("17/11 60+15 € 2 pers", "75", "60+15", 2),
])
def test_a_currency_after_the_amount_does_not_take_the_guests_away(
        written, amount, parts, guests) -> None:
    """The sign belongs to the amount before it. Taken as standing before the guests, it
    left "3 pers" in the note, and the number the statement gives was not compared."""
    assert shape(one(written)) == (amount, parts, guests, ""), written
    draft, unread = recognised(written)
    assert [shape(found) for found in draft.lines] == [(amount, parts, guests, "")]
    assert unread == [] and draft.notices == ()


def test_a_currency_before_a_number_and_nothing_before_it_makes_it_the_amount() -> None:
    assert shape(one("17/11 € 3 pers")) == ("3", None, None, "pers")
    assert EITHER_SIDE in refused("17/11 60 € 3 pers 2")


def test_a_multiplication_before_the_guests_is_not_worked_out_and_not_dropped() -> None:
    said = refused("3/11 20 x 3 pers")
    assert 'line 1: "20 x 3 pers" may be a multiplication: write the amount' in said
    assert one("3/11 60 2x pers").guests == 2, "a number and x before the word: the guests"


# ------------------------------------------------------- digits, and what touches them


@pytest.mark.parametrize("written", ["6O", "1OO", "60+1S", "60+l5", "6o+15", "l20", "60+"])
def test_a_letter_among_the_digits_of_a_sheet_line_is_never_dropped(written: str) -> None:
    """A letter O for a zero is the commonest slip of a recogniser: "6O" is not six."""
    said = refused(f"3/11 - {written}")
    assert f'line 1: gives a date ("3/11") and no amount that can be read: "{written}" ' \
           f"{NOT_A_NUMBER}" in said
    draft, unread = recognised(f"3/11 - {written}\n8/11 - 60")
    assert [str(line.amount) for line in draft.lines] == ["60"]
    assert len(unread) == 1 and f'"{written}" {NOT_A_NUMBER}' in unread[0]


def test_a_damaged_number_is_not_passed_over_for_the_next_one() -> None:
    """In "6O 2" the 2 is not what was charged."""
    assert f'"6O" {NOT_A_NUMBER}' in refused("3/11 - 6O 2")
    draft, unread = recognised("3/11 - 6O 2")
    assert draft.lines == () and len(unread) == 1


@pytest.mark.parametrize("cell", [
    "6O", "1OO", "l20", "ab60cd", "x60", "circa 60", "60 per 2 guests", "60x2", "50½", "½",
    "60 00", "60 2", "6 0", "60, 2", "50 . 00", "60+1S",
])
def test_a_cell_is_an_amount_or_it_is_refused(cell: str) -> None:
    said = refused(f"3/11;{cell}")
    assert f'line 1: "{cell}" is not an amount' in said


@pytest.mark.parametrize(("cell", "amount"), [
    ("50", "50"), ("50,00", "50.00"), ("€ 50.00", "50.00"), ("50 EUR", "50"), ("EUR 50", "50"),
    ("50eur", "50"), ("50 euro", "50"), ("50 €.", "50"), ("50,-", "50"), ("US$ 50", "50"),
    ("1.050,00", "1050.00"), ("1 050,00", "1050.00"), ("1 050", "1050"), ("12 345 678", "12345678"),
    ("50 zł", "50"), ("50 Kč", "50"), ("CHF 50.-", "50"),
])
def test_what_stands_around_an_amount_and_is_no_part_of_it(cell: str, amount: str) -> None:
    assert str(one(f"3/11;{cell}").amount) == amount, cell


def test_the_code_of_the_configured_currency_may_stand_next_to_an_amount() -> None:
    assert one("3/11;50 XTS", currency="XTS").amount == 50
    assert one("3/11 - 60+15 XTS", currency="xts").parts == "60+15"
    assert '"50 XTS" is not an amount' in refused("3/11;50 XTS")


# ---------------------------------------------------------------- three decimals


def test_three_digits_after_one_sign_are_thousands_and_the_owner_is_told() -> None:
    draft = read("3/11;30.500\n8/11;60\n")
    assert [str(line.amount) for line in draft.lines] == ["30500", "60"]
    assert draft.notices == (
        "In the line(s) of 2026-11-03 a point or comma stands before exactly three digits "
        "and was read as the separator of thousands: the first of them is 30500.00. If a "
        "smaller amount is meant, write it with two decimals, like 30.50.",)
    assert read("3/11 - 1.050 €\n").notices[0].startswith("In the line(s) of 2026-11-03 a point")
    # Nothing to doubt: both signs, or more groups, or two decimals.
    assert read("3/11;1.050,00\n8/11;1.050.000\n14/11;30.50\n").notices == ()


@pytest.mark.parametrize("code", ["KWD", "bhd", "TND"])
def test_in_a_currency_with_three_decimals_they_are_decimals(code: str) -> None:
    draft = read("3/11;30.500\n8/11;25,000\n14/11;1.050,500\n", currency=code)
    assert [str(line.amount) for line in draft.lines] == ["30.500", "25.000", "1050.500"]
    assert draft.notices == ()
    assert str(one("3/11 - 25.000 + 5.500", currency=code).amount) == "30.500"


@pytest.mark.parametrize("amount", ["1.050", "321.601", "0.001", "30.500", "999.999"])
def test_what_is_written_out_is_read_back_as_the_same_amount(amount: str) -> None:
    """`cleaning show` writes "1.050" with a fourth decimal: as it stands it would come
    back as one thousand and fifty."""
    line = CleaningLine(day=NOV3, amount=Decimal(amount))
    for currency in ("EUR", "KWD"):
        text = cleaning.statement_csv([line], Decimal(amount))
        back = read(text, currency=currency)
        assert (back.lines[0].amount, back.stated_total) == (Decimal(amount), Decimal(amount))
        assert back.notices == (), text
    part, kept = cleaning.read_sum("60+1.0500")
    assert (part, kept) == (Decimal("61.0500"), "60+1.0500")
    with_parts = CleaningLine(day=NOV3, amount=part, parts=kept)
    assert read(cleaning.statement_csv([with_parts])).lines[0] == with_parts


# ------------------------------------------------------------- sums and their results


def test_a_sum_whose_part_looks_like_a_day_is_the_total_not_a_cleaning() -> None:
    """"120+17.11 = 137.11" under the lines: read as a cleaning on 17 November, it was
    a line with the amount of the whole statement."""
    for text in ("9/11 47,05\n4/11 90\n\n120+17.11 = 137.11 €\n",
                 "9/11 47,05\n4/11 90\n17.11+120 = 137.11\n"):
        draft = read(text)
        assert [str(line.amount) for line in draft.lines] == ["47.05", "90"], text
        assert draft.stated_total == Decimal("137.11")
        proposal, unread = recognised(text)
        assert len(proposal.lines) == 2 and proposal.stated_total == Decimal("137.11")
        assert unread == []
    assert read("9/11 60\n4/11 60\n120+3.11\n").stated_total == Decimal("123.11")
    assert read("9/11 60\n4/11 60\n120+12.5 = 132.5\n").stated_total == Decimal("132.5")


def test_a_sum_with_a_result_it_does_not_add_up_to() -> None:
    assert refused("3/11 - 60+15 = 80") == (
        "1 line(s) of the statement cannot be read, so nothing was taken:\n"
        "  line 1: writes the sum 60+15 with the result 80.00, which it does not add up "
        "to: write the amount that is charged")
    draft, unread = recognised("3/11 - 60+15 = 80\n8/11 - 60+30 = 90")
    assert [shape(line) for line in draft.lines] == [("80", None, None, ""),
                                                     ("90", "60+30", None, "")]
    assert unread == [] and draft.notices == (
        "In the line(s) of 2026-11-03 a sum is written with a result that it does not add "
        "up to: the result was taken.",)
    # The same in the row of the total: the result counts, and the owner is told.
    draft = read("3/11 - 60\n8/11 - 75\n60+75 = 140\n")
    assert draft.stated_total == Decimal("140") and draft.notices == (
        "The statement's own total is written as 60+75 = 140.00, and 60+75 is another "
        "amount: the result was taken.",)


@pytest.mark.parametrize("written", ["60€+15€", "60 € + 15 €", "60 + 15 €", "€60 + €15",
                                     "60 EUR + 15 EUR", "60eur+15eur"])
def test_the_currency_may_stand_with_every_part_of_a_sum(written: str) -> None:
    assert shape(one(f"3/11 - {written}")) == ("75", "60+15", None, "")
    draft, unread = recognised(f"3/11 - {written}")
    assert [shape(line) for line in draft.lines] == [("75", "60+15", None, "")]
    assert draft.notices == () and unread == []


# ------------------------------------------------------- the statement's own total


@pytest.mark.parametrize(("row", "total"), [
    ("Total 120 (2 cleanings)", "120"), ("Totale 11/2026: 120", "120"),
    ("total 30/11: 120", "120"), ("Tot. 120 €", "120"), ("tot 120", "120"),
    ("Gesamtbetrag 120", "120"), ("TOTAL: 60+60 = 120", "120"), ("Total 2026-11 120,00", "120.00"),
])
def test_what_stands_in_the_row_of_the_total_and_is_not_the_total(row: str, total: str) -> None:
    draft = read(f"3/11 - 60\n8/11 - 60\n{row}\n")
    assert len(draft.lines) == 2 and str(draft.stated_total) == total
    proposal, unread = recognised(f"3/11 - 60\n8/11 - 60\n{row}\n")
    assert str(proposal.stated_total) == total and unread == []


def test_a_total_row_with_more_than_one_number_is_not_guessed() -> None:
    said = refused("3/11 - 60\n8/11 - 60\nTotal 2 cleanings 120\n")
    assert ("line 3: holds more than one number that could be the total: write the total "
            "alone after its word, like Total 240") in said
    # Between cells: a count under the guests column is not the total.
    assert "line 4: the row of the total gives no amount" in refused(
        "date;amount;guests\n3/11;50;2\n8/11;60;4\nTotal;;6\n")
    assert read("date;amount;guests\n3/11;50;2\n8/11;60;4\nTotal;110;6\n").stated_total == 110
    assert read("3/11;60\n8/11;60\nTotal 120 (2 cleanings)\n").stated_total == 120


def test_a_note_that_begins_like_a_total_word_is_a_note() -> None:
    assert shape(one("Summer clean 3/11 60")) == ("60", None, None, "Summer clean")
    said = refused("3/11;60\nSommerputz;60\n")
    assert 'line 2: "Sommerputz" is not a date' in said
    said = refused("3/11;60\nsummer clean;60;\n")
    assert 'line 2: "summer clean" is not a date' in said


# --------------------------------------------------------------- columns of a header


@pytest.mark.parametrize(("header", "used"), [
    ("date,fee,extra,total", "total"), ("Date,Base Fee,Guest Fee,Total", "Total"),
    ("Data;Importo base;Extra;Totale", "Totale"), ("Datum;Preis;Zuschlag;Summe", "Summe"),
])
def test_of_several_amount_columns_the_one_called_the_total_is_charged(header, used) -> None:
    mark = ";" if ";" in header else ","
    draft = read(f"{header}\n" + mark.join(("3/11", "60", "15", "75")) + "\n"
                 + mark.join(("8/11", "60", "30", "90")) + "\n")
    assert [line.amount for line in draft.lines] == [75, 90]
    assert draft.notices[0] == f'The amount of each line was taken from the column "{used}".'
    assert draft.notices[1].startswith("Not used: the columns ")


@pytest.mark.parametrize("header", [
    "date;price per guest;amount", "date;costo;extra;importo", "Date;Amount;Fee",
    "date;total;gesamt",
])
def test_amount_columns_that_nothing_tells_apart_are_refused(header: str) -> None:
    said = refused(f"{header}\n3/11;15;75;90\n")
    assert "line 1: the header names more than one column for the amount (" in said
    assert 'Call that column "total", or take the others out of the text' in said


# ----------------------------------------------------- a decimal comma between commas


def test_a_whole_amount_before_a_number_of_one_or_two_digits_is_pointed_out() -> None:
    """In a text whose cells are separated by commas, "62,50" is 62 and then 50."""
    draft = read("03/11/2026,62,50\n07/11/2026,80,5\n")
    assert [(line.amount, line.guests) for line in draft.lines] == [(62, 50), (80, 5)]
    assert draft.notices == (
        "In the line(s) of 2026-11-03 a whole amount is followed by ten guests or more (62 "
        "and 50). If that is one amount written with a decimal comma (62,50), separate the "
        "columns with a semicolon and import the lines again.",)
    draft = read("date,amount,note\n3/11,65,50\n8/11,60,00\n14/11,70,late\n")
    assert draft.notices == (
        "In the line(s) of 2026-11-03, 2026-11-08 a whole amount is followed by a note of "
        "one or two digits (65 and 50). If that is one amount written with a decimal comma "
        "(65,50), separate the columns with a semicolon and import the lines again.",)
    # Between semicolons a comma is a decimal sign and nothing else.
    assert read("03/11/2026;62;12\n").notices == ()


# --------------------------------------------------------------- dates and the month


def test_dates_without_a_year_take_one_year_and_never_a_day_after_today() -> None:
    """Read on 3 December: "2/12" is of this year and "7/12" of the last. They are lines
    of one statement, so they take one year, the one most of them have."""
    draft = read("2/12 - 60\n7/12 - 80\n14/12 - 60\n", month=None)
    assert [line.day for line in draft.lines] == [
        date(2025, 12, 2), date(2025, 12, 7), date(2025, 12, 14)]
    assert draft.month == "2025-12" and draft.notices == (
        "The dates give no year. They were read as days around 2025-12: the latest such "
        "days that are not after today, more than 300 days ago. If the statement is of a "
        "later month, give that month: --month YYYY-MM on the command line, the field "
        "Month on the page.",)
    # With the month it is said once and for all.
    given = read("2/12 - 60\n7/12 - 80\n14/12 - 60\n", month="2026-12")
    assert [line.day.year for line in given.lines] == [2026] * 3 and given.notices == ()
    # A statement of last month needs no word.
    assert read("3/11 - 60\n8/11 - 60\n", month=None).notices == ()


def test_a_date_without_a_year_that_is_too_far_is_not_blamed_on_the_order() -> None:
    said = refused("20/11;50\n29/11;60\n", month=None, today=date(2026, 11, 28))
    assert ('line 2: "29/11" read day first is 2025-11-29, more than 45 days from the month '
            "of the statement (2026-11). The date gives no year and was read as the latest "
            "such day that is not after today: if another year is meant, write the year in "
            "the date or give the month of the statement (--month YYYY-MM on the command "
            "line, the field Month on the page)") in said
    assert "day_first" not in said
    # The other order is asked about when it would put the day near the month.
    said = refused("03/11/2026;50\n07/11/2026;50\n11/03/2026;50\n", month=None)
    assert "was it written month first? Then set day_first = false" in said
    # And never for a date that no order makes a day near the month.
    said = refused("26/11/03;50\n")
    assert "day_first" not in said and "check the date, or the month it is given for" in said


def test_lines_are_not_stored_under_a_month_none_of_them_falls_in() -> None:
    october = "2026-10-03;50\n2026-10-08;60\n2026-10-14;50\n2026-10-28;50\n"
    assert refused(october, month="2026-11") == (
        "none of the 4 line(s) falls in 2026-11, the month given (4 of 2026-10), so nothing "
        "was taken. Give the month the lines belong to, or leave the month out: it is then "
        "the one most of the lines fall in")
    assert read(october, month=None).month == "2026-10"
    # Most of them in another month: taken, as the month given asks, and pointed out.
    draft = read(october + "2026-11-01;50\n", month="2026-11")
    assert draft.month == "2026-11" and draft.notices == (
        "Only 1 of the 5 line(s) falls in 2026-11, the month given (4 of 2026-10). If the "
        "lines belong to another month, give that month instead.",)
    # A reading that is looked over first is told the same, and refuses nothing.
    proposal, issues = read_statement(october, month="2026-11", day_first=True, today=TODAY)
    assert len(proposal.lines) == 4 and issues == []
    assert proposal.notices[0].startswith("None of the 4 line(s) fall in 2026-11")


# ------------------------------------------------------------ titles and separators


def test_a_title_above_the_lines_is_left_out_and_named() -> None:
    draft = read("Cleaning November\n\n3/11 - 60\n10/11 - 60\ntot 120\n")
    assert len(draft.lines) == 2 and draft.stated_total == 120
    assert draft.notices == ('Left out, because it holds no number: "Cleaning November".',)
    draft = read("Summer house\nAda Example\ndate;amount\n3/11;60\n")
    assert draft.notices == (
        'Left out, because they hold no number: "Summer house", "Ada Example".',)
    # The numbers of the lines are those of the text as it was given.
    with pytest.raises(StatementError) as caught:
        read("Cleaning November\n3/11 - 60\nsee you\n")
    assert [(issue.line, issue.message) for issue in caught.value.issues] == [
        (3, cleaning.NO_DATE)]
    assert cleaning.NO_DATE.endswith("if it is a title or a remark, take the line out")


def test_a_first_row_of_cells_that_names_no_column_is_not_taken_for_a_title() -> None:
    """Left out as a title, the rows under it would be read in an order nobody gave:
    here the guests as the amount."""
    said = refused("quando;persone;quanto\n3/11;2;60\n")
    assert "line 1: is taken as the header, because its first cell is not a date" in said
    assert said.endswith("If the line is a title, take it out")
    assert "names no column for the amount" in refused("date;base;extra\n3/11;60;15\n")
    assert "the row of the total gives no amount" in refused("Total\n3/11 - 60\n")


def test_the_separator_is_the_mark_that_makes_a_row_of_the_first_line() -> None:
    line = one("3/11,50,2,late; key left\n")
    assert shape(line) == ("50", None, 2, "late; key left")
    draft = read("date,amount,note\n3/11,50,towels | oven\n8/11,60,late; key left\n")
    assert [line.note for line in draft.lines] == ["towels | oven", "late; key left"]
    assert one("3/11;50;2;a, b\n").note == "a, b", "and the first mark still wins a tie"


# ------------------------------------------------------------- the time a text takes


def test_a_line_longer_than_a_line_of_a_statement_is_refused_before_it_is_read() -> None:
    long = "3/11 " + "1 " * 400
    assert len(long) > cleaning.MAX_LINE_LENGTH
    assert "line 2: is longer than 500 characters: a line is a date, an amount and a few " \
           "words" in refused(f"3/11 - 60\n{long}\n")
    draft, unread = recognised(f"3/11 - 60\n{long}\n")
    assert len(draft.lines) == 1 and len(unread) == 1


@pytest.mark.parametrize("text", [
    "3/11 " + "1 " * 99_500,                       # one line of 199 kB
    "3/11 " * 39_000,                              # dates and nothing else
    "\n".join("3/11 " + "1 " * 240 for _ in range(200)),   # every line as long as it may be
    "3/11 60 " + "pers " * 38_000,
    "3/11;" + "1 " * 99_000,                       # one cell of 198 kB
    "\n".join("3/11;" + "1+" * 490 for _ in range(200)),
    "Total " + "1 " * 240 + "\n" + "\n".join("3/11 60 pers " * 35 for _ in range(199)),
])
def test_a_text_inside_the_limits_is_answered_at_once(text: str) -> None:
    """The work once grew with the square of the length of a line: 199 kB took minutes."""
    assert len(text.encode()) <= cleaning.MAX_TEXT_BYTES
    began = time.perf_counter()
    for month in ("2026-11", None):
        with contextlib.suppress(RentalkitError):
            read_statement(text, month=month, day_first=True, today=TODAY)
        with contextlib.suppress(RentalkitError):
            cleaning._read_answer(text, month=month, day_first=True, today=TODAY)
    assert time.perf_counter() - began < 20, "seconds, on a machine that is busy"
