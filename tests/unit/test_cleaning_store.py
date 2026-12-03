"""Where a cleaner's statements are kept: the store methods and the audit records."""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal

import pytest

from rentalkit.config import Config
from rentalkit.errors import RentalkitError
from rentalkit.models import CleaningLine, CleaningStatement
from rentalkit.services import cleaning
from rentalkit.store import Store

TODAY = date(2026, 12, 3)


def lines(*rows: tuple[str, str]) -> list[CleaningLine]:
    return [CleaningLine(day=day, amount=Decimal(amount)) for day, amount in rows]


def statement(month: str, *rows: tuple[str, str], total: str | None = None,
              source: str = "csv") -> CleaningStatement:
    return CleaningStatement(month=month, currency="EUR", lines=lines(*rows), source=source,
                             stated_total=None if total is None else Decimal(total))


def draft(text: str, month: str = "2026-11") -> cleaning.Draft:
    return cleaning.parse_statement(text, month=month, day_first=True, today=TODAY)


def test_a_statement_is_stored_and_read_back_as_it_was(store: Store) -> None:
    kept = CleaningStatement(
        month="2026-11", currency="EUR", stated_total=Decimal("110.10"), source="picture",
        lines=[CleaningLine(day=date(2026, 11, 3), amount=Decimal("50.10"), guests=2,
                            note="towels, and the oven"),
               CleaningLine(day=date(2026, 11, 7), amount=Decimal("60"))])
    assert store.save_cleaning_statement(kept) is False, "nothing was replaced"
    found = store.cleaning_statement("2026-11")
    assert found is not None and found.lines == kept.lines
    assert [str(line.amount) for line in found.lines] == ["50.10", "60"], "amounts as written"
    assert (found.currency, found.stated_total, found.source) == (
        "EUR", Decimal("110.10"), "picture")
    assert found.total == Decimal("110.10") and found.imported_at is not None
    assert store.cleaning_statement("2026-12") is None


def test_the_list_gives_month_lines_total_and_when_imported(store: Store, monkeypatch) -> None:
    monkeypatch.setattr("rentalkit.store._now", lambda: "2026-12-03T09:00:00+00:00")
    store.save_cleaning_statement(statement("2026-11", ("2026-11-03", "50"), ("2026-11-07", "60")))
    store.save_cleaning_statement(statement("2026-10", ("2026-10-30", "45.50")))
    listed = store.cleaning_statements()
    assert [(found.month, len(found.lines), found.total) for found in listed] == [
        ("2026-10", 1, Decimal("45.50")), ("2026-11", 2, Decimal("110"))]
    assert all(found.imported_at.isoformat() == "2026-12-03T09:00:00+00:00" for found in listed)


def test_lines_of_a_range_of_days_come_from_every_statement_in_day_order(store: Store) -> None:
    store.save_cleaning_statement(statement(
        "2026-11", ("2026-11-28", "50"), ("2026-11-03", "50"), ("2026-12-01", "70")))
    store.save_cleaning_statement(statement("2026-12", ("2026-12-01", "60"), ("2026-12-09", "50")))
    found = store.cleaning_lines(date(2026, 11, 28), date(2026, 12, 1))
    assert [(row.month, row.idx, row.line.day.isoformat(), row.line.amount) for row in found] == [
        ("2026-11", 0, "2026-11-28", 50),
        ("2026-11", 2, "2026-12-01", 70),  # of one day: by statement, then by place in it
        ("2026-12", 0, "2026-12-01", 60),
    ]
    assert len(store.cleaning_lines()) == 5
    assert [row.line.day.day for row in store.cleaning_lines(start=date(2026, 12, 2))] == [9]
    assert [row.line.day.day for row in store.cleaning_lines(end=date(2026, 11, 3))] == [3]


def test_a_month_that_is_stored_is_refused_unless_it_is_to_be_replaced(store: Store) -> None:
    store.save_cleaning_statement(statement("2026-11", ("2026-11-03", "50"), ("2026-11-07", "60")))
    with pytest.raises(RentalkitError, match="a cleaning statement of 2026-11 is stored already"):
        store.save_cleaning_statement(statement("2026-11", ("2026-11-09", "99")))
    assert [line.amount for line in store.cleaning_statement("2026-11").lines] == [50, 60]

    replaced = store.save_cleaning_statement(
        statement("2026-11", ("2026-11-09", "99"), total="99", source="typed"), replace=True)
    found = store.cleaning_statement("2026-11")
    assert replaced is True and [line.amount for line in found.lines] == [99]
    assert found.stated_total == 99 and found.source == "typed"
    assert store.save_cleaning_statement(statement("2026-12", ("2026-12-01", "1")),
                                         replace=True) is False, "there was nothing to replace"


