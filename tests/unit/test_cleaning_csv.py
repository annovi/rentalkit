"""Reading the lines of a cleaner's statement from CSV text: every way a statement is
written that the reader understands, and every refusal."""

from __future__ import annotations

import os
import stat
from datetime import date
from decimal import Decimal

import pytest

from rentalkit.errors import RentalkitError
from rentalkit.models import CleaningLine
from rentalkit.services import cleaning
from rentalkit.services.cleaning import StatementError, parse_statement

TODAY = date(2026, 12, 3)
NOV3 = date(2026, 11, 3)
# The words a statement may use, written out: a test that took them from the code would
# not notice one that went missing there.
DATE_WORDS = ("date", "day", "data", "giorno", "datum", "tag", "fecha", "jour")
AMOUNT_WORDS = ("amount", "fee", "price", "cost", "total", "importo", "prezzo", "costo",
                "tariffa", "betrag", "preis", "montant", "prix", "importe", "precio", "eur",
                "euro")
GUEST_WORDS = ("guests", "people", "persons", "pax", "ospiti", "persone", "gäste", "gaeste",
               "personen", "personnes", "personas")
NOTE_WORDS = ("note", "notes", "comment", "description", "descrizione", "nota", "bemerkung",
              "remarque")
TOTAL_WORDS = ("total", "totale", "sum", "summe", "gesamt", "somme", "suma")
# Next to a number in a line that is not split into cells.
GUEST_WORDS_IN_A_LINE = ("guests", "people", "pers", "pax", "ospiti", "persone", "gäste",
                         "personen", "personnes", "personas")


def read(text: str, *, month: str | None = "2026-11", day_first: bool = True,
         today: date = TODAY) -> cleaning.Draft:
    return parse_statement(text, month=month, day_first=day_first, today=today)


def refused(text: str, **options) -> str:
    with pytest.raises(RentalkitError) as caught:
        read(text, **options)
    return str(caught.value)


def one(text: str, **options) -> CleaningLine:
    [line] = read(text, **options).lines
    return line


# ------------------------------------------------------------- separators and header


@pytest.mark.parametrize("mark", [",", ";", "\t", "|"])
def test_the_four_separators(mark: str) -> None:
    text = "\n".join(mark.join(cells) for cells in (
        ("date", "amount", "guests", "note"),
        ("2026-11-03", "50.00", "2", "late checkout"),
        ("2026-11-07", "60", "", ""),
    ))
    draft = read(text)
    assert draft.lines == (
        CleaningLine(day=NOV3, amount=Decimal("50.00"), guests=2, note="late checkout"),
        CleaningLine(day=date(2026, 11, 7), amount=Decimal("60")),
    )
    assert draft.month == "2026-11" and draft.stated_total is None and draft.notices == ()
    assert draft.total == Decimal("110.00")


def test_the_separator_is_found_from_the_first_line_that_holds_something() -> None:
    """A semicolon wins over the comma, which is also the decimal sign of the amounts."""
    draft = read("\n  \n03/11/2026;50,00;2\n07/11/2026;60,50;4\n")
    assert [(line.amount, line.guests) for line in draft.lines] == [
        (Decimal("50.00"), 2), (Decimal("60.50"), 4)]


def test_a_cell_in_quotation_marks_may_hold_the_separator() -> None:
    line = one('date,amount,note\n2026-11-03,50,"towels, and the oven"\n')
    assert line.note == "towels, and the oven"


@pytest.mark.parametrize(("kind", "words"), [
    ("date", DATE_WORDS), ("amount", AMOUNT_WORDS), ("guests", GUEST_WORDS),
    ("note", NOTE_WORDS),
])
def test_every_word_a_header_may_use_for_a_column(kind: str, words: tuple[str, ...]) -> None:
    for word in words:
        names = {"date": "date", "amount": "amount", "guests": "guests", "note": "note"}
        names[kind] = word.upper()  # found whatever the case
        header = ";".join(names[name] for name in ("note", "guests", "amount", "date"))
        line = one(f"{header}\nx;3;50;03/11/2026\n")
        assert (line.day, line.amount, line.guests, line.note) == (NOV3, 50, 3, "x"), word


def test_a_header_cell_may_say_more_than_the_word() -> None:
    draft = read("Cleaning date;Amount (EUR);Number of guests;Notes\n03/11/2026;50;2;x\n")
    assert draft.lines == (CleaningLine(day=NOV3, amount=Decimal("50"), guests=2, note="x"),)
    assert one("Day;Total guests;€\n03/11/2026;4;55\n") == CleaningLine(
        day=NOV3, amount=Decimal("55"), guests=4)


