"""The ledger as a service: one row per stay, what is not known is never a zero, and the
totals of a month and of a period. All data here is synthetic."""

from __future__ import annotations

import csv
import io
import json
from datetime import date
from decimal import Decimal

import pytest

from rentalkit.config import Config
from rentalkit.errors import RentalkitError
from rentalkit.models import Guest, ReservationStatus
from rentalkit.services import documents, ledger
from rentalkit.services import guests as guest_service
from rentalkit.services.documents import Vault
from rentalkit.store import Store
from tests.fakes import PNG, FakeBackend
from tests.unit.ledger_harness import TODAY, ListingBackend, full, line, stay

YEAR = ledger.year_period(2026)
AUGUST = (date(2026, 8, 1), date(2026, 8, 5))
MONEY = ledger.MONEY_COLUMNS


def build(store: Store, config: Config, period: ledger.Period = YEAR, **more) -> ledger.Ledger:
    return ledger.build(store, config, period, today=TODAY, **more)


def only(book: ledger.Ledger) -> ledger.LedgerRow:
    assert len(book.rows) == 1
    return book.rows[0]


def by_code(book: ledger.Ledger) -> dict[str, ledger.LedgerRow]:
    return {row.code: row for row in book.rows}


def cells(book: ledger.Ledger, **more) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(ledger.to_csv(book, **more))))


def test_airbnb_paid_earnings_uses_the_statement_including_withholding(store, config, tmp_path):
    paid = stay(1, *AUGUST)
    cancelled = stay(2, *AUGUST).model_copy(update={"status": ReservationStatus.cancelled})
    unpaid = stay(3, *AUGUST)
    store.upsert_reservations([paid, cancelled, unpaid])
    for booking in (paid, unpaid):
        store.save_invoice(booking, [line("accommodation", "200"), line("host_fee", "-10")])
    statement = tmp_path / "airbnb.csv"
    statement.write_text(
        "Type,Confirmation Code,Currency,Amount,Paid out,Reference code\n"
        "Payout,,EUR,,220.25,batch-one\n"
        "Reservation,HMSYNTH001,EUR,190.00,,\n"
        "Pass Through Tot,HMSYNTH001,EUR,12.00,,\n"
        "Tax Withholding for Italy Income,HMSYNTH001,EUR,-31.75,,\n"
        "Reservation,HMSYNTH002,EUR,60.00,,\n"
        "Tax Withholding for Italy Income,HMSYNTH002,EUR,-10.00,,\n"
        "Payout,,EUR,,-5.00,batch-two\n"
        "Adjustment,HMSYNTH001,EUR,-5.00,,\n"
        "Payout,,USD,,100.00,batch-three\n"
        "Reservation,HMSYNTH003,USD,100.00,,\n",
        encoding="utf-8",
    )
    book = build(store, config.model_copy(update={"airbnb_earnings_csv": statement}))
    rows = by_code(book)
    assert rows[paid.key].payout == Decimal("165.25")
    assert rows[paid.key].remarks == ("Airbnb paid earnings, tax withholding -31.75 EUR",)
    assert rows[cancelled.key].cancelled and rows[cancelled.key].payout == Decimal("50")
    assert rows[unpaid.key].payout == Decimal("190")
    assert rows[unpaid.key].remarks == (ledger.WORKED_OUT,)
    assert book.total[0].payout.amount == Decimal("405.25")
    assert store.invoice(paid)[0].amount == Decimal("200")


def test_airbnb_paid_earnings_refuses_a_partial_transfer(store, config, tmp_path):
    statement = tmp_path / "airbnb.csv"
    statement.write_text(
        "Type,Confirmation Code,Currency,Amount,Paid out,Reference code\n"
        "Payout,,EUR,,200.00,batch-one\n"
        "Reservation,HMSYNTH001,EUR,190.00,,\n",
        encoding="utf-8",
    )
    with pytest.raises(RentalkitError, match="does not match its transactions"):
        build(store, config.model_copy(update={"airbnb_earnings_csv": statement}))


# ------------------------------------------------------------------ A. one row per stay