def test_a_replacement_that_fails_leaves_the_month_as_it_was(store: Store) -> None:
    store.save_cleaning_statement(statement("2026-11", ("2026-11-03", "50"), ("2026-11-07", "60")))
    broken = CleaningStatement.model_construct(
        month="2026-11", currency="EUR", stated_total=None, source="csv",
        lines=[*lines(("2026-11-09", "99")), object()])
    with pytest.raises(AttributeError):
        store.save_cleaning_statement(broken, replace=True)
    store.audit("", "anything", {})  # a later commit must not let half of it through
    assert [line.amount for line in store.cleaning_statement("2026-11").lines] == [50, 60]
    assert len(store.cleaning_lines()) == 2


def test_a_statement_is_deleted_with_its_lines(store: Store) -> None:
    store.save_cleaning_statement(statement("2026-11", ("2026-11-03", "50")))
    store.save_cleaning_statement(statement("2026-12", ("2026-12-03", "50")))
    assert store.delete_cleaning_statement("2026-11") is True
    assert store.delete_cleaning_statement("2026-11") is False
    assert [found.month for found in store.cleaning_statements()] == ["2026-12"]
    assert [row.month for row in store.cleaning_lines()] == ["2026-12"]


def test_a_database_from_before_gets_the_tables_when_it_is_opened(tmp_path) -> None:
    path = tmp_path / "rentalkit.db"
    Store(path).close()
    with sqlite3.connect(path) as raw:
        raw.execute("DROP TABLE cleaning_statements")
        raw.execute("DROP TABLE cleaning_lines")
    raw.close()
    store = Store(path)
    assert store.cleaning_statements() == []
    store.save_cleaning_statement(statement("2026-11", ("2026-11-03", "50")))
    store.close()
    assert len(Store(path).cleaning_statement("2026-11").lines) == 1


# ---------------------------------------------------------------- through the service


def test_keeping_a_statement_leaves_an_audit_record_of_counts(store: Store, config: Config) -> None:
    text = "date;amount;guests;note\n03/11/2026;50,00;2;towels\n07/11/2026;60;;\ntotal;110\n"
    stored, replaced = cleaning.save_statement(store, config, draft(text), source="csv")
    assert not replaced and stored.month == "2026-11" and stored.currency == "EUR"
    assert stored.stated_total == 110 and stored.source == "csv" and len(stored.lines) == 2
    assert [entry["detail"] for entry in store.audit_actions("cleaning.import")] == [
        {"month": "2026-11", "lines": 2, "replaced": False, "source": "csv"}]

    again, replaced = cleaning.save_statement(
        store, config, draft("03/11/2026;55\n"), source="typed", replace=True)
    assert replaced and [line.amount for line in again.lines] == [55]
    newest = store.audit_actions("cleaning.import")[0]
    assert newest["backend"] == "" and newest["detail"] == {
        "month": "2026-11", "lines": 1, "replaced": True, "source": "typed"}


def test_a_second_statement_of_a_month_is_refused_with_the_way_to_replace_it(
        store: Store, config: Config) -> None:
    cleaning.save_statement(store, config, draft("03/11/2026;50\n07/11/2026;60\n"), source="csv")
    with pytest.raises(RentalkitError) as caught:
        cleaning.save_statement(store, config, draft("03/11/2026;55\n"), source="csv")
    assert str(caught.value) == (
        "a statement of 2026-11 is stored already (2 line(s)), so nothing was stored. To put "
        'these lines in its place, import them with --replace, or tick "replace the '
        'statement stored for this month" on the Cleaning page.')
    assert [line.amount for line in store.cleaning_statement("2026-11").lines] == [50, 60]
    assert len(store.audit_actions("cleaning.import")) == 1
    with pytest.raises(ValueError, match="unknown source"):
        cleaning.save_statement(store, config, draft("03/11/2026;55\n"), source="fax")