def test_columns_that_are_not_used_are_named() -> None:
    draft = read("Date;Hours;Amount;Paid;Rooms\n03/11/2026;3;50;yes;7\n")
    assert draft.lines[0].amount == 50
    assert draft.notices == ('Not used: the columns "Hours", "Paid", "Rooms".',)
    assert read("date,amount,who\n2026-11-03,50,me\n").notices == ('Not used: the column "who".',)


def test_without_a_header_the_columns_are_date_amount_guests_note() -> None:
    draft = read("03/11/2026;50;2;late checkout\n07/11/2026;60\n")
    assert draft.lines == (
        CleaningLine(day=NOV3, amount=Decimal("50"), guests=2, note="late checkout"),
        CleaningLine(day=date(2026, 11, 7), amount=Decimal("60")),
    )
    # A note that holds the separator was split by it: it is put together again.
    assert one("03/11/2026,50,2,towels, and the oven\n").note == "towels, and the oven"
    assert one("03/11/2026 | 50 | 2 | towels | oven\n").note == "towels | oven"


def test_a_first_line_that_is_neither_a_line_nor_a_header_is_refused() -> None:
    said = refused("when;what\n03/11/2026;50\n")
    assert "line 1: is taken as the header, because its first cell is not a date" in said
    assert "no column for the date and no column for the amount" in said
    assert "no column for the amount." in refused("date;hours\n03/11/2026;3\n")


# ------------------------------------------------------------------------------ dates


@pytest.mark.parametrize("written", [
    "2026-11-03", "03/11/2026", "03.11.2026", "03-11-2026", "03/11/26", "03.11.26", "03-11-26",
    "3/11/2026", "3.11.26", "03/11", "03.11", "3/11", "3.11.",
])
def test_the_ways_a_date_is_written(written: str) -> None:
    assert one(f"{written};50\n").day == NOV3


def test_a_date_without_a_year_takes_the_year_nearest_to_the_month() -> None:
    december = read("30/11;50\n15.12;50\n02/01;50\n", month="2026-12")
    assert [line.day for line in december.lines] == [
        date(2026, 11, 30), date(2026, 12, 15), date(2027, 1, 2)]
    january = read("28.12;50\n05.01;50\n", month="2027-01")
    assert [line.day for line in january.lines] == [date(2026, 12, 28), date(2027, 1, 5)]


def test_without_a_month_dates_without_a_year_around_new_year_are_the_last_ones_past() -> None:
    draft = read("28/12;50\n30/12;50\n02/01;50\n", month=None, today=date(2027, 1, 3))
    assert [line.day for line in draft.lines] == [
        date(2026, 12, 28), date(2026, 12, 30), date(2027, 1, 2)]
    assert draft.month == "2026-12"


def test_month_first_is_a_setting_for_slashes_and_dashes_only() -> None:
    for written in ("11/03/2026", "11-03-2026", "11/03/26", "11/03"):
        assert one(f"{written};50\n", day_first=False).day == NOV3, written
    assert one("03.11.2026;50\n", day_first=False).day == NOV3, "with dots the day is first"
    assert one("2026-11-03;50\n", day_first=False).day == NOV3


def test_a_date_far_from_the_month_asks_whether_it_was_written_the_other_way_round() -> None:
    said = refused("11/03/2026;50\n")
    assert ('line 1: "11/03/2026" read day first is 2026-03-11, more than 45 days from the '
            "month of the statement (2026-11): was it written month first? Then set "
            "day_first = false under [cleaning] in the config file") in said
    said = refused("03/11/2026;50\n", day_first=False)
    assert ('"03/11/2026" read month first is 2026-03-11' in said
            and "was it written day first? Then set day_first = true under [cleaning]" in said)
    # A form that the setting does not touch is not asked about it.
    said = refused("2026-03-11;50\n")
    assert "more than 45 days from the month of the statement (2026-11)" in said
    assert "day_first" not in said and "check the date, or the month" in said


def test_a_few_days_outside_the_month_are_fine_and_forty_six_are_not() -> None:
    draft = read("2026-09-17;50\n2026-10-30;50\n2026-11-15;50\n2026-12-02;50\n2027-01-14;50\n")
    assert len(draft.lines) == 5
    assert "line 1:" in refused("2026-09-16;50\n")
    assert "line 1:" in refused("2027-01-15;50\n")


@pytest.mark.parametrize(("written", "said"), [
    ("31/02/2026", '"31/02/2026" is not a date'),
    ("13/13/2026", '"13/13/2026" is not a date'),
    ("November 3", '"November 3" is not a date: write it like 2026-11-03, 03/11/2026 or '
                   "03.11.2026"),
    ("03/11/2026 10:00", "is not a date"),
    ("", "the date is missing"),
])
def test_what_is_not_a_date(written: str, said: str) -> None:
    assert said in refused(f"date;amount\n{written};50\n")