def test_a_row_holds_the_stay_and_the_sums_of_its_money_lines(store, config) -> None:
    booked = stay(1, *AUGUST, guests=3).model_copy(update={"children": 1, "infants": 1})
    store.upsert_reservations([booked])
    store.save_invoice(booked, [*full(), line("other", "-5.00"), line("tax", "2.50")])
    row = only(build(store, config))
    assert (row.code, row.channel, row.arrival, row.departure, row.nights) == (
        "HMSYNTH001", "airbnb", date(2026, 8, 1), date(2026, 8, 5), 4)
    assert (row.guest_name, row.country) == ("Blake Sample", "DE")
    assert (row.adults, row.children, row.infants, row.guests) == (3, 1, 1, 4)
    assert (row.accommodation, row.cleaning_fee, row.other, row.taxes, row.platform_fee) == (
        Decimal("500.00"), Decimal("120.00"), Decimal("-15.00"), Decimal("12.50"),
        Decimal("-18.60"))
    assert (row.payout, row.currency, row.remarks) == (Decimal("601.40"), "EUR", ())
    assert row.month == "2026-08" and row.money_stored and not row.cancelled
    assert all(isinstance(getattr(row, name), Decimal | None) for name in MONEY)


def test_the_register_and_the_documents_are_counted_and_nothing_more(
        store, config, secrets) -> None:
    booked = stay(1, *AUGUST)
    store.upsert_reservations([booked, stay(2, date(2026, 8, 10), date(2026, 8, 12))])
    vault = Vault(config.docs_dir, secrets)
    for given in ("Alex", "Blake"):
        guest_service.save_guest(store, vault, booked.key, Guest(
            surname="Example", given_names=given, document_number="SYNTH123456"))
    documents.add_document(store, vault, booked, PNG)
    rows = by_code(build(store, config))
    assert (rows["HMSYNTH001"].registered, rows["HMSYNTH001"].documents) == (2, 1)
    assert (rows["HMSYNTH002"].registered, rows["HMSYNTH002"].documents) == (0, 0)
    assert rows["HMSYNTH001"].documents == len(store.documents(booked.key))
    # Neither the file nor the JSON holds anything of a document or of the register.
    for text in (ledger.to_csv(build(store, config)), ledger.to_json(build(store, config))):
        assert "SYNTH123456" not in text and "Example,Alex" not in text
        assert "sha" not in text.lower() and ".png" not in text


def test_a_stay_without_money_lines_is_blank_and_says_so(store, config) -> None:
    store.upsert_reservations([stay(1, *AUGUST)])
    book = build(store, config)
    row = only(book)
    assert all(getattr(row, name) is None for name in MONEY)
    assert row.remarks == (ledger.NOT_READ,) == ("money not read yet",)
    assert not row.money_stored and book.unread == 1
    total = book.total[0]
    assert all(getattr(total, name) == ledger.Sum(None, 0) for name in MONEY)
    assert (total.stays, total.rows) == (1, 1)
    written = cells(book)[0]
    assert all(written[name] == "" for name in MONEY)
    assert all(found[name] is None for found in json.loads(ledger.to_json(book))["rows"]
               for name in MONEY)
    assert "0" not in {written[name] for name in MONEY}


def test_a_column_without_a_line_of_its_kind_is_blank_not_zero(store, config) -> None:
    booked = stay(1, *AUGUST)
    store.upsert_reservations([booked])
    store.save_invoice(booked, [line("payout", "601.40")])
    row = only(build(store, config))
    assert row.payout == Decimal("601.40") and row.money_stored
    assert (row.accommodation, row.cleaning_fee, row.other, row.taxes, row.platform_fee) == (
        None, None, None, None, None)
    assert row.remarks == ()


def test_an_amount_of_zero_that_is_stored_is_a_zero(store, config) -> None:
    booked = stay(1, *AUGUST)
    store.upsert_reservations([booked])
    store.save_invoice(booked, [line("tax", "0.00"), line("payout", "0.00")])
    book = build(store, config)
    row = only(book)
    assert row.payout == Decimal("0") and row.payout is not None and row.taxes == Decimal("0")
    assert cells(book)[0]["payout"] == "0.00"
    assert book.total[0].payout == ledger.Sum(Decimal("0"), 1)


def test_the_payout_is_worked_out_from_the_charges_when_no_payout_line_is_stored(
        store, config) -> None:
    booked = stay(1, *AUGUST)
    store.upsert_reservations([booked])
    store.save_invoice(booked, [line("accommodation", "500.00"), line("cleaning", "120.00"),
                                line("host_fee", "-18.60"), line("payment", "620.00")])
    row = only(build(store, config))
    # What was paid in is no charge: it is not added.
    assert row.payout == Decimal("601.40")
    assert row.remarks == (ledger.WORKED_OUT,) == ("payout worked out from the lines",)


