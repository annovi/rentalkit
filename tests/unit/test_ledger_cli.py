"""`rentalkit ledger`, run against a config file and a database in a temp dir, with a
backend that is in memory. All data here is synthetic."""

from __future__ import annotations

import csv
import io
import json
import os
import stat
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pytest

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.models import ReservationStatus
from rentalkit.services import ledger
from rentalkit.store import Store
from tests.unit.exports_harness import command_line, flat, run
from tests.unit.ledger_harness import TODAY, ListingBackend, full, line, statement, stay

needs_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")
ELSEWHERE = "Give --out <path>: a file in a folder that is there and that you may write to."
LONG_NAME = "Alexandria Maximiliane Example-Placeholder"


@dataclass
class Desk:
    base: Path
    backend: ListingBackend

    def store(self) -> Store:
        return Store(load_config().db_path)

    def audit(self, action: str) -> list[dict]:
        store = self.store()
        try:
            return [record["detail"] for record in store.audit_actions(action)]
        finally:
            store.close()


@pytest.fixture
def desk(tmp_path, monkeypatch) -> Desk:
    """Four stays of 2026 and one of 2027. The money of the first and of the stay of
    2027 is stored, and so is the cleaner's statement of August."""
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    stays = [
        stay(1, date(2026, 8, 1), date(2026, 8, 5), name=LONG_NAME),
        stay(2, date(2026, 8, 10), date(2026, 8, 12)),
        stay(3, date(2026, 8, 30), date(2026, 9, 2)),
        stay(4, date(2026, 10, 1), date(2026, 10, 4),
             status=ReservationStatus.cancelled),
        stay(5, date(2027, 1, 2), date(2027, 1, 5)),
    ]
    base = command_line(tmp_path, monkeypatch, stays)
    monkeypatch.setenv("COLUMNS", "100")
    backend = ListingBackend()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    store = Store(load_config().db_path)
    store.save_invoice(stays[0], full())
    store.save_invoice(stays[4], full("900.00"))
    statement(store, "2026-08", (date(2026, 8, 5), "60.00"), (date(2026, 8, 12), "45.00"))
    store.close()
    return Desk(base, backend)


def test_the_command_is_listed_with_its_options() -> None:
    result = run("ledger", "--help")
    assert result.exit_code == 0
    for option in ("--year", "--month", "--from", "--to", "--by", "--out", "--no-names",
                   "--refresh", "--all-cleaning", "--json"):
        assert option in result.output, option
    assert "ledger" in run("--help").output


def test_without_a_period_it_is_the_current_year_at_the_property(desk) -> None:
    result = run("ledger")
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert text.startswith("Ledger of 2026, by arrival.")
    assert "HMSYNTH001" in text and "HMSYNTH005" not in text


def test_a_table_for_each_month_with_its_total_then_the_period_and_the_notes(desk) -> None:
    result = run("ledger", "--year", "2026")
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    text = flat(result.output)
    # August: two stays of four and two nights and one of three, one payout known.
    august = next(row for row in lines if "total" in row and "3 stay(s)" in row)
    assert [cell.strip() for cell in august.strip("│").split("│")] == [
        "total", "3 stay(s)", "9", "", "6", "", "601.40", "105.00", "541.40"]
    first = next(row for row in lines if "HMSYNTH001" in row)
    assert [cell.strip() for cell in first.strip("│").split("│")][:3] == [
        "HMSYNTH001", "2026-08-01", "4"]
    assert "0 of 2" in first and "601.40" in first and "541.40" in first
    # What is not known is a dash, never a zero.
    unread = next(row for row in lines if "HMSYNTH002" in row and "│" in row)
    assert [cell.strip() for cell in unread.strip("│").split("│")][-3:] == ["—", "45.00", "—"]
    assert "HMSYNTH002: money not read yet" in text
    assert ("HMSYNTH003: money not read yet; cleaning statement of 2026-09 not stored yet"
            in text)
    assert "2026-08: payout: 1 of 3 stays; cleaning cost: 2 of 3 stays; left: 1 of 3 stays." \
        in text
    assert text.index("2026-08: payout") < text.index("Total of 2026 (EUR)")
    assert "payout │ 601.40 │ 1 of 3 stays" in text
    assert "accommodation │ 500.00 │ 1 of 3 stays" in text
    assert "guest paid │ — │ 0 of 3 stays" in text
    assert "stays │ 3 │" in text and "nights │ 9 │" in text and "guests │ 6 │" in text
    assert text.index("Total of 2026 (EUR)") < text.index("2 stay(s) have no money lines")
    assert "`rentalkit ledger --year 2026 --refresh` reads them from the platform" in text
    assert "No cleaning statement is stored for 2026-09" in text
    assert "HMSYNTH004" not in text  # cancelled, and nothing was paid out for it