def test_a_date_that_only_works_the_other_way_round_names_the_setting() -> None:
    said = refused("11/13/2026;50\n")
    assert ('"11/13/2026" is not a date when read day first; if the statement writes the '
            "month first, set day_first = false under [cleaning] in the config file") in said
    said = refused("13/11/2026;50\n", day_first=False)
    assert "when read month first" in said and "set day_first = true under [cleaning]" in said
    assert "day_first" not in refused("13.13.2026;50\n")


# ---------------------------------------------------------------------------- amounts


@pytest.mark.parametrize(("written", "amount"), [
    ("50", "50"), ("50,00", "50.00"), ("50.00", "50.00"), ("50,5", "50.5"), ("0,50", "0.50"),
    ("€ 50,00", "50.00"), ("50 €", "50"), ("50€", "50"), ("EUR 50", "50"), ("50 EUR", "50"),
    ("50,00 euro", "50.00"), ("$50.00", "50.00"), ("CHF 50.00", "50.00"), ("Fr. 50", "50"),
    ("50,-", "50"), ("50.--", "50"), ("+50", "50"),
    ("1.050,00", "1050.00"), ("1,050.00", "1050.00"), ("1 050,00", "1050.00"),
    ("1'050.00", "1050.00"), ("1.050", "1050"), ("12.345.678,90", "12345678.90"),
    ("1,234,567", "1234567"), ("0.500", "0.500"),
])
def test_the_ways_an_amount_is_written(written: str, amount: str) -> None:
    line = one(f"date;amount\n03/11/2026;{written}\n")
    assert line.amount == Decimal(amount) and str(line.amount) == amount


@pytest.mark.parametrize("written", ["-50", "(50)", "50-", "−50,00", "- 50 EUR"])
def test_a_negative_amount_is_refused(written: str) -> None:
    assert f'line 2: the amount "{written}" is negative' in refused(
        f"date;amount\n03/11/2026;{written}\n")


@pytest.mark.parametrize(("written", "said"), [
    ("fifty", '"fifty" is not an amount'), ("", "the amount is missing"),
    ("12,34,56", "is not an amount"), ("1.2.3", "is not an amount"),
    ("50,123456", "is not an amount"), ("1234567890", "is not an amount"),
    ("2x50", "is not an amount"), ("1.05,0.5", "is not an amount"),
])
def test_what_is_not_an_amount(written: str, said: str) -> None:
    told = refused(f"date;amount\n03/11/2026;{written}\n")
    assert "\n  line 2: " in told and told.endswith(said)


# ----------------------------------------------------------------------------- guests


def test_the_number_of_guests_is_empty_or_a_whole_number_up_to_fifty() -> None:
    draft = read("03/11;50;\n04/11;50;0\n05/11;50;2\n06/11;50;50\n")
    assert [line.guests for line in draft.lines] == [None, 0, 2, 50]
    for written in ("51", "-1", "2.5", "two", "2 adults"):
        assert (f'line 1: "{written}" is not a number of guests (a whole number from 0 to 50)'
                in refused(f"03/11;50;{written}\n")), written


# -------------------------------------------------------------------------- the total


@pytest.mark.parametrize("word", TOTAL_WORDS)
def test_a_row_that_begins_with_a_word_for_a_total_gives_the_total(word: str) -> None:
    draft = read(f"date;amount;guests;note\n03/11/2026;50;2;\n{word.title()};110,00;;\n")
    assert len(draft.lines) == 1 and draft.stated_total == Decimal("110.00")
    # And in lines that are not split into cells, above the lines as well as under them.
    for sheet in (f"3/11 50\n8/11 60\n{word.title()} 110,00\n",
                  f"{word.upper()}: 110,00\n3/11 50\n8/11 60\n"):
        draft = read(sheet)
        assert len(draft.lines) == 2 and draft.stated_total == Decimal("110.00"), sheet
    # After such a word an amount that could be a day (the 12th of October) is the total.
    assert read(f"3/11 5,05\n8/11 7,05\n{word} 12.10\n").stated_total == Decimal("12.10")


@pytest.mark.parametrize("row", [
    "Total;;;110", "TOTALE: 110,00", "Gesamtbetrag;110 EUR", ";;Total;110", "Total November;110",
    "Total 110",
])
def test_where_the_amount_of_the_total_may_stand(row: str) -> None:
    assert read(f"03/11/2026;50;2;x\n{row}\n").stated_total == 110


def test_a_total_above_the_lines_makes_no_sheet_of_a_csv_text() -> None:
    """ "Total: 110,00" above the lines of a sheet is read, its comma being a decimal
    sign. The first row of a CSV text is a header or a line, and stays that."""
    assert read("Total: 110,00 €\n3/11 50\n8/11 60\n").stated_total == Decimal("110.00")
    for text in ("total,110.00,,\n2026-11-03,50.00,,\n2026-11-08,60.00,,\n",
                 "Total 110,00, see below\n3/11 50\n8/11 60\n"):
        assert "line 1: is taken as the header, because its first cell is not a date" in (
            refused(text)), text


