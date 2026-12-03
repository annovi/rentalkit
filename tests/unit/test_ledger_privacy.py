"""Nothing of a guest reaches a log or an audit record through the ledger: they hold
booking codes, periods and counts, never a name, an amount or where a file was written.
All data here is synthetic."""

from __future__ import annotations

import json
import logging
from datetime import date

import pytest

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.services import ledger, reservations
from rentalkit.store import Store
from tests.unit.exports_harness import browser, command_line, run
from tests.unit.ledger_harness import TODAY, ListingBackend, line, statement, stay

# What must stay out: the names of the guests, amounts that occur nowhere else, and the
# folder and the name of the file that is written.
PRIVATE = ("Alex", "Example", "Blake", "Sample", "Casey", "Specimen", "Devon", "Placeholder",
           "733.37", "733,37", "41.19", "692.18", "private-folder", "my-ledger")
ALLOWED = {
    ledger.EXPORT_ACTION: {"period", "by", "rows", "names", "where"},
    ledger.REFRESH_ACTION: {"period", "read", "empty", "failed", "left"},
    ledger.FILL_ACTION: {"stays"},
}


@pytest.fixture
def quiet(monkeypatch, caplog):
    """Everything that is logged, debug lines included."""
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    caplog.set_level(logging.DEBUG)
    return caplog


def stays() -> list:
    return [stay(1, date(2026, 8, 1), date(2026, 8, 5), money={"payout": "733.37"}),
            stay(2, date(2026, 8, 10), date(2026, 8, 12)),
            stay(3, date(2026, 8, 20), date(2026, 8, 22)),
            stay(4, date(2026, 8, 25), date(2026, 8, 27))]


def backend() -> ListingBackend:
    made = ListingBackend()
    made.failing, made.silent = {"3"}, {"4"}
    return made


def prepared(store: Store) -> None:
    store.save_invoice(stays()[1], [line("payout", "733.37")])
    statement(store, "2026-08", (date(2026, 8, 5), "41.19"), (date(2026, 7, 1), "41.19"))


def clean(logged: str, store: Store) -> dict[str, list[dict]]:
    """The audit records of the ledger by action, after checking that neither they nor
    the log hold anything private and that a record holds nothing but its counts."""
    records = [record for record in store.audit_log(limit=500)
               if record["action"].startswith("ledger.")]
    text = logged + json.dumps(records)
    for private in PRIVATE:
        assert private not in text, private
    found: dict[str, list[dict]] = {}
    for record in records:
        detail = record["detail"]
        assert set(detail) == ALLOWED[record["action"]], record
        assert all(isinstance(value, bool | int) or key in ("period", "by", "where")
                   for key, value in detail.items()), record
        found.setdefault(record["action"], []).append(detail)
    return found


def test_the_service_logs_and_records_codes_periods_and_counts(store, config, quiet) -> None:
    source = backend()
    source.reservations = stays()
    reservations.sync_reservations(source, store, date(2026, 1, 1), date(2026, 12, 31))
    prepared(store)
    store.set_meta(ledger.FILLED, "", "fake")  # as before the first reading of the ledger
    year = ledger.year_period(2026)
    ledger.fill_from_stored(source, store)
    result = ledger.refresh(source, store, year)
    assert (result.read, result.empty, result.failed) == (0, ("HMSYNTH004",), ("HMSYNTH003",))
    book = ledger.build(store, config, year, backend=source, all_cleaning=True)
    ledger.record_export(store, "fake", book, names=True, where="file")
    assert "733.37" in ledger.to_csv(book) and "Blake Sample" in ledger.to_csv(book)
    found = clean(quiet.text, store)
    assert found[ledger.EXPORT_ACTION] == [
        {"period": "2026", "by": "arrival", "rows": 4, "names": True, "where": "file"}]
    assert found[ledger.REFRESH_ACTION] == [
        {"period": "2026", "read": 0, "empty": 1, "failed": 1, "left": 0}]
    # A stay that could not be read is named in the log by its code, and by nothing else.
    assert "HMSYNTH003" in quiet.text


def test_the_command_logs_and_records_nothing_of_a_guest_or_of_the_file(
        tmp_path, monkeypatch, quiet) -> None:
    base = command_line(tmp_path, monkeypatch, stays())
    source = backend()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: source)
    store = Store(load_config().db_path)
    prepared(store)
    store.close()
    folder = base / "private-folder"
    folder.mkdir()
    target = folder / "my-ledger.csv"
    for options in (["--year", "2026", "--refresh"], ["--year", "2026", "--out", str(target)],
                    ["--month", "2026-08", "--no-names", "--out", str(target)],
                    ["--year", "2026", "--json"], ["--year", "2026", "--all-cleaning"]):
        result = run("-v", "ledger", *options)
        assert result.exit_code == 0, result.output
    assert "Blake Sample" not in target.read_text(encoding="utf-8")
    store = Store(load_config().db_path)
    try:
        found = clean(quiet.text, store)
    finally:
        store.close()
    assert found[ledger.EXPORT_ACTION] == [
        {"period": "2026-08", "by": "arrival", "rows": 4, "names": False, "where": "file"},
        {"period": "2026", "by": "arrival", "rows": 4, "names": True, "where": "file"}]
    assert found[ledger.FILL_ACTION] == [{"stays": 1}]
    assert "HMSYNTH003" in quiet.text, "the log was looked at: it names the stay that failed"


def test_the_page_logs_and_records_nothing_of_a_guest(tmp_path, monkeypatch, quiet) -> None:
    owner = browser(tmp_path, monkeypatch, stays())
    owner.state.backend = backend()
    store = owner.state.open_store()
    prepared(store)
    store.close()
    assert "Blake Sample" in owner.client.get("/ledger?year=2026").text
    assert "Blake Sample" in owner.client.get("/ledger.csv?year=2026").text
    assert owner.post("/ledger/refresh", year="2026", by="arrival").status_code == 303
    assert owner.client.get("/ledger?month=2026-08&by=departure").status_code == 200
    store = owner.state.open_store()
    try:
        found = clean(quiet.text, store)
    finally:
        store.close()
    assert found[ledger.EXPORT_ACTION] == [
        {"period": "2026", "by": "arrival", "rows": 4, "names": True, "where": "download"}]
    assert found[ledger.REFRESH_ACTION] == [
        {"period": "2026", "read": 0, "empty": 1, "failed": 1, "left": 0}]
    assert "HMSYNTH003" in quiet.text, "the log was looked at: it names the stay that failed"