def test_payments_alone_give_no_payout(store, config) -> None:
    booked = stay(1, *AUGUST)
    store.upsert_reservations([booked])
    store.save_invoice(booked, [line("payment", "620.00")])
    row = only(build(store, config))
    assert row.payout is None and row.remarks == (ledger.NO_PAYOUT,) and row.money_stored


def test_lines_of_one_stay_in_two_currencies_are_not_added(store, config) -> None:
    booked = stay(1, *AUGUST)
    store.upsert_reservations([booked])
    store.save_invoice(booked, [line("accommodation", "500.00", "EUR"),
                                line("payout", "480.00", "CHF")])
    row = only(build(store, config))
    assert all(getattr(row, name) is None for name in MONEY)
    assert row.remarks == (ledger.MIXED,) and row.currency == "EUR"


def test_what_the_guest_paid_is_shown_only_where_the_listing_says_so(store, config) -> None:
    told = stay(1, *AUGUST, money={"payout": "601.40", "guest": "620.00"})
    untold = stay(2, date(2026, 8, 10), date(2026, 8, 12), money={"payout": "300.00"})
    elsewhere = stay(3, date(2026, 8, 20), date(2026, 8, 22), backend="other",
                     money={"guest": "410.00"})
    store.upsert_reservations([told, untold, elsewhere])
    rows = by_code(build(store, config, backend=ListingBackend()))
    assert rows["HMSYNTH001"].guest_paid == Decimal("620.00")
    assert rows["HMSYNTH002"].guest_paid is None and rows["HMSYNTH003"].guest_paid is None
    # `Reservation.total_price` is no substitute: a backend that does not say what the
    # guest paid leaves the column blank, and so does a reading without a backend.
    assert told.total_price == Decimal("620.00")
    for backend in (FakeBackend(), None):
        assert all(row.guest_paid is None
                   for row in build(store, config, backend=backend).rows)


def test_only_confirmed_stays_are_listed(store, config) -> None:
    store.upsert_reservations([
        stay(1, *AUGUST),
        stay(2, date(2026, 8, 6), date(2026, 8, 8), status=ReservationStatus.request),
        stay(3, date(2026, 8, 9), date(2026, 8, 11), status=ReservationStatus.blocked),
        stay(4, date(2026, 8, 12), date(2026, 8, 14), status=ReservationStatus.cancelled)])
    assert [row.code for row in build(store, config).rows] == ["HMSYNTH001"]


def test_a_cancelled_booking_is_listed_only_when_a_payout_is_stored_for_it(
        store, config) -> None:
    kept = stay(1, date(2026, 8, 20), date(2026, 8, 24))
    paid = stay(2, date(2026, 8, 2), date(2026, 8, 6), status=ReservationStatus.cancelled)
    nothing = stay(3, date(2026, 8, 8), date(2026, 8, 9), status=ReservationStatus.cancelled)
    refunded = stay(4, date(2026, 8, 10), date(2026, 8, 12),
                    status=ReservationStatus.cancelled)
    charges = stay(5, date(2026, 8, 14), date(2026, 8, 15),
                   status=ReservationStatus.cancelled)
    store.upsert_reservations([kept, paid, nothing, refunded, charges])
    store.save_invoice(kept, full())
    store.save_invoice(paid, [line("payout", "150.00")])
    store.save_invoice(refunded, [line("accommodation", "300.00"), line("payout", "0.00")])
    store.save_invoice(charges, [line("accommodation", "300.00")])  # no payout line at all
    book = build(store, config)
    # After the confirmed stays of its month, whatever its dates.
    assert [(row.code, row.cancelled) for row in book.rows] == [
        ("HMSYNTH001", False), ("HMSYNTH002", True)]
    row = book.rows[1]
    assert row.remarks == (ledger.CANCELLED_PAID,) == ("cancelled, paid out",)
    assert row.payout == Decimal("150.00")
    total = only_total(book)
    # It counts in the money, not in the stays, the nights and the guests.
    assert (total.stays, total.nights, total.guests, total.rows) == (1, 4, 2, 2)
    assert total.payout == ledger.Sum(Decimal("751.40"), 2)
    assert ledger.coverage(total, ["payout", "accommodation"]) == [
        "accommodation: 1 of 2 rows"]
    assert any("1 cancelled booking(s) have a payout stored" in note for note in book.notes)