def test_a_row_with_a_date_is_a_line_whatever_its_note_begins_with() -> None:
    draft = read("note;date;amount\nTotal clean of the oven;03/11/2026;50\n")
    assert draft.stated_total is None and draft.lines[0].note == "Total clean of the oven"


def test_a_total_without_an_amount_and_a_second_total_are_refused() -> None:
    assert "line 2: the row of the total gives no amount" in refused("03/11;50\nTotal\n")
    assert "line 2: the row of the total gives no amount" in refused("03/11;50\nTotal;soon\n")
    assert ("line 3: a second row with a total: a statement gives one"
            in refused("03/11;50\nTotal;50\nSum;50\n"))


# ----------------------------------------------------------------------- rows at large


def test_empty_rows_are_skipped() -> None:
    draft = read("date;amount\n\n03/11/2026;50\n;;;\n   \n07/11/2026;60\n\n")
    assert [line.amount for line in draft.lines] == [50, 60]


def test_a_row_with_more_cells_than_the_header_says_so() -> None:
    said = refused("date,amount,guests\n03/11/2026,50,00,2\n")
    assert ("line 2: has 4 cells where the header has 3; if amounts are written with a decimal "
            "comma, separate the columns with a semicolon") in said
    said = refused("date;amount\n03/11/2026;50;x\n")
    assert "line 2: has 3 cells where the header has 2" in said and "semicolon" not in said
    # Cells that hold nothing are not counted: a spreadsheet writes them after every row.
    assert one("date;amount\n03/11/2026;50;;;\n").amount == 50


def test_cents_that_stand_where_the_guests_should_are_caught() -> None:
    """Without a header nothing says how many cells a row has: "50,00" between commas
    is the amount 50 and "00" guests."""
    said = refused("03/11/2026,50,00\n")
    assert ('line 1: the number of guests reads "00": if amounts are written with a decimal '
            "comma, separate the columns with a semicolon") in said
    assert one("03/11/2026;50;02\n").guests == 2, "between semicolons it is a number"
    doubt = read("03/11/2026,65,50\n07/11/2026,65,50\n").notices
    assert doubt == (
        "In the line(s) of 2026-11-03, 2026-11-07 a whole amount is followed by ten guests "
        "or more (65 and 50). If that is one amount written with a decimal comma (65,50), "
        "separate the columns with a semicolon and import the lines again.",)
    assert read("03/11/2026;65;12\n").notices == ()


def test_every_row_that_cannot_be_read_is_reported_and_nothing_is_taken() -> None:
    text = "date;amount;guests\n03/11/2026;50;2\nsoon;50;2\n04/11/2026;;2\n05/11/2026;50;99\n"
    with pytest.raises(StatementError) as caught:
        read(text)
    assert [issue.line for issue in caught.value.issues] == [3, 4, 5]
    said = str(caught.value)
    assert said.startswith("3 line(s) of the statement cannot be read, so nothing was taken:")
    assert 'line 3: "soon" is not a date' in said
    assert "line 4: the amount is missing" in said
    assert 'line 5: "99" is not a number of guests' in said
    # One row with two things wrong is one entry that names both.
    assert ('line 2: "soon" is not a date: write it like 2026-11-03, 03/11/2026 or '
            '03.11.2026; "much" is not an amount') in refused("date;amount\nsoon;much\n")


def test_of_many_unreadable_rows_the_first_ten_are_shown_and_the_rest_counted() -> None:
    text = "date;amount\n" + "".join(f"0{n}/11/2026;x\n" for n in range(1, 10)) * 2
    with pytest.raises(StatementError) as caught:
        read(text)
    said = str(caught.value)
    assert len(caught.value.issues) == 18 and said.startswith("18 line(s)")
    assert said.count("\n  line ") == 10 and said.endswith("\n  and 8 more")


def test_the_lenient_reading_gives_the_lines_and_the_rows_it_could_not_read() -> None:
    draft, issues = cleaning.read_statement(
        "03/11/2026;50\nsoon;50\n07/11/2026;60\n", month="2026-11", day_first=True, today=TODAY)
    assert [line.amount for line in draft.lines] == [50, 60]
    assert [str(issue) for issue in issues] == [
        'line 2: "soon" is not a date: write it like 2026-11-03, 03/11/2026 or 03.11.2026']


def test_a_quotation_mark_that_is_not_closed_loses_no_line_without_a_word() -> None:
    said = refused('03/11/2026;50;2;"late\n07/11/2026;60;2;x\n')
    assert "line 1: cannot be split into cells: a quotation mark" in said
    assert one('03/11/2026;50;2;the 2" pipe\n').note == 'the 2" pipe'


# ----------------------------------------------------------------------------- limits


