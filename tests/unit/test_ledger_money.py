"""Keeping the money lines current: the sync stores what a listing carries, the stays
stored before get theirs once from the stored listing data, and `refresh` asks the
platform for the rest, a bounded number at a time. All data here is synthetic."""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

from rentalkit.backends.base import ListsInvoices, guest_total, invoice_from_listing
from rentalkit.config import Config
from rentalkit.errors import AuthError, NotSupportedError, RateLimitError
from rentalkit.models import ReservationStatus
from rentalkit.services import invoices, ledger, reservations
from rentalkit.services import sync as sync_service
from rentalkit.services.documents import Vault
from rentalkit.store import Store
from tests.fakes import FakeBackend
from tests.unit.ledger_harness import TODAY, ListingBackend, full, line, stay

YEAR = ledger.year_period(2026)
WINDOW = (date(2026, 1, 1), date(2026, 12, 31))
AUGUST = (date(2026, 8, 1), date(2026, 8, 5))


def _config() -> Config:
    return Config()


def payout(amount: str) -> list:
    return [line("payout", amount)]


def many(count: int, **more) -> list:
    """Stays of two nights, one after the other from the first of January."""
    start = date(2026, 1, 1)
    return [stay(number, start + timedelta(days=3 * number),
                 start + timedelta(days=3 * number + 2), **more)
            for number in range(1, count + 1)]


# ---------------------------------------------------------------------- the sync


def test_the_optional_way_is_next_to_the_protocol_not_in_it() -> None:
    assert isinstance(ListingBackend(), ListsInvoices)
    plain = FakeBackend()
    assert not isinstance(plain, ListsInvoices)
    booked = stay(1, *AUGUST, money={"payout": "601.40", "guest": "620.00"})
    assert invoice_from_listing(plain, booked) == [] and guest_total(plain, booked) is None
    assert invoice_from_listing(ListingBackend(), booked) == payout("601.40")
    # A reservation another channel manager listed is not read with this one's rules.
    other = booked.model_copy(update={"backend": "other"})
    assert invoice_from_listing(ListingBackend(), other) == []
    assert guest_total(ListingBackend(), other) is None and guest_total(None, booked) is None


def test_the_sync_stores_the_lines_of_the_listing_and_asks_nothing_more(store) -> None:
    backend = ListingBackend()
    first = stay(1, *AUGUST, money={"accommodation": "500.00", "payout": "601.40"})
    second = stay(2, date(2026, 8, 10), date(2026, 8, 12), money={"payout": "300.00"})
    bare = stay(3, date(2026, 8, 20), date(2026, 8, 22))  # a listing without money
    backend.reservations = [first, second, bare]
    assert reservations.sync_reservations(backend, store, *WINDOW) == 3
    assert store.invoice(first) == [line("accommodation", "500.00"), *payout("601.40")]
    assert store.invoice(second) == payout("300.00")
    assert store.invoice(bare) == []
    assert backend.asked == []
    rows = {row.code: row for row in ledger.build(store, _config(), YEAR, today=TODAY).rows}
    assert rows["HMSYNTH001"].payout == Decimal("601.40")
    assert rows["HMSYNTH003"].remarks == ("money not read yet",)


def test_a_backend_whose_listing_carries_no_money_stores_nothing_and_asks_nothing(
        store) -> None:
    class Counting(FakeBackend):
        asked = 0

        def get_invoice(self, reservation_id: str) -> list:
            type(self).asked += 1
            return super().get_invoice(reservation_id)

    backend = Counting()
    booked = stay(1, *AUGUST, money={"payout": "601.40"})
    backend.reservations = [booked]
    assert reservations.sync_reservations(backend, store, *WINDOW) == 1
    assert store.invoice(booked) == [] and Counting.asked == 0