def test_a_month_and_two_days(desk) -> None:
    month = flat(run("ledger", "--month", "2026-08").output)
    assert month.startswith("Ledger of 2026-08, by arrival.") and "HMSYNTH003" in month
    assert "Total of 2026-08 (EUR)" in month
    days = run("ledger", "--from", "2026-08-10", "--to", "2027-01-02")
    assert days.exit_code == 0, days.output
    text = flat(days.output)
    assert text.startswith("Ledger of 2026-08-10 to 2027-01-02, by arrival.")
    assert "HMSYNTH001" not in text and "HMSYNTH002" in text and "HMSYNTH005" in text
    assert "Total of 2026-08-10 to 2027-01-02 (EUR)" in text


def test_by_departure_a_stay_over_the_turn_of_the_month_falls_in_the_next(desk) -> None:
    arrival = flat(run("ledger", "--month", "2026-09").output)
    assert arrival == "No confirmed stay arrives in 2026-09: the ledger of that period is empty."
    departure = run("ledger", "--month", "2026-09", "--by", "departure")
    text = flat(departure.output)
    assert text.startswith("Ledger of 2026-09, by departure.") and "HMSYNTH003" in text
    year = flat(run("ledger", "--year", "2027", "--by", "departure").output)
    assert "HMSYNTH005" in year and "2027-01" in year


def test_a_period_without_a_stay_is_one_sentence_and_no_error(desk) -> None:
    result = run("ledger", "--year", "2031")
    assert result.exit_code == 0
    assert result.output.strip() == (
        "No confirmed stay arrives in 2031: the ledger of that period is empty.")
    written = run("ledger", "--year", "2031", "--out", "empty.csv")
    assert written.exit_code == 0 and written.output.strip() == result.output.strip()
    assert not Path("empty.csv").exists()
    as_json = run("ledger", "--year", "2031", "--json")
    assert as_json.exit_code == 0 and json.loads(as_json.stdout)["rows"] == []
    assert as_json.stderr.strip() == result.output.strip()


@pytest.mark.parametrize("options, said", [
    (["--year", "2026", "--month", "2026-08"],
     "--year and --month exclude each other: give one period."),
    (["--from", "2026-01-01"], "--from and --to go together: give both days of the period."),
    (["--to", "2026-06-30"], "--from and --to go together: give both days of the period."),
    (["--year", "2026", "--from", "2026-01-01", "--to", "2026-06-30"],
     "--from and --to exclude --year and --month: give one period."),
    (["--out", "ledger.csv", "--json"],
     "--out writes a CSV file and --json prints JSON: give one of them."),
    (["--by", "booking"], "--by is arrival or departure."),
])
def test_options_that_exclude_each_other_are_refused_in_one_sentence(
        desk, options, said) -> None:
    result = run("ledger", *options)
    assert result.exit_code == 2
    assert result.stdout == "" and flat(result.stderr) == f"error: {said}"
    assert len(result.stderr.strip().splitlines()) == 1
    assert not Path("ledger.csv").exists() and desk.backend.asked == []


@pytest.mark.parametrize("options, said", [
    (["--month", "2026-13"], "error: '2026-13' is not a month written as YYYY-MM"),
    (["--from", "2026-06-30", "--to", "2026-01-01"],
     "error: the period ends on 2026-01-01, before it begins on 2026-06-30"),
    (["--year", "0"], "error: 0 is not a year: write it with four digits, as 2026"),
])
def test_a_period_that_is_none_is_an_error_line(desk, options, said) -> None:
    result = run("ledger", *options)
    assert result.exit_code == 1 and flat(result.output) == said