def only_total(book: ledger.Ledger) -> ledger.LedgerTotal:
    assert len(book.total) == 1
    return book.total[0]


def test_a_booking_two_channel_managers_listed_is_one_row_and_keeps_its_money(
        store, config) -> None:
    before = stay(1, *AUGUST, backend="other")
    store.upsert_reservations([before])
    store.save_invoice(before, full())
    store.upsert_reservations([stay(1, *AUGUST, backend="fake").model_copy(
        update={"backend_id": "new-1"})])
    row = only(build(store, config))
    assert (row.code, row.payout, row.money_stored) == ("HMSYNTH001", Decimal("601.40"), True)
    assert ledger.pending(store, "fake", YEAR) == ([], 0)


def test_two_currencies_are_never_added(store, config) -> None:
    euro = stay(1, *AUGUST)
    franc = stay(2, date(2026, 8, 10), date(2026, 8, 14), currency="CHF")
    later = stay(3, date(2026, 9, 1), date(2026, 9, 3), currency="CHF")
    store.upsert_reservations([euro, franc, later])
    store.save_invoice(euro, full("601.40"))
    store.save_invoice(franc, full("700.00", "CHF"))
    store.save_invoice(later, full("200.00", "CHF"))
    book = build(store, config)
    assert [(total.label, total.currency, total.stays, total.payout.amount)
            for total in book.months] == [
        ("2026-08", "CHF", 1, Decimal("700.00")), ("2026-08", "EUR", 1, Decimal("601.40")),
        ("2026-09", "CHF", 1, Decimal("200.00"))]
    assert [(total.label, total.currency, total.stays, total.payout)
            for total in book.total] == [
        ("2026", "CHF", 2, ledger.Sum(Decimal("900.00"), 2)),
        ("2026", "EUR", 1, ledger.Sum(Decimal("601.40"), 1))]
    assert (book.stays, book.nights) == (3, 10)
    assert book.currency_notes == (
        "The stays of 2026 are in CHF and EUR. Amounts of different currencies are never "
        "added: each currency has its own totals.",)
    assert build(store, config, ledger.month_period("2026-09")).currency_notes == ()


# --------------------------------------------------------------- B. period and totals


def test_a_period_is_a_year_a_month_or_two_days(monkeypatch) -> None:
    year = ledger.year_period(2026)
    assert (year.first, year.last, year.label, year.option) == (
        date(2026, 1, 1), date(2026, 12, 31), "2026", "--year 2026")
    month = ledger.month_period("2028-02")
    assert (month.first, month.last, month.label, month.option) == (
        date(2028, 2, 1), date(2028, 2, 29), "2028-02", "--month 2028-02")
    days = ledger.dates_period(date(2026, 1, 1), date(2026, 6, 30))
    assert (days.first, days.last, days.label, days.option) == (
        date(2026, 1, 1), date(2026, 6, 30), "2026-01-01 to 2026-06-30",
        "--from 2026-01-01 --to 2026-06-30")
    assert ledger.dates_period(date(2026, 3, 3), date(2026, 3, 3)).first == date(2026, 3, 3)
    monkeypatch.setattr(Config, "today", lambda self: date(2027, 1, 1))
    assert ledger.default_period(Config()).label == "2027"


@pytest.mark.parametrize("make, said", [
    (lambda: ledger.year_period(0), "is not a year"),
    (lambda: ledger.year_period(12026), "is not a year"),
    (lambda: ledger.month_period("2026-13"), "is not a month written as YYYY-MM"),
    (lambda: ledger.month_period("August"), "is not a month written as YYYY-MM"),
    (lambda: ledger.dates_period(date(2026, 6, 30), date(2026, 1, 1)),
     "the period ends on 2026-01-01, before it begins on 2026-06-30"),
])
def test_a_period_that_is_none_is_refused(make, said) -> None:
    with pytest.raises(RentalkitError, match=said):
        make()