def test_a_proposal_without_a_line_is_not_stored(store: Store, config: Config) -> None:
    """A reader may hand over a proposal that holds no line: there is nothing to keep,
    and no empty statement takes the place of the one that is stored."""
    empty = cleaning.Draft(month="2026-11", lines=())
    with pytest.raises(RentalkitError, match="^there is no line to store$"):
        cleaning.save_statement(store, config, empty, source="picture")
    assert store.cleaning_statements() == [] and store.audit_actions("cleaning.import") == []

    cleaning.save_statement(store, config, draft("03/11/2026;50\n"), source="csv")
    with pytest.raises(RentalkitError, match="^there is no line to store$"):
        cleaning.save_statement(store, config, empty, source="picture", replace=True)
    assert [line.amount for line in store.cleaning_statement("2026-11").lines] == [50]
    assert len(store.audit_actions("cleaning.import")) == 1


def test_removing_a_statement_leaves_an_audit_record_of_the_month(
        store: Store, config: Config) -> None:
    cleaning.save_statement(store, config, draft("03/11/2026;50\n07/11/2026;60\n"), source="csv")
    assert cleaning.remove_statement(store, " 2026-11 ") == 2
    assert store.cleaning_statements() == []
    assert [entry["detail"] for entry in store.audit_actions("cleaning.remove")] == [
        {"month": "2026-11"}]
    with pytest.raises(RentalkitError) as caught:
        cleaning.remove_statement(store, "2026-11")
    assert str(caught.value) == (
        "no cleaning statement is stored for 2026-11. Import one with `rentalkit cleaning "
        "import FILE --month 2026-11`, or on the Cleaning page. No statement is stored yet.")
    assert len(store.audit_actions("cleaning.remove")) == 1
    with pytest.raises(RentalkitError, match="is not a month written as YYYY-MM"):
        cleaning.remove_statement(store, "last month")


def test_the_stored_months_are_named_and_many_are_counted(store: Store, config: Config) -> None:
    assert cleaning.latest_month(store) is None
    for year in (2025, 2026):
        for month in range(1, 9):
            store.save_cleaning_statement(
                statement(f"{year}-{month:02d}", (f"{year}-{month:02d}-03", "50")))
    assert cleaning.latest_month(store) == "2026-08"
    assert cleaning.stored_months(store) == (
        "Stored: 2025-05, 2025-06, 2025-07, 2025-08, 2026-01, 2026-02, 2026-03, 2026-04, "
        "2026-05, 2026-06, 2026-07, 2026-08, and 4 earlier month(s).")


def test_the_parts_of_an_amount_written_as_a_sum_are_kept_with_the_line(store: Store) -> None:
    store.save_cleaning_statement(CleaningStatement(month="2026-11", currency="EUR", lines=[
        CleaningLine(day=date(2026, 11, 3), amount=Decimal("75"), parts="60+15"),
        CleaningLine(day=date(2026, 11, 8), amount=Decimal("90"))]))
    assert [line.parts for line in store.cleaning_statement("2026-11").lines] == ["60+15", None]
    assert [row.line.parts for row in store.cleaning_lines()] == ["60+15", None]


def test_lines_stored_before_the_parts_were_kept_get_the_column(tmp_path) -> None:
    path = tmp_path / "rentalkit.db"
    Store(path).close()
    with sqlite3.connect(path) as raw:
        raw.execute("DROP TABLE cleaning_lines")
        raw.execute(
            "CREATE TABLE cleaning_lines (month TEXT NOT NULL, idx INTEGER NOT NULL, "
            "day TEXT NOT NULL, amount TEXT NOT NULL, guests INTEGER, "
            "note TEXT NOT NULL DEFAULT '', PRIMARY KEY (month, idx))")
        raw.execute("INSERT INTO cleaning_statements VALUES "
                    "('2026-10', 'EUR', NULL, 'csv', '2026-11-01T09:00:00+00:00')")
        raw.execute("INSERT INTO cleaning_lines VALUES ('2026-10', 0, '2026-10-05', '50', 2, '')")
    raw.close()
    store = Store(path)
    [line] = store.cleaning_statement("2026-10").lines
    assert (line.amount, line.guests, line.parts) == (50, 2, None)
    store.save_cleaning_statement(CleaningStatement(month="2026-11", currency="EUR", lines=[
        CleaningLine(day=date(2026, 11, 3), amount=Decimal("75"), parts="60+15")]))
    assert store.cleaning_statement("2026-11").lines[0].parts == "60+15"