def test_the_file_is_a_csv_with_a_row_for_each_stay_for_its_owner_only(
        desk, monkeypatch) -> None:
    target = desk.base / "work" / "ledger.csv"
    target.write_text("an older file\n")
    target.chmod(0o644)
    made: list[int] = []
    real = os.open

    def watched(path, flags, mode=0o777, **more):
        if Path(path) == target:
            made.append(mode)
        return real(path, flags, mode, **more)

    monkeypatch.setattr(os, "open", watched)
    result = run("ledger", "--year", "2026", "--out", str(target))
    assert result.exit_code == 0, result.output
    assert made == [0o600], "made for the owner alone, not closed to the others afterwards"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    text = target.read_text(encoding="utf-8")
    assert "an older file" not in text
    rows = list(csv.DictReader(io.StringIO(text)))
    assert text.splitlines()[0] == ",".join(ledger.CSV_HEADER)
    assert [row["code"] for row in rows] == ["HMSYNTH001", "HMSYNTH002", "HMSYNTH003"]
    assert rows[0]["guest_name"] == LONG_NAME and rows[0]["arrival"] == "2026-08-01"
    assert (rows[0]["payout"], rows[0]["cleaning_cost"], rows[0]["left"]) == (
        "601.40", "60.00", "541.40")
    assert (rows[1]["payout"], rows[1]["cleaning_cost"], rows[1]["left"]) == ("", "45.00", "")
    assert "total" not in text
    said = flat(result.output)
    assert said.startswith(f"Wrote 3 row(s) to {target}.")
    assert "2 stay(s) have no money lines stored" in said  # the notes are not lost
    assert "│" not in result.output, "the table is not printed next to the file"
    assert desk.audit(ledger.EXPORT_ACTION) == [
        {"period": "2026", "by": "arrival", "rows": 3, "names": True, "where": "file"}]


@needs_permissions
def test_a_file_that_cannot_be_written_is_one_line(desk) -> None:
    folder = desk.base / "locked"
    folder.mkdir()
    folder.chmod(0o555)
    try:
        target = folder / "ledger.csv"
        result = run("ledger", "--year", "2026", "--out", str(target))
        assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
        text = flat(result.output)
        assert "error: cannot write" in text and f"Permission denied. {ELSEWHERE}" in text
        assert "Errno" not in text and "Traceback" not in text and not target.exists()
        assert desk.audit(ledger.EXPORT_ACTION) == []
    finally:
        folder.chmod(0o755)


def test_without_names_no_name_is_in_the_table_the_file_or_the_json(desk) -> None:
    shown = run("ledger", "--year", "2026", "--no-names")
    assert shown.exit_code == 0 and "Guest " not in flat(shown.output)
    written = run("ledger", "--year", "2026", "--no-names", "--out", "plain.csv")
    as_json = run("ledger", "--year", "2026", "--no-names", "--json")
    text = Path("plain.csv").read_text(encoding="utf-8")
    assert text.splitlines()[0] == ",".join(ledger.csv_header(names=False))
    assert "guest_name" not in text and "guest_name" not in as_json.stdout
    for output in (shown.output, written.output, text, as_json.output):
        for name in ("Alexandria", "Example", "Casey", "Specimen", "Devon", "Placeholder"):
            assert name not in output, name
    assert flat(written.output).startswith(
        "Wrote 3 row(s) to plain.csv, without the names of the guests.")
    assert desk.audit(ledger.EXPORT_ACTION) == [
        {"period": "2026", "by": "arrival", "rows": 3, "names": False, "where": "file"}]
    # With the names, they are there.
    assert "Casey Specimen" in flat(run("ledger", "--year", "2026").output)


def test_json_is_the_same_content_on_standard_output(desk) -> None:
    result = run("ledger", "--year", "2026", "--json")
    assert result.exit_code == 0 and result.stderr == ""
    found = json.loads(result.stdout)
    assert set(found) >= {"period", "rows", "months", "total", "notes"}
    assert [row["code"] for row in found["rows"]] == ["HMSYNTH001", "HMSYNTH002", "HMSYNTH003"]
    assert found["rows"][0]["guest_name"] == LONG_NAME
    assert found["rows"][0]["payout"] == "601.40" and found["rows"][1]["payout"] is None
    assert [(month["label"], month["stays"]) for month in found["months"]] == [("2026-08", 3)]
    assert found["total"][0]["payout"] == {"amount": "601.40", "rows": 1}
    assert found["total"][0]["cleaning_cost"] == {"amount": "105.00", "rows": 2}
    assert any("--refresh" in note for note in found["notes"])
    assert desk.audit(ledger.EXPORT_ACTION) == []