def test_the_whole_sync_stores_them_too(store, config, secrets) -> None:
    backend = ListingBackend()
    arrival = config.today() + timedelta(days=10)
    booked = stay(1, arrival, arrival + timedelta(days=3), money={"payout": "450.00"})
    backend.reservations = [booked]
    report = sync_service.sync_all(backend, store, Vault(config.docs_dir, secrets), config)
    assert report.ok and report.reservations == 1
    assert store.invoice(booked) == payout("450.00") and backend.asked == []


def test_lines_are_replaced_as_a_whole_when_the_listing_gives_other_ones(store) -> None:
    backend = ListingBackend()
    booked = stay(1, *AUGUST, money={"accommodation": "500.00", "payout": "601.40"})
    backend.reservations = [booked]
    reservations.sync_reservations(backend, store, *WINDOW)
    backend.reservations = [stay(1, *AUGUST, money={"payout": "580.00"})]
    reservations.sync_reservations(backend, store, *WINDOW)
    assert store.invoice(booked) == payout("580.00")
    # A fuller reading from the platform stays when a later listing gives no money.
    store.save_invoice(booked, full())
    backend.reservations = [stay(1, *AUGUST)]
    reservations.sync_reservations(backend, store, *WINDOW)
    assert store.invoice(booked) == full()


def test_a_stay_found_cancelled_gets_the_lines_the_listing_gives_after_it(store) -> None:
    """A payout that was taken back with the cancellation does not stay in the ledger;
    one that the platform still reports does."""
    backend = ListingBackend()
    refunded = stay(1, *AUGUST, money={"payout": "601.40"})
    kept_half = stay(3, date(2026, 8, 20), date(2026, 8, 24), money={"payout": "400.00"})
    never = stay(2, date(2026, 8, 10), date(2026, 8, 12), money={"payout": "300.00"},
                 status=ReservationStatus.cancelled)
    backend.reservations = [refunded, kept_half, never]
    reservations.sync_reservations(backend, store, *WINDOW)
    assert store.invoice(never) == []  # cancelled when it was first seen: nothing stored
    backend.reservations = [
        stay(1, *AUGUST, money={"payout": "0.00"}, status=ReservationStatus.cancelled),
        stay(3, date(2026, 8, 20), date(2026, 8, 24), money={"payout": "200.00"},
             status=ReservationStatus.cancelled),
        never]
    reservations.sync_reservations(backend, store, *WINDOW)
    assert store.invoice(refunded) == payout("0.00")
    assert store.invoice(kept_half) == payout("200.00")
    assert store.invoice(never) == []
    book = ledger.build(store, _config(), YEAR, today=TODAY)
    assert [(row.code, row.payout, row.remarks) for row in book.rows] == [
        ("HMSYNTH003", Decimal("200.00"), ("cancelled, paid out",))]


def test_a_stay_found_cancelled_keeps_its_lines_when_the_listing_gives_none(store) -> None:
    backend = ListingBackend()
    booked = stay(1, *AUGUST, money={"payout": "601.40"})
    backend.reservations = [booked]
    reservations.sync_reservations(backend, store, *WINDOW)
    backend.reservations = [stay(1, *AUGUST, status=ReservationStatus.cancelled)]
    reservations.sync_reservations(backend, store, *WINDOW)
    assert store.invoice(booked) == payout("601.40")
    book = ledger.build(store, _config(), YEAR, today=TODAY)
    assert [(row.code, row.remarks) for row in book.rows] == [
        ("HMSYNTH001", ("cancelled, paid out",))]


# ------------------------------------------------- the stays stored before the ledger