def test_a_text_of_more_than_200_kb_is_refused() -> None:
    assert "the text is larger than 200 kB" in refused("03/11/2026;50;2;" + "x" * 200_000)


def test_two_hundred_lines_are_taken_and_one_more_is_refused() -> None:
    rows = [f"2026-11-{1 + n % 30:02d};50\n" for n in range(201)]
    assert len(read("date;amount\n" + "".join(rows[:200]) + "total;10000\n").lines) == 200
    assert "more than 200 lines" in refused("date;amount\n" + "".join(rows))
    assert "more than 200 lines" in refused("".join(rows) * 2)


def test_a_long_note_is_cut_and_the_owner_is_told() -> None:
    draft = read(f"03/11/2026;50;2;{'n' * 200}\n04/11/2026;50;2;{'n' * 201}\n")
    assert [len(line.note) for line in draft.lines] == [200, 200]
    assert draft.notices == ("1 note(s) were longer than 200 characters and were cut.",)


def test_what_cannot_be_seen_is_removed() -> None:
    """A bell, an escape sequence, the direction marks a chat program puts around a date
    and the byte order mark a spreadsheet writes first."""
    text = "﻿date;amount;note\n‎03/11/2026‎;50​,00;\x1b[31mred\x07 ‮gnp\n"
    line = one(text)
    assert (line.day, line.amount, line.note) == (NOV3, Decimal("50.00"), "[31mred gnp")


def test_a_text_without_a_line_is_refused() -> None:
    for text in ("", "  \n\n", ";;;\n"):
        assert "the text holds no line" in refused(text)
    assert "the text holds no line of a statement" in refused("date;amount\n")
    assert "the text holds no line of a statement" in refused("date;amount\ntotal;50\n")


# -------------------------------------------------------------------------- the month


def test_the_month_is_the_one_given_or_the_one_most_lines_fall_in() -> None:
    text = "2026-10-30;50\n2026-11-03;50\n2026-11-07;50\n2026-12-01;50\n"
    assert read(text, month=None).month == "2026-11"
    assert read(text, month="2026-10").month == "2026-10"
    assert read(text, month=" 2026-12 ").month == "2026-12"
    # As many lines in two months: the later one.
    assert read("2026-10-30;50\n2026-11-03;50\n", month=None).month == "2026-11"
    assert "'2026-13' is not a month written as YYYY-MM" in refused(text, month="2026-13")
    assert "is not a month written as YYYY-MM" in refused(text, month="November")


def test_lines_far_from_the_month_most_lines_fall_in_are_refused() -> None:
    said = refused("03/11/2026;50\n07/11/2026;50\n11/03/2026;50\n", month=None)
    assert 'line 3: "11/03/2026" read day first is 2026-03-11' in said


def test_a_month_that_has_not_begun_is_pointed_out_when_none_was_given() -> None:
    draft = read("05/12/27;50\n12/12/27;50\n", month=None, today=date(2027, 8, 1))
    assert draft.month == "2027-12"
    assert draft.notices == (
        "The lines were taken as the statement of 2027-12, a month that has not begun. If "
        "they belong to another year, write the year in the dates or give the month.",)
    assert read("05/12;50\n", month="2026-12", today=date(2027, 8, 1)).notices == ()


def test_without_a_month_a_date_without_a_year_is_the_latest_that_is_not_after_today() -> None:
    said = refused("3/11;50\n8/11;50\n14/11;50\n20/12;50\n29.02;50\n", month=None)
    assert 'line 4: "20/12" read day first is 2025-12-20, more than 45 days from the month ' \
           "of the statement (2026-11)" in said
    assert 'line 5: "29.02" is more than 45 days from the month of the statement' in said
    # Today itself is not after today; the day after it is last year's.
    assert one("3/12;50", month=None).day == date(2026, 12, 3)
    assert one("4/12;50", month=None).day == date(2025, 12, 4)
    assert one("29/2;50", month=None).day == date(2024, 2, 29), "the last 29 February"
    # The month of the statement then follows from the lines.
    assert read("3/11;50\n8/11;50\n1/12;50\n", month=None).month == "2026-11"
    # With the month given nothing changes: the year that puts the day nearest to it.
    assert read("30/12;50\n2/1;50", month="2027-01").lines[0].day == date(2026, 12, 30)
    assert one("4/12;50", month="2026-12").day == date(2026, 12, 4)


# ------------------------------------------------------------------- written as CSV