def test_refresh_reads_the_stays_without_money_and_says_what_it_did(desk) -> None:
    desk.backend.failing = {"3"}
    result = run("ledger", "--year", "2026", "--refresh")
    assert result.exit_code == 0, result.output
    assert desk.backend.asked == ["2", "3"]
    text = flat(result.output)
    assert text.startswith("Read the money of 1 stay(s). 1 stay(s) could not be read: "
                           "HMSYNTH003. Ledger of 2026, by arrival.")
    assert "1 stay(s) have no money lines stored" in text
    # With JSON, what the run did is said beside the JSON, not in it.
    desk.backend.failing = set()
    as_json = run("ledger", "--year", "2026", "--refresh", "--json")
    assert flat(as_json.stderr) == "Read the money of 1 stay(s)."
    assert json.loads(as_json.stdout)["notes"] == [
        note for note in json.loads(as_json.stdout)["notes"] if "money lines stored" not in note]
    assert desk.backend.asked == ["2", "3", "3"]
    quiet = run("ledger", "--year", "2026", "--refresh")
    assert flat(quiet.output).startswith(
        "No stay of the period is waiting for its money to be read. Ledger of 2026")


def test_refresh_with_a_backend_that_gives_no_invoice_data_is_one_sentence(
        desk, monkeypatch) -> None:
    backend = ListingBackend(invoices=False)
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    result = run("ledger", "--year", "2026", "--refresh")
    assert result.exit_code == 1 and result.stdout == ""
    assert flat(result.stderr) == (
        "error: reading the money of the stays: not supported by fake")
    assert backend.asked == []
    assert run("ledger", "--year", "2026").exit_code == 0  # reading needs no such data


def test_all_cleaning_takes_the_lines_without_a_stay_off_what_is_left(desk) -> None:
    store = desk.store()
    # A cleaning on the day the first guests arrive, and one before anybody came: no stay
    # ended before either of them.
    statement(store, "2026-08", (date(2026, 8, 5), "60.00"), (date(2026, 8, 12), "45.00"),
              (date(2026, 7, 20), "30.00"), (date(2026, 8, 1), "25.00"), replace=True)
    store.close()
    month = flat(run("ledger", "--month", "2026-08").output)
    assert "2026-08: payout: 1 of 3 stays; cleaning cost: 2 of 3 stays; left: 1 of 3 stays; " \
           "1 cleaning line(s) belong to no stay: 25.00 EUR, not taken off what is left." \
        in month
    assert "30.00" not in month, "the line of July is outside the period"
    year = flat(run("ledger", "--year", "2026").output)
    assert "left │ 541.40 │ 1 of 3 stays" in year
    assert "2 cleaning line(s) belong to no stay: 55.00 EUR, not taken off what is left." in year
    assert "1 cleaning line(s) of 2026-07 belong to no stay (30.00 EUR)" in year
    assert "`rentalkit ledger --all-cleaning` takes them off" in year
    asked = run("ledger", "--year", "2026", "--all-cleaning")
    text = flat(asked.output)
    assert "left │ 486.40 │ 1 of 3 stays" in text
    assert "2 cleaning line(s) belong to no stay: 55.00 EUR, taken off what is left." in text
    assert "1 cleaning line(s) belong to no stay: 25.00 EUR, taken off what is left." in text
    august = next(row for row in asked.output.splitlines()
                  if "total" in row and "3 stay(s)" in row)
    assert [cell.strip() for cell in august.strip("│").split("│")][-3:] == [
        "601.40", "105.00", "516.40"]


def test_without_a_statement_the_cleaning_columns_are_not_shown(desk) -> None:
    store = desk.store()
    cleaning_removed = store.delete_cleaning_statement("2026-08")
    store.close()
    assert cleaning_removed
    result = run("ledger", "--year", "2026")
    text = flat(result.output)
    assert "Cleaning" not in text and "Left" not in text and "cleaning cost" not in text
    assert "Payout" in text and "payout │ 601.40 │ 1 of 3 stays" in text
    written = run("ledger", "--year", "2026", "--out", "bare.csv")
    assert written.exit_code == 0
    rows = list(csv.DictReader(io.StringIO(Path("bare.csv").read_text(encoding="utf-8"))))
    assert {(row["cleaning_cost"], row["left"]) for row in rows} == {("", "")}