def test_the_days_of_a_period_are_inclusive(store, config) -> None:
    store.upsert_reservations([
        stay(1, date(2026, 3, 1), date(2026, 3, 4)), stay(2, date(2026, 3, 31), date(2026, 4, 2)),
        stay(3, date(2026, 2, 28), date(2026, 3, 1)), stay(4, date(2026, 4, 1), date(2026, 4, 3))])
    period = ledger.dates_period(date(2026, 3, 1), date(2026, 3, 31))
    assert [row.code for row in build(store, config, period).rows] == [
        "HMSYNTH001", "HMSYNTH002"]
    assert [row.code for row in build(store, config, period, by="departure").rows] == [
        "HMSYNTH003", "HMSYNTH001"]


def test_a_stay_over_the_turn_of_a_month_and_of_a_year_falls_where_its_date_says(
        store, config) -> None:
    month = stay(1, date(2026, 8, 30), date(2026, 9, 2))
    year = stay(2, date(2025, 12, 29), date(2026, 1, 2))
    store.upsert_reservations([month, year])
    by_arrival = build(store, config)
    assert [(row.code, row.month) for row in by_arrival.rows] == [("HMSYNTH001", "2026-08")]
    by_departure = build(store, config, by="departure")
    assert [(row.code, row.month) for row in by_departure.rows] == [
        ("HMSYNTH002", "2026-01"), ("HMSYNTH001", "2026-09")]
    assert [total.label for total in by_departure.months] == ["2026-01", "2026-09"]
    before = build(store, config, ledger.year_period(2025))
    assert [(row.code, row.month) for row in before.rows] == [("HMSYNTH002", "2025-12")]
    assert build(store, config, ledger.year_period(2025), by="departure").rows == ()
    # The nights are the stay's own, not cut at the turn.
    assert by_departure.rows[0].nights == 4 and by_departure.total[0].nights == 7
    assert ledger.years(store) == [2025, 2026]
    assert ledger.years(store, by="departure") == [2026]


def test_only_arrival_and_departure_decide(store, config) -> None:
    for call in (lambda: build(store, config, by="overlap"),
                 lambda: ledger.years(store, by="overlap"),
                 lambda: ledger.pending(store, "fake", YEAR, by="overlap")):
        with pytest.raises(RentalkitError, match="by is one of arrival, departure"):
            call()


def test_a_month_has_its_total_and_a_sum_says_how_many_rows_it_covers(store, config) -> None:
    first = stay(1, *AUGUST, guests=2)
    second = stay(2, date(2026, 8, 10), date(2026, 8, 12), guests=4)
    third = stay(3, date(2026, 8, 20), date(2026, 8, 21), guests=1)
    autumn = stay(4, date(2026, 10, 1), date(2026, 10, 8), guests=2)
    store.upsert_reservations([first, second, third, autumn])
    store.save_invoice(first, full("601.40"))
    store.save_invoice(second, [line("payout", "298.60")])
    store.save_invoice(autumn, full("1000.00"))
    book = build(store, config)
    assert [total.label for total in book.months] == ["2026-08", "2026-10"]
    august, october = book.months
    assert (august.stays, august.nights, august.guests, august.rows) == (3, 7, 7, 3)
    assert august.payout == ledger.Sum(Decimal("900.00"), 2)
    assert august.accommodation == ledger.Sum(Decimal("500.00"), 1)
    assert august.guest_paid == ledger.Sum(None, 0)
    assert (october.stays, october.nights, october.guests) == (1, 7, 2)
    total = only_total(book)
    assert (total.label, total.stays, total.nights, total.guests, total.rows) == (
        "2026", 4, 14, 9, 4)
    assert total.payout == ledger.Sum(Decimal("1900.00"), 3)
    assert ledger.coverage(august, ["payout", "accommodation"]) == [
        "payout: 2 of 3 stays", "accommodation: 1 of 3 stays"]
    assert ledger.coverage(october, MONEY[1:7]) == []
    assert [row.code for row in book.of_month("2026-08")] == [
        "HMSYNTH001", "HMSYNTH002", "HMSYNTH003"]
    assert book.unread == 1
    assert book.notes[0] == (
        "1 stay(s) have no money lines stored: their money fields are blank, not zero. "
        "`rentalkit ledger --year 2026 --refresh` reads them from the platform, at most 50 "
        "stays in one run.")