def test_the_stays_stored_before_get_their_lines_once_from_the_stored_data(store) -> None:
    backend = ListingBackend()
    with_money = many(3, money={"payout": "200.00"})
    read_before = stay(10, *AUGUST, money={"payout": "1.00"})
    bare = stay(11, date(2026, 8, 10), date(2026, 8, 12))
    gone = stay(12, date(2026, 8, 20), date(2026, 8, 22), money={"payout": "300.00"},
                status=ReservationStatus.cancelled)
    elsewhere = stay(13, date(2026, 9, 1), date(2026, 9, 3), money={"payout": "300.00"},
                     backend="other")
    store.upsert_reservations([*with_money, read_before, bare, gone, elsewhere])
    store.save_invoice(read_before, full())

    assert ledger.fill_from_stored(backend, store) == 3
    assert backend.asked == []
    assert all(store.invoice(booked) == payout("200.00") for booked in with_money)
    assert store.invoice(read_before) == full()  # what was read is not overwritten
    assert store.invoice(bare) == store.invoice(gone) == store.invoice(elsewhere) == []
    assert [record["detail"] for record in store.audit_actions(ledger.FILL_ACTION)] == [
        {"stays": 3}]

    # Once: a second reading of the ledger does not go through the stays again.
    late = stay(14, date(2026, 10, 1), date(2026, 10, 3), money={"payout": "90.00"})
    store.upsert_reservations([late])
    assert ledger.fill_from_stored(backend, store) == 0
    assert store.invoice(late) == []
    assert len(store.audit_actions(ledger.FILL_ACTION)) == 1


def test_a_backend_without_money_in_its_listing_fills_nothing(store) -> None:
    booked = stay(1, *AUGUST, money={"payout": "601.40"})
    store.upsert_reservations([booked])
    assert ledger.fill_from_stored(FakeBackend(), store) == 0
    assert store.invoice(booked) == [] and store.audit_actions(ledger.FILL_ACTION) == []
    # It is not marked as done: an adapter that learns to read its listing still fills.
    assert store.get_meta(ledger.FILLED, "fake") is None
    assert ledger.fill_from_stored(ListingBackend(), store) == 1
    assert store.get_meta(ledger.FILLED, "fake") == "1"


# ------------------------------------------------------------------------ refresh


def test_refresh_reads_the_stays_of_the_period_that_have_no_lines(store) -> None:
    backend = ListingBackend()
    unread = stay(1, *AUGUST)
    stored = stay(2, date(2026, 8, 10), date(2026, 8, 12))
    gone = stay(3, date(2026, 8, 20), date(2026, 8, 22), status=ReservationStatus.cancelled)
    asked_for = stay(4, date(2026, 8, 25), date(2026, 8, 27),
                     status=ReservationStatus.request)
    next_year = stay(5, date(2027, 1, 2), date(2027, 1, 5))
    store.upsert_reservations([unread, stored, gone, asked_for, next_year])
    store.save_invoice(stored, payout("111.00"))

    result = ledger.refresh(backend, store, YEAR)
    assert backend.asked == ["1"]
    assert result == ledger.Refresh(read=1, empty=(), failed=(), left=0, elsewhere=0)
    assert result.sentences() == ["Read the money of 1 stay(s)."]
    assert store.invoice(unread) == FakeBackend().get_invoice("1")
    assert store.invoice(stored) == payout("111.00")  # not read again
    assert store.invoice(next_year) == []
    again = ledger.refresh(backend, store, YEAR)
    assert again.sentences() == ["No stay of the period is waiting for its money to be read."]
    assert backend.asked == ["1"]


def test_refresh_goes_the_way_of_the_invoice_export(store, monkeypatch) -> None:
    store.upsert_reservations([stay(1, *AUGUST)])
    seen = []
    real = invoices.read

    def watched(backend, store, stays):
        seen.append([item.key for item in stays])
        return real(backend, store, stays)

    monkeypatch.setattr(invoices, "read", watched)
    ledger.refresh(ListingBackend(), store, YEAR)
    assert seen == [["HMSYNTH001"]]
    # And the export reads through the same function.
    records = invoices.collect(ListingBackend(), store, *WINDOW)
    assert seen == [["HMSYNTH001"], ["HMSYNTH001"]] and len(records) == 1