def test_two_currencies_have_two_total_lines(desk) -> None:
    store = desk.store()
    franc = stay(6, date(2026, 8, 20), date(2026, 8, 22), currency="CHF")
    store.upsert_reservations([franc])
    store.save_invoice(franc, full("700.00", "CHF"))
    store.close()
    text = flat(run("ledger", "--year", "2026").output)
    assert "Total of 2026 (CHF)" in text and "Total of 2026 (EUR)" in text
    assert "The stays of 2026 are in CHF and EUR." in text
    assert "│ 700.00 │ — │ — │ CHF │" in text and "│ 601.40 │ 105.00 │ 541.40 │ EUR │" in text


def test_a_cancelled_booking_that_paid_out_is_listed_after_the_stays(desk) -> None:
    store = desk.store()
    gone = next(item for item in store.reservations() if item.key == "HMSYNTH004")
    store.save_invoice(gone, [line("payout", "150.00")])
    store.close()
    result = run("ledger", "--year", "2026")
    text = flat(result.output)
    assert "HMSYNTH004: cancelled, paid out" in text
    assert "payout │ 751.40 │ 2 of 4 rows" in text and "stays │ 3 │" in text
    october = next(row for row in result.output.splitlines()
                   if "total" in row and "0 stay(s)" in row)
    assert "150.00" in october


def month_table(output: str) -> list[str]:
    """The rows of the first table of the output, borders included."""
    rows = output.split("Total of")[0].splitlines()
    return [row for row in rows if row.startswith(("│", "┃", "┏", "┡", "├", "└"))]


def test_in_a_terminal_of_100_columns_only_the_name_is_shortened(desk) -> None:
    result = run("ledger", "--month", "2026-08")
    table = month_table(result.output)
    assert {len(row) for row in table} == {100}
    assert LONG_NAME not in result.output and "Alexandria Maximil… │" in result.output
    for whole in ("HMSYNTH001", "2026-08-01", "601.40", "105.00", "541.40", "Casey Specimen"):
        assert whole in result.output, whole


@pytest.mark.parametrize("columns", [100, 60, 30])
def test_a_code_and_an_amount_are_never_cut_however_narrow_the_terminal(
        desk, monkeypatch, columns) -> None:
    store = desk.store()
    direct = stay(7, date(2026, 8, 24), date(2026, 8, 26)).model_copy(
        update={"airbnb_code": None, "backend_id": "booking-7777777777777777"})
    store.upsert_reservations([direct])
    store.save_invoice(direct, full("1234567.89"))
    store.close()
    monkeypatch.setenv("COLUMNS", str(columns))
    result = run("ledger", "--month", "2026-08")
    assert result.exit_code == 0, result.output
    table = month_table(result.output)
    text = "\n".join(table)
    for whole in ("fake:booking-7777777777777777", "HMSYNTH001", "HMSYNTH002", "1234567.89",
                  "601.40", "1235169.29", "1234567.89", "2026-08-24", "105.00", "4 stay(s)"):
        assert whole in text, whole
    # The name alone gives way, down to a few letters, and the table is printed wider
    # than the terminal: no row is broken in two.
    assert LONG_NAME not in text and "Alexand…" in text
    assert len({len(row) for row in table}) == 1 and len(table[0]) > columns


def test_the_first_reading_takes_the_lines_from_the_stored_reservation_data(
        desk, monkeypatch) -> None:
    store = desk.store()
    before = stay(8, date(2026, 11, 1), date(2026, 11, 4),
                  money={"payout": "333.00", "guest": "350.00"})
    store.upsert_reservations([before])
    store.close()
    first = run("ledger", "--month", "2026-11", "--json")
    assert flat(first.stderr) == ("The money lines of 1 stay(s) were taken from the "
                                  "reservation data that was stored already.")
    row = json.loads(first.stdout)["rows"][0]
    assert (row["payout"], row["guest_paid"]) == ("333.00", "350.00")
    again = run("ledger", "--month", "2026-11")
    assert "were taken from" not in again.output and "333.00" in again.output
    assert desk.backend.asked == []
    assert desk.audit(ledger.FILL_ACTION) == [{"stays": 1}]


def test_a_sync_from_the_command_line_brings_the_money_of_the_listing(desk) -> None:
    desk.backend.reservations = [
        stay(9, date(2026, 6, 1), date(2026, 6, 4), money={"payout": "410.00"})]
    synced = run("reservations", "sync", "--from", "2026-01-01", "--to", "2026-12-31")
    assert synced.exit_code == 0 and "Synced 1 reservation(s)" in synced.output
    assert "410.00" in run("ledger", "--month", "2026-06").output
    assert desk.backend.asked == []