def test_lines_written_as_csv_are_read_back_unchanged() -> None:
    lines = (
        CleaningLine(day=NOV3, amount=Decimal("50.00"), guests=2, note="towels, and the oven"),
        CleaningLine(day=date(2026, 11, 7), amount=Decimal("1050.5")),
        CleaningLine(day=date(2026, 11, 9), amount=Decimal("60"), guests=0, note='the 2" pipe'),
    )
    text = cleaning.statement_csv(lines, Decimal("1160.50"))
    assert text.splitlines() == [
        "date,amount,guests,note",
        '2026-11-03,50.00,2,"towels, and the oven"',
        "2026-11-07,1050.50,,",
        '2026-11-09,60.00,0,"the 2"" pipe"',
        "total,1160.50,,",
    ]
    draft = read(text)
    assert draft.lines == lines and draft.stated_total == Decimal("1160.50")
    assert cleaning.statement_csv(()) == "date,amount,guests,note\n"


@pytest.mark.parametrize("note", ["=1+1", "+39 000", "-5 towels", "@home", "'=kept"])
def test_a_note_that_a_spreadsheet_would_take_for_a_formula_gets_an_apostrophe(note) -> None:
    text = cleaning.statement_csv([CleaningLine(day=NOV3, amount=Decimal("50"), note=note)])
    cell = text.splitlines()[1].split(",")[3]
    assert cell == ("'" + note if note[0] != "'" else note)
    # Read back, the apostrophe is gone again: the stored note never begins with one
    # that stands before such a sign.
    assert one(text).note == note.removeprefix("'")


def test_only_what_is_not_a_number_gets_the_apostrophe() -> None:
    assert cleaning.csv_cell("-10.00") == "-10.00" and cleaning.csv_cell("+5") == "+5"
    assert cleaning.csv_cell(Decimal("-0.5")) == "-0.5" and cleaning.csv_cell(-3) == "-3"
    assert cleaning.csv_cell("-") == "'-" and cleaning.csv_cell("-5 towels") == "'-5 towels"
    assert cleaning.csv_cell("=SUM(A1:A9)") == "'=SUM(A1:A9)"
    assert cleaning.csv_cell("@x") == "'@x" and cleaning.csv_cell("+x") == "'+x"
    assert cleaning.csv_cell(None) == "" and cleaning.csv_cell("plain") == "plain"
    assert cleaning.csv_cell("\x07=1+1\r\nx") == "'=1+1  x", "what cannot be seen hides no sign"


# ------------------------------------------------- as a sheet has it (sums, no cells)

SHEET = """3/11 - 60+15
8/11 - 60+30
14/11 - 60+15
---------
180+60 = 240 €
"""


def test_an_amount_written_as_a_sum_is_the_sum_and_keeps_its_parts() -> None:
    line = one("3/11;60+15")
    assert (line.amount, line.parts) == (Decimal("75"), "60+15")
    assert one("3/11;60 + 15 €").parts == "60+15"
    assert one("3/11;€ 60,50+15+4,5;2;beds").model_dump() == {
        "day": NOV3, "amount": Decimal("80.00"), "guests": 2, "note": "beds",
        "parts": "60.50+15+4.5"}
    assert one("date,amount\n3/11,60+0").parts == "60+0"
    plain = one("3/11;+75")
    assert (plain.amount, plain.parts) == (Decimal("75"), None), "a sign, not a sum"
    assert one("3/11;75").parts is None


@pytest.mark.parametrize("written", ["60+", "60++15", "60+-15", "60+x", "60+15-", "(60)+15"])
def test_every_part_of_a_sum_is_a_plain_amount(written: str) -> None:
    assert refused(f"3/11;{written}").endswith(
        f'line 1: "{written}" is not an amount: every part of a sum is a plain amount, like '
        "60+15")


def test_a_sum_goes_out_the_way_it_came_in() -> None:
    draft = read("3/11;60+15;;=late\n8/11;90\ntotal;180+60 = 240 €\n")
    text = cleaning.statement_csv(draft.lines, draft.stated_total)
    assert text == ("date,amount,guests,note\n2026-11-03,60+15,,'=late\n"
                    "2026-11-08,90.00,,\ntotal,240.00,,\n")
    again = read(text)
    assert again.lines == draft.lines and again.stated_total == draft.stated_total
    assert cleaning.shown_amount(draft.lines[0]) == "75.00 (60+15)"
    assert cleaning.shown_amount(draft.lines[1]) == "90.00"
    assert cleaning.csv_cell("60+15") == "60+15", "it begins with a digit: no formula"


@pytest.mark.parametrize(("row", "total"), [
    ("total;180+60 = 240 €", "240"), ("Total: 180+60 = 240 €", "240"),
    ("total;180+60", "240"), ("Totale 180+60=240,00", "240.00"),
    ("180+60 = 240 €", "240"), ("180+60", "240"), ("total;100+50 = 180", "180"),
    ("---------\n180+60 = 240 €", "240"),
])
def test_a_total_written_as_a_sum_with_or_without_its_result(row: str, total: str) -> None:
    draft = read(f"3/11;60+15\n8/11;60+30\n14/11;60+15\n{row}\n")
    assert len(draft.lines) == 3 and str(draft.stated_total) == total