def test_one_run_reads_at_most_fifty_stays_and_says_how_many_are_left(store) -> None:
    assert ledger.MAX_REFRESH == 50
    backend = ListingBackend()
    store.upsert_reservations(many(53))
    first = ledger.refresh(backend, store, YEAR)
    assert (first.read, first.left) == (50, 3) and len(backend.asked) == 50
    assert first.sentences() == [
        "Read the money of 50 stay(s).",
        "3 stay(s) are left: one run reads at most 50, so run it again."]
    second = ledger.refresh(backend, store, YEAR)
    assert (second.read, second.left) == (3, 0) and len(backend.asked) == 53
    assert len(set(backend.asked)) == 53
    assert ledger.build(store, _config(), YEAR, today=TODAY).unread == 0


def test_a_stay_that_fails_is_counted_and_named_and_the_others_are_read(store, caplog) -> None:
    backend = ListingBackend()
    backend.failing = {"2"}
    stays = many(3)
    store.upsert_reservations(stays)
    result = ledger.refresh(backend, store, YEAR)
    assert (result.read, result.failed, result.left) == (2, ("HMSYNTH002",), 0)
    assert result.sentences() == ["Read the money of 2 stay(s).",
                                  "1 stay(s) could not be read: HMSYNTH002."]
    assert backend.asked == ["1", "2", "3"]
    assert store.invoice(stays[1]) == []
    row = ledger.build(store, _config(), YEAR, today=TODAY).rows[1]
    assert row.remarks == ("money not read yet",)
    # The next run tries it again.
    backend.failing = set()
    assert ledger.refresh(backend, store, YEAR).read == 1
    assert backend.asked == ["1", "2", "3", "2"]


def test_a_stay_the_platform_has_no_lines_for_is_named_and_not_asked_again(store) -> None:
    backend = ListingBackend()
    backend.silent = {"2"}
    store.upsert_reservations(many(3))
    result = ledger.refresh(backend, store, YEAR)
    assert (result.read, result.empty, result.failed, result.left) == (
        2, ("HMSYNTH002",), (), 0)
    assert result.sentences() == [
        "Read the money of 2 stay(s).",
        "The platform gave no money lines for 1 stay(s): HMSYNTH002."]
    book = ledger.build(store, _config(), YEAR, today=TODAY)
    row = book.rows[1]
    assert all(getattr(row, name) is None for name in ledger.MONEY_COLUMNS)
    assert row.remarks == ("the platform gave no money lines when it was asked",)
    assert book.unread == 0 and not row.money_stored
    assert any("For 1 stay(s) the platform gave no money lines" in note for note in book.notes)
    assert ledger.pending(store, "fake", YEAR) == ([], 0)
    assert ledger.refresh(backend, store, YEAR).sentences() == [
        "No stay of the period is waiting for its money to be read."]
    assert backend.asked == ["1", "2", "3"]
    # The export of the invoices asks about every stay of its period again.
    backend.silent = set()
    invoices.collect(backend, store, *WINDOW)
    assert ledger.build(store, _config(), YEAR, today=TODAY).rows[1].payout == Decimal("601.40")


def test_stays_that_failed_before_come_after_those_never_asked(store) -> None:
    backend = ListingBackend()
    backend.failing = {"1", "2"}
    store.upsert_reservations(many(4))
    first = ledger.refresh(backend, store, YEAR, limit=2)
    assert (first.read, first.failed, first.left) == (0, ("HMSYNTH001", "HMSYNTH002"), 2)
    second = ledger.refresh(backend, store, YEAR, limit=3)
    # The two never asked first, then the one that failed longest ago.
    assert backend.asked == ["1", "2", "3", "4", "1"]
    assert (second.read, second.failed, second.left) == (2, ("HMSYNTH001",), 1)
    third = ledger.refresh(backend, store, YEAR, limit=1)
    assert backend.asked[-1] == "2" and third.left == 1


@pytest.mark.parametrize("error", [AuthError("the token was rejected"),
                                   RateLimitError("still rate limited after 3 tries")])