def test_a_period_without_a_stay_has_no_row_and_no_total(store, config) -> None:
    store.upsert_reservations([stay(1, *AUGUST)])
    book = build(store, config, ledger.month_period("2026-07"))
    assert (book.rows, book.months, book.total, book.notes) == ((), (), (), ())
    assert (book.stays, book.nights, book.unread) == (0, 0, 0)
    assert ledger.no_stay(book.period, "arrival") == (
        "No confirmed stay arrives in 2026-07: the ledger of that period is empty.")
    assert ledger.no_stay(ledger.dates_period(date(2026, 1, 1), date(2026, 1, 31)),
                          "departure") == (
        "No confirmed stay ends from 2026-01-01 to 2026-01-31: the ledger of that period "
        "is empty.")


# --------------------------------------------------------------------- the file


def test_the_file_has_one_fixed_header_a_row_for_each_stay_and_no_total(store, config) -> None:
    first = stay(1, *AUGUST)
    second = stay(2, date(2026, 9, 1), date(2026, 9, 3))
    store.upsert_reservations([first, second])
    store.save_invoice(first, full())
    text = ledger.to_csv(build(store, config))
    lines = text.splitlines()
    assert lines[0] == ",".join(ledger.CSV_HEADER)
    assert len(lines) == 3 and "total" not in text
    assert lines[1] == ("HMSYNTH001,airbnb,2026-08-01,2026-08-05,4,Blake Sample,DE,2,0,,2,0,0,"
                        ",500.00,120.00,-10.00,10.00,-18.60,601.40,,,EUR,")
    assert lines[2] == ("HMSYNTH002,airbnb,2026-09-01,2026-09-03,2,Casey Specimen,DE,2,0,,2,0,"
                        "0,,,,,,,,,,EUR,money not read yet")
    # The same columns whatever is stored: an empty ledger is the header alone.
    assert ledger.to_csv(build(store, config, ledger.year_period(2030))) == lines[0] + "\n"


def test_without_names_the_name_is_in_neither_the_file_nor_the_json(store, config) -> None:
    store.upsert_reservations([stay(1, *AUGUST)])
    book = build(store, config)
    assert "Blake Sample" in ledger.to_csv(book) and "Blake Sample" in ledger.to_json(book)
    text = ledger.to_csv(book, names=False)
    assert text.splitlines()[0] == ",".join(
        name for name in ledger.CSV_HEADER if name != "guest_name")
    assert ledger.csv_header(names=False) == tuple(text.splitlines()[0].split(","))
    for hidden in (text, ledger.to_json(book, names=False)):
        assert "Blake" not in hidden and "guest_name" not in hidden


def test_a_text_cell_is_never_a_formula_and_a_negative_amount_stays_a_number(
        store, config) -> None:
    booked = stay(1, *AUGUST, name="=HYPERLINK(\"http://synthetic.invalid\")")
    other = stay(2, date(2026, 8, 10), date(2026, 8, 12), name="@Alex +Example")
    store.upsert_reservations([booked, other])
    store.save_invoice(booked, [line("other", "-10.00"), line("payout", "-25.50")])
    rows = cells(build(store, config))
    assert rows[0]["guest_name"] == "'=HYPERLINK(\"http://synthetic.invalid\")"
    assert rows[1]["guest_name"] == "'@Alex +Example"
    assert (rows[0]["other"], rows[0]["payout"]) == ("-10.00", "-25.50")


def test_the_json_holds_rows_months_total_and_notes(store, config) -> None:
    booked = stay(1, *AUGUST)
    store.upsert_reservations([booked, stay(2, date(2026, 9, 1), date(2026, 9, 3))])
    store.save_invoice(booked, full())
    found = json.loads(ledger.to_json(build(store, config)))
    assert set(found) >= {"period", "rows", "months", "total", "notes", "currency_notes"}
    assert found["period"] == {"label": "2026", "from": "2026-01-01", "to": "2026-12-31",
                               "by": "arrival"}
    assert [row["code"] for row in found["rows"]] == ["HMSYNTH001", "HMSYNTH002"]
    assert found["rows"][0]["payout"] == "601.40" and found["rows"][1]["payout"] is None
    assert found["rows"][1]["remarks"] == ["money not read yet"]
    assert [month["label"] for month in found["months"]] == ["2026-08", "2026-09"]
    assert found["months"][1]["payout"] == {"amount": None, "rows": 0}
    assert found["total"][0]["payout"] == {"amount": "601.40", "rows": 1}
    assert (found["total"][0]["stays"], found["total"][0]["rows"]) == (2, 2)
    assert found["notes"] and "money lines" in found["notes"][0]