def test_a_row_that_is_neither_a_line_nor_a_total_is_still_refused() -> None:
    assert "line 2: " in refused("3/11;60+15\n240\n")
    assert "line 2: " in refused("3/11;60+15\n= 240;x\n")


def test_a_statement_written_as_on_the_sheet_is_read_as_it_stands() -> None:
    draft = read(SHEET, month=None)
    assert [line.model_dump() for line in draft.lines] == [
        {"day": date(2026, 11, 3), "amount": Decimal("75"), "guests": None, "note": "",
         "parts": "60+15"},
        {"day": date(2026, 11, 8), "amount": Decimal("90"), "guests": None, "note": "",
         "parts": "60+30"},
        {"day": date(2026, 11, 14), "amount": Decimal("75"), "guests": None, "note": "",
         "parts": "60+15"},
    ]
    assert (draft.month, draft.stated_total, draft.total, draft.notices) == (
        "2026-11", Decimal("240"), Decimal("240"), ())
    assert read(SHEET, month="2026-11").lines == draft.lines


@pytest.mark.parametrize(("written", "amount", "parts", "guests", "note"), [
    ("3/11 - 60,50+15", "75.50", "60.50+15", None, ""),      # a comma, and still no cells
    ("3/11-60+15", "75", "60+15", None, ""),
    ("03.11.2026: 75 €", "75", None, None, ""),
    ("2026-11-03 EUR 75.00", "75.00", None, None, ""),
    ("3/11 60+15 = 75", "75", "60+15", None, ""),            # the result, with its parts
    ("3/11 75 € 2 beds", "75", None, None, "2 beds"),        # the number next to the sign
    ("3/11 - 75 - 3 guests - late checkout", "75", None, 3, "late checkout"),
    ("3/11 pax: 4 60+30 €", "90", "60+30", 4, ""),
    ("3/11 2 Personen 50,-", "50", None, 2, ""),
    ("3/11 4 ospiti 1.050,00", "1050.00", None, 4, ""),
    ("cleaning 3/11 75", "75", None, None, "cleaning"),
])
def test_a_line_that_is_not_split_into_cells(written, amount, parts, guests, note) -> None:
    line = one(written)
    assert line.day == NOV3
    assert (str(line.amount), line.parts, line.guests, line.note) == (
        amount, parts, guests, note)


@pytest.mark.parametrize("word", GUEST_WORDS_IN_A_LINE)
def test_every_word_that_makes_a_number_in_a_line_the_guests(word: str) -> None:
    for written in (f"3/11 - 75 - 2 {word}", f"3/11 {word.upper()}: 2 75"):
        line = one(written)
        assert (line.amount, line.guests, line.note) == (75, 2, ""), written


AMOUNT_NOT_CLEAR = (
    "holds more than one number that could be the amount: write the amount with its "
    "currency (75 €), or the line with a semicolon between the date, the amount, the guests "
    "and the note")
COMMAS_NOT_CLEAR = (
    "the commas may be decimal signs or may separate cells: write the line with a semicolon "
    "between the date, the amount, the guests and the note")


@pytest.mark.parametrize("written", [
    "3/11 75 2",                 # the fee and the guests, or a fee of 2?
    "3/11 - 60 15",              # a sum that lost its sign
    "3/11 - 75 - flat 2",
    "3/11 9:00 75",
    "3/11 75 EUR 2 EUR",         # two that stand next to a currency
    "3/11 50 60+15 = 75",        # a number, then a sum with its result
    "cleaning, 3/11, 75, 2",
])
def test_a_typed_line_is_taken_only_when_one_number_can_be_the_amount(written: str) -> None:
    """A line that was typed can be written again. Taken as it stands, with the last
    number as the amount, the first of these would charge 2."""
    assert refused(written) == (
        "1 line(s) of the statement cannot be read, so nothing was taken:\n"
        f"  line 1: {AMOUNT_NOT_CLEAR}")
    draft, issues = cleaning.read_statement(
        f"8/11 90\n{written}\n", month="2026-11", day_first=True, today=TODAY)
    assert [line.amount for line in draft.lines] == [90]
    assert [str(issue) for issue in issues] == [f"line 2: {AMOUNT_NOT_CLEAR}"]


def test_numbers_in_a_row_of_commas_are_never_read_as_one_amount() -> None:
    """Read as it stands, the second line would charge 90.2."""
    assert refused("3/11 75\n8/11,90,2\n14/11 - 60,50,2\n") == (
        "2 line(s) of the statement cannot be read, so nothing was taken:\n"
        f"  line 2: {COMMAS_NOT_CLEAR}\n  line 3: {COMMAS_NOT_CLEAR}")
    assert refused("3/11 - 60,50,2\n").endswith(f"  line 1: {COMMAS_NOT_CLEAR}")
    # One comma is a decimal sign, or stands between the date and the amount.
    assert [str(line.amount) for line in read("3/11 - 60,50\n8/11,90\n").lines] == ["60.50", "90"]
    # After a first cell that is a date they are the cells of a CSV text.
    line = one("3/11,75,2")
    assert (line.amount, line.guests) == (75, 2)