def test_a_refused_login_and_a_rate_limit_stop_the_run_with_their_own_error(
        store, error) -> None:
    backend = ListingBackend()
    backend.stops_at = {"2": error}
    stays = many(3)
    store.upsert_reservations(stays)
    with pytest.raises(type(error), match=str(error)):
        ledger.refresh(backend, store, YEAR)
    assert backend.asked == ["1", "2"]
    assert store.invoice(stays[0]) and not store.invoice(stays[2])  # what was read stays
    backend.stops_at = {}
    assert ledger.refresh(backend, store, YEAR).read == 2


def test_a_backend_without_invoice_data_refuses_in_one_sentence(store) -> None:
    store.upsert_reservations([stay(1, *AUGUST)])
    with pytest.raises(NotSupportedError) as refused:
        ledger.refresh(ListingBackend(invoices=False), store, YEAR)
    assert str(refused.value) == "reading the money of the stays: not supported by fake"


def test_a_stay_another_channel_manager_listed_cannot_be_asked_about(store) -> None:
    backend = ListingBackend()
    store.upsert_reservations([stay(1, *AUGUST, backend="other"),
                               stay(2, date(2026, 8, 10), date(2026, 8, 12))])
    result = ledger.refresh(backend, store, YEAR)
    assert (result.read, result.elsewhere) == (1, 1) and backend.asked == ["2"]
    assert result.sentences()[-1] == (
        "1 stay(s) without money lines were listed by another channel manager and cannot "
        "be asked about here.")


def test_refresh_by_departure_takes_the_stays_that_end_in_the_period(store) -> None:
    backend = ListingBackend()
    store.upsert_reservations([stay(1, date(2025, 12, 29), date(2026, 1, 2)),
                               stay(2, date(2026, 12, 30), date(2027, 1, 3))])
    assert ledger.refresh(backend, store, YEAR, by="departure").read == 1
    assert backend.asked == ["1"]
    assert ledger.refresh(backend, store, YEAR).read == 1 and backend.asked == ["1", "2"]


def test_the_audit_record_of_a_run_holds_the_period_and_counts(store) -> None:
    backend = ListingBackend()
    backend.failing, backend.silent = {"1"}, {"2"}
    store.upsert_reservations(many(4))
    ledger.refresh(backend, store, YEAR, limit=3)
    assert [record["detail"] for record in store.audit_actions(ledger.REFRESH_ACTION)] == [
        {"period": "2026", "read": 1, "empty": 1, "failed": 1, "left": 1}]
    assert json.loads(store.get_meta(ledger.ASKED, "fake")) == {
        "HMSYNTH001": "failed", "HMSYNTH002": "none"}


def test_a_meta_value_that_is_no_list_of_stays_is_read_as_none(store) -> None:
    store.upsert_reservations([stay(1, *AUGUST)])
    for broken in ("not json", "[1, 2]", "null"):
        store.set_meta(ledger.ASKED, broken, "fake")
        assert [item.key for item in ledger.pending(store, "fake", YEAR)[0]] == ["HMSYNTH001"]


def test_many_codes_are_not_all_named() -> None:
    codes = tuple(f"HMSYNTH{number:03d}" for number in range(1, 14))
    said = ledger.Refresh(read=0, empty=(), failed=codes, left=0, elsewhere=0).sentences()
    assert said == ["Read the money of 0 stay(s).",
                    "13 stay(s) could not be read: " + ", ".join(codes[:10]) + " and 3 more."]


def test_a_store_on_disk_keeps_what_was_asked(tmp_path) -> None:
    path = tmp_path / "ledger.db"
    store = Store(path)
    backend = ListingBackend()
    backend.silent = {"1"}
    store.upsert_reservations([stay(1, *AUGUST)])
    ledger.refresh(backend, store, YEAR)
    store.close()
    again = Store(path)
    assert ledger.pending(again, "fake", YEAR) == ([], 0)
    again.close()
