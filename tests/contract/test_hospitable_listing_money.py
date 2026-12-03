"""The money of a stay as Hospitable's reservation listing carries it: the lines the
answer about one reservation gives for the same data, read with no further request. The
other two adapters have no such way. All data here is synthetic."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx
import pytest
import respx

from rentalkit.backends.base import ListsInvoices, guest_total, invoice_from_listing
from rentalkit.config import Config
from rentalkit.models import InvoiceKind, InvoiceLine, Reservation, ReservationStatus
from rentalkit.services import ledger, reservations
from rentalkit.store import Store

from .harness import HARNESSES, HospitableHarness, fixture

HOSP = HospitableHarness.base
YEAR = (date(2027, 1, 1), date(2027, 12, 31))
REVENUE = [InvoiceLine(kind=InvoiceKind.payout, description="Host revenue",
                       amount=Decimal("601.40"), currency="EUR")]


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def listed_with(financials: object) -> Reservation:
    """The fixture's stay with this in the place of its financials."""
    return Reservation(
        backend="hospitable", backend_id=HospitableHarness.r1_id, airbnb_code="HMSYNTH001",
        status=ReservationStatus.confirmed, arrival=date(2027, 3, 10),
        departure=date(2027, 3, 14), raw={"financials": financials})


def test_which_backends_read_money_from_their_listing() -> None:
    assert {name: isinstance(make().backend(), ListsInvoices)
            for name, make in HARNESSES.items()} == {
        "beds24": False, "hospitable": True, "hostex": True, "smoobu": False}
    for name in ("beds24", "smoobu"):
        backend = HARNESSES[name]().backend()
        booked = listed_with({"host": {"revenue": {"amount": 60140}}}).model_copy(
            update={"backend": name})
        assert invoice_from_listing(backend, booked) == []
        assert guest_total(backend, booked) is None


def test_the_listing_gives_the_lines_the_answer_about_one_reservation_gives(router) -> None:
    h = HospitableHarness()
    h.invoice(router)
    backend = h.backend()
    asked = backend.get_invoice(h.r1_id)
    assert [(found.kind.value, found.amount) for found in asked] == [
        ("accommodation", Decimal("500.00")), ("cleaning", Decimal("120.00")),
        ("host_fee", Decimal("-18.60")), ("payout", Decimal("601.40"))]
    financials = fixture("hospitable", "reservation_financials.json")["data"]["financials"]
    booked = listed_with(financials)
    assert backend.invoice_from_listing(booked) == asked
    assert invoice_from_listing(backend, booked) == asked
    assert backend.guest_total(booked) == Decimal("620.00")


def test_the_listing_of_the_fixture_gives_the_revenue_and_what_the_guest_paid(router) -> None:
    h = HospitableHarness()
    h.reservations(router)
    backend = h.backend()
    found = {item.airbnb_code: item for item in backend.list_reservations(*YEAR)}
    assert backend.invoice_from_listing(found["HMSYNTH001"]) == REVENUE
    assert backend.guest_total(found["HMSYNTH001"]) == Decimal("620.00")


def test_the_sync_stores_the_listed_money_with_no_further_request(router) -> None:
    h = HospitableHarness()
    listing = h.reservations(router)
    one = h.invoice(router)
    backend = h.backend()
    store = Store(":memory:")
    assert reservations.sync_reservations(backend, store, *YEAR) == 3
    stored = {item.airbnb_code: store.invoice(item) for item in store.reservations()}
    assert stored["HMSYNTH001"] == REVENUE
    assert stored["HMSYNTH003"][0].amount == Decimal("431.90")
    assert stored["HMSYNTH002"] == []  # cancelled in the listing: nothing is stored
    assert listing.call_count == 2 and not one.called
    assert all(call.request.url.path.endswith("/reservations") for call in router.calls)

    book = ledger.build(store, Config(), ledger.year_period(2027), backend=backend,
                        today=date(2027, 12, 31))
    assert [(row.code, row.payout, row.guest_paid, row.remarks) for row in book.rows] == [
        ("HMSYNTH001", Decimal("601.40"), Decimal("620.00"), ()),
        ("HMSYNTH003", Decimal("431.90"), Decimal("450.50"), ())]
    # The listing names the revenue only: what it does not name is blank, not zero.
    assert book.rows[0].accommodation is None and book.rows[0].platform_fee is None


def test_stays_stored_before_are_filled_from_what_the_listing_had_returned(router) -> None:
    h = HospitableHarness()
    h.reservations(router)
    one = h.invoice(router)
    backend = h.backend()
    store = Store(":memory:")
    # As a database of the published version: the stays with their listing data, no lines.
    store.upsert_reservations(backend.list_reservations(*YEAR))
    assert all(store.invoice(item) == [] for item in store.reservations())
    calls = len(router.calls)
    assert ledger.fill_from_stored(backend, store) == 2
    assert len(router.calls) == calls and not one.called
    stored = {item.airbnb_code: store.invoice(item) for item in store.reservations()}
    assert stored["HMSYNTH001"] == REVENUE and stored["HMSYNTH002"] == []


def test_a_guest_total_that_the_listing_does_not_name_is_not_taken_from_the_revenue(
        router) -> None:
    h = HospitableHarness()
    entry = dict(fixture("hospitable", "reservations_p1.json")["data"][0])
    entry["financials"] = {"currency": "EUR", "host": {"revenue": {"amount": 60140}}}
    router.get(f"{HOSP}/reservations").mock(
        return_value=httpx.Response(200, json={"data": [entry]}))
    backend = h.backend()
    booked = backend.list_reservations(*YEAR)[0]
    # The adapter fills the reservation's total with the revenue then: the ledger must
    # not show that as what the guest paid.
    assert booked.total_price == Decimal("601.40")
    assert backend.guest_total(booked) is None
    assert backend.invoice_from_listing(booked) == REVENUE
    other = listed_with({"currency": "EUR", "guest": {
        "total_price": {"amount": 70000, "currency": "USD"}}, "host": {}})
    assert backend.guest_total(other) is None


@pytest.mark.parametrize("financials", [
    None, "none", [], {}, {"host": None}, {"host": []}, {"currency": "EUR", "host": {}},
    {"host": {"guest_fees": "none", "taxes": [None, "x"], "revenue": None}},
])
def test_a_listing_without_usable_financials_gives_no_line(financials) -> None:
    backend = HospitableHarness().backend()
    booked = listed_with(financials)
    assert backend.invoice_from_listing(booked) == []
    assert backend.guest_total(booked) is None