@pytest.mark.parametrize("mark", [";", "\t", "|"])
def test_a_semicolon_a_tab_or_a_bar_separates_cells_wherever_it_stands(mark: str) -> None:
    """Only the comma, which is also a decimal sign, lets a first line be read as a sheet
    has it. Read line by line, the rows under this one would be lines with two numbers
    that could be the amount."""
    said = refused(f"cleaning 3/11{mark} 75\n8/11{mark} 90{mark} 2\n")
    assert "line 1: is taken as the header, because its first cell is not a date" in said
    assert "line 2" not in said
    draft = read(f"3/11{mark} 75\n8/11{mark} 90{mark} 2\n")
    assert [(line.amount, line.guests) for line in draft.lines] == [(75, None), (90, 2)]


def test_a_date_that_is_a_piece_of_a_word_is_no_date() -> None:
    """In "3/1l" a digit was mistyped. What is left of it reads as the 3rd of January,
    near enough to a statement of November to be taken."""
    assert refused("3/1l 75\n") == (
        "1 line(s) of the statement cannot be read, so nothing was taken:\n"
        "  line 1: gives no date, and is not the total of the statement: if it is a title "
        "or a remark, take the line out")
    assert "line 2: gives no date" in refused("3/11 75\nx8/11 90\n")
    # As CSV text such a first cell makes the row a header that names no column.
    assert "line 1: is taken as the header" in refused("3/1l,75,2\n")
    # A sign or a bracket next to the date is no part of it.
    assert [one(text).day for text in ("(3/11) 75", "3/11: 75", "3/11-75", "3/11. 75")] == [
        NOV3] * 4


def test_in_lines_without_cells_the_total_is_named_or_stands_under_the_lines() -> None:
    assert read("3/11 75\n8/11 90\nTotale: 165,00 €\n").stated_total == Decimal("165.00")
    assert read("Total 12.10\n3/11 12,10\n").stated_total == Decimal("12.10")
    assert read("3/11 75\n8/11 90\n75+90\n").stated_total == Decimal("165")
    said = refused("60+15\n3/11 75\n165\n4/11\nTotal\n8/11 90\n= 165\n=165\n")
    assert said == (
        "5 line(s) of the statement cannot be read, so nothing was taken:\n"
        f"  line 1: {cleaning.NO_DATE}\n"
        f"  line 3: {cleaning.NO_DATE}\n"
        '  line 4: gives a date ("4/11") and no amount\n'
        "  line 5: the row of the total gives no amount\n"
        "  line 8: a second row with a total: a statement gives one")


def test_the_lenient_reading_of_lines_without_cells() -> None:
    draft, issues = cleaning.read_statement(
        "Cleaning in November\n3/11 - 60+15\nsee you\n", month=None, day_first=True,
        today=TODAY)
    assert [line.parts for line in draft.lines] == ["60+15"] and draft.month == "2026-11"
    # The title above the lines is left out and named; a remark under them is not.
    assert draft.notices == (
        'Left out, because it holds no number: "Cleaning in November".',)
    assert [(issue.line, issue.message) for issue in issues] == [(3, cleaning.NO_DATE)]


def test_columns_the_tool_does_not_use_are_ignored_with_one_notice() -> None:
    draft = read("date;base;extra;amount\n3/11;60;15;75\n8/11;60;30;90\n")
    assert [line.amount for line in draft.lines] == [75, 90]
    assert all(line.parts is None for line in draft.lines)
    assert draft.notices == ('Not used: the columns "base", "extra".',)
    # They are not amount columns: without one that is, the header is refused.
    assert "names no column for the amount" in refused("date;base;extra\n3/11;60;15\n")


def test_a_private_file_is_readable_by_its_owner_only_from_the_first_moment(
        tmp_path, monkeypatch) -> None:
    path = tmp_path / "lines.csv"
    before = os.umask(0)
    try:
        with monkeypatch.context() as patched:
            # Without the mode set afterwards: the file must be created that way.
            patched.setattr(cleaning.os, "chmod", lambda *args: None)
            cleaning.write_private(path, "first", overwrite=False)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        with pytest.raises(FileExistsError):
            cleaning.write_private(path, "second", overwrite=False)
        assert path.read_text(encoding="utf-8") == "first"
        path.chmod(0o644)
        cleaning.write_private(path, "third", overwrite=True)
    finally:
        os.umask(before)
    assert path.read_text(encoding="utf-8") == "third"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600, "also for a file that was there"
