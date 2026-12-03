"""The money of one stay: what the listing of Hospitable says about both sides, what
the stored money lines give where a platform says less, and the page that shows it.
All data here is synthetic."""

from __future__ import annotations

import html
import re
from datetime import date
from decimal import Decimal

import pytest
import respx
from fastapi.testclient import TestClient

from rentalkit.backends.base import ListsMoneyDetails, MoneyGroup, money_details
from rentalkit.models import InvoiceKind, InvoiceLine, Reservation
from rentalkit.services import money
from rentalkit.store import Store
from tests.contract.harness import HARNESSES, HospitableHarness
from tests.unit.exports_harness import Browser, browser
from tests.unit.ledger_harness import ListingBackend, full, line, stay

HOSTILE = '<script>alert("x")</script>'
FINANCIALS = {
    "currency": "EUR",
    "guest": {
        "accommodation": {"amount": 60800, "label": "152.00 x 4 nights",
                          "category": "Accommodation"},
        "fees": [{"amount": 6000, "label": "Cleaning fee", "category": "Guest fees"}],
        "discounts": [],
        "taxes": [{"amount": 1200, "label": "Tourist tax", "category": "Taxes"}],
        "adjustments": [],
        "total_price": {"amount": 68000, "label": "Total price"},
    },
    "host": {
        "accommodation": {"amount": 64000, "label": "Accommodation"},
        "accommodation_breakdown": [
            {"amount": 15000, "label": "2027-03-10"}, {"amount": 15000, "label": "2027-03-11"},
            {"amount": 17000, "label": "2027-03-12"}, {"amount": 17000, "label": "2027-03-13"}],
        "guest_fees": [{"amount": 6000, "label": "Cleaning fee"}],
        "host_fees": [{"amount": -1824, "label": "Host service fee"}],
        "discounts": [{"amount": -3200, "label": HOSTILE}],
        "adjustments": [],
        "taxes": [{"amount": 1200, "label": "Tourist tax"}],
        "revenue": {"amount": 66176, "label": "Revenue"},
    },
}


def booked(financials: object = FINANCIALS, number: int = 1) -> Reservation:
    made = stay(number, date(2027, 3, 10), date(2027, 3, 14), guests=3, backend="hospitable")
    return made.model_copy(update={"raw": {"financials": financials}})


def hospitable():
    return HospitableHarness().backend()


# ------------------------------------------------------------- what the listing says


def test_only_hospitable_breaks_the_money_of_a_stay_down() -> None:
    assert {name: isinstance(make().backend(), ListsMoneyDetails)
            for name, make in HARNESSES.items()} == {
        "beds24": False, "hospitable": True, "hostex": False, "smoobu": False}
    other = HARNESSES["smoobu"]().backend()
    assert money_details(other, booked().model_copy(update={"backend": "smoobu"})) is None
    assert money_details(other, booked()) is None, "a reservation another backend listed"
    assert money_details(None, booked()) is None


def test_both_sides_of_the_money_with_no_request() -> None:
    with respx.mock(assert_all_called=False) as router:
        found = money_details(hospitable(), booked())
        assert len(router.calls) == 0
    assert found is not None and found.currency == "EUR"
    host, guest = found.host, found.guest
    assert (host.total_label, host.total) == ("Net revenue", Decimal("661.76"))
    assert [(g.title, g.total) for g in host.groups] == [
        ("Accommodation", Decimal("640.00")), ("Guest fees", Decimal("60.00")),
        ("Discounts", Decimal("-32.00")), ("Host fees", Decimal("-18.24")),
        ("Taxes", Decimal("12.00"))]
    assert host.groups[0].parts == (
        ("2027-03-10", Decimal("150.00")), ("2027-03-11", Decimal("150.00")),
        ("2027-03-12", Decimal("170.00")), ("2027-03-13", Decimal("170.00")))
    assert sum(g.total for g in host.groups) == host.total
    assert (guest.total_label, guest.total) == ("Total price", Decimal("680.00"))
    assert [(g.title, g.total, g.parts) for g in guest.groups] == [
        ("Accommodation", Decimal("608.00"), (("152.00 x 4 nights", Decimal("608.00")),)),
        ("Fees", Decimal("60.00"), (("Cleaning fee", Decimal("60.00")),)),
        ("Taxes", Decimal("12.00"), (("Tourist tax", Decimal("12.00")),))]


@pytest.mark.parametrize("financials", [None, "none", [], {}, {"currency": "EUR"},
                                        {"host": [], "guest": "x"}, {"host": {}, "guest": {}}])
def test_a_listing_without_money_gives_no_breakdown(financials) -> None:
    assert money_details(hospitable(), booked(financials)) is None


def test_one_side_alone_and_parts_that_cannot_be_read() -> None:
    only_host = {"currency": "EUR", "host": {
        "accommodation": {"amount": 30000},
        "accommodation_breakdown": [{"amount": "x", "label": "2027-03-10"}, "odd"],
        "host_fees": [{"amount": -900, "label": "Host service fee"}, {"label": "no amount"},
                      {"amount": -100, "label": "In dollars", "currency": "USD"}],
        "revenue": {"amount": 29100}}}
    found = money_details(hospitable(), booked(only_host))
    assert found.guest is None
    assert found.host.groups == (
        MoneyGroup("Accommodation", Decimal("300.00")),
        MoneyGroup("Host fees", Decimal("-9.00"), (("Host service fee", Decimal("-9.00")),)))
    only_guest = {"guest": {"total_price": {"amount": 12345}}}
    found = money_details(hospitable(), booked(only_guest))
    assert found.host is None and found.guest.total == Decimal("123.45")
    assert found.guest.groups == ()


# ------------------------------------------------------------------- what is shown


def test_the_stored_lines_give_the_host_side_where_the_platform_says_no_more(tmp_path) -> None:
    store = Store(tmp_path / "r.db")
    plain = stay(2, date(2027, 4, 1), date(2027, 4, 4))
    store.upsert_reservations([plain])
    store.save_invoice(plain, [*full(), line("other", "25.00"), line("payment", "300.00")])
    shown = money.stay_money(store, ListingBackend(), plain)
    assert shown.guest is None
    assert [(g.title, g.total) for g in shown.host.groups] == [
        ("Accommodation", Decimal("500.00")), ("Cleaning fee", Decimal("120.00")),
        ("Other charges", Decimal("25.00")), ("Discounts and deductions", Decimal("-10.00")),
        ("Platform fees", Decimal("-18.60")), ("Taxes", Decimal("10.00"))]
    assert (shown.host.total_label, shown.host.total) == ("Payout", Decimal("601.40"))
    assert shown.payments == MoneyGroup("Payments received", Decimal("300.00"),
                                        (("payment", Decimal("300.00")),))
    assert shown.per_night == Decimal("200.47") and shown.nights == 3
    assert shown.notes == (money.FROM_LINES,
                           "fake does not say what the guest was charged, so only your side "
                           "is shown.")


def test_a_payout_the_platform_does_not_name_is_worked_out_and_said_so(tmp_path) -> None:
    store = Store(tmp_path / "r.db")
    plain = stay(2, date(2027, 4, 1), date(2027, 4, 4))
    store.upsert_reservations([plain])
    store.save_invoice(plain, [line("accommodation", "400.00"), line("host_fee", "-60.00"),
                               line("payment", "400.00")])
    host = money.stay_money(store, ListingBackend(), plain).host
    assert (host.total_label, host.total) == ("Payout (worked out from the lines)",
                                              Decimal("340.00"))


def test_lines_the_listing_carries_are_used_when_none_is_stored(tmp_path) -> None:
    store = Store(tmp_path / "r.db")
    carried = stay(3, date(2027, 5, 1), date(2027, 5, 3),
                   money={"accommodation": "200.00", "payout": "180.00"})
    store.upsert_reservations([carried])
    shown = money.stay_money(store, ListingBackend(), carried)
    assert shown.host.total == Decimal("180.00") and shown.per_night == Decimal("90.00")


def test_nothing_stored_and_two_currencies_are_said_in_a_sentence(tmp_path) -> None:
    store = Store(tmp_path / "r.db")
    bare = stay(4, date(2027, 6, 1), date(2027, 6, 3))
    store.upsert_reservations([bare])
    nothing = money.stay_money(store, ListingBackend(), bare)
    assert (nothing.host, nothing.guest, nothing.payments) == (None, None, None)
    assert nothing.notes == (money.NOT_STORED,) and nothing.per_night is None

    store.save_invoice(bare, [line("accommodation", "200.00"),
                              InvoiceLine(kind=InvoiceKind.tax, description="tax",
                                          amount=Decimal("5"), currency="USD")])
    mixed = money.stay_money(store, ListingBackend(), bare)
    assert mixed.host is None and mixed.notes == (money.MIXED,)


def test_the_breakdown_of_the_listing_comes_before_the_stored_lines(tmp_path) -> None:
    store = Store(tmp_path / "r.db")
    both = booked()
    store.upsert_reservations([both])
    store.save_invoice(both, full())
    shown = money.stay_money(store, hospitable(), both)
    assert shown.host.total_label == "Net revenue" and shown.host.total == Decimal("661.76")
    assert shown.guest.total == Decimal("680.00") and shown.notes == ()
    assert shown.per_night == Decimal("165.44")


# ------------------------------------------------------------------------ the page


@pytest.fixture
def owner(tmp_path, monkeypatch) -> Browser:
    """A logged-in browser over a stay Hospitable listed with its financials, one with
    stored lines only and one with nothing."""
    stays = [booked(), stay(2, date(2027, 4, 1), date(2027, 4, 4), backend="hospitable"),
             stay(3, date(2027, 5, 1), date(2027, 5, 3), backend="hospitable")]
    found = browser(tmp_path, monkeypatch, stays)
    found.state.backend = hospitable()
    store = found.state.open_store()
    store.save_invoice(stays[1], full())
    store.close()
    return found


def shown(response) -> str:
    """The page as a reader sees it: tags taken out, entities resolved, one line."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", response.text)).split())


def test_the_page_needs_a_login(owner) -> None:
    visitor = TestClient(owner.client.app, follow_redirects=False)
    response = visitor.get("/money/HMSYNTH001")
    assert response.status_code == 303 and response.headers["location"] == "/login"


def test_the_page_shows_both_sides_and_asks_no_platform(owner) -> None:
    with respx.mock(assert_all_called=False) as router:
        response = owner.client.get("/money/HMSYNTH001")
        assert len(router.calls) == 0
    assert response.status_code == 200
    text = shown(response)
    assert "680.00 the guest paid, EUR" in text and "661.76 left for you, EUR" in text
    assert "165.44 left for you a night, EUR · 4 night(s)" in text
    assert ("What is left for you Accommodation 640.00 2027-03-10 150.00 2027-03-11 150.00 "
            "2027-03-12 170.00 2027-03-13 170.00 Guest fees 60.00 Cleaning fee 60.00 "
            "Discounts -32.00") in text
    assert "Host fees -18.24 Host service fee -18.24 Taxes 12.00 Tourist tax 12.00" in text
    assert "Net revenue (EUR) 661.76" in text
    assert ("What the guest paid Accommodation 608.00 152.00 x 4 nights 608.00 Fees 60.00 "
            "Cleaning fee 60.00 Taxes 12.00 Tourist tax 12.00 Total price (EUR) 680.00") in text
    # A label is the platform's text: it is shown as text.
    assert HOSTILE not in response.text and "&lt;script&gt;alert(" in response.text
    assert "<script" not in response.text and "style=" not in response.text


def test_the_tab_is_on_every_page_of_the_stay_and_marked_on_its_own(owner) -> None:
    link = '<a href="/money/HMSYNTH001">Money</a>'
    marked = '<a class="on" aria-current="page" href="/money/HMSYNTH001">Money</a>'
    for page in ("/messages/HMSYNTH001", "/guests/HMSYNTH001"):
        assert link in owner.client.get(page).text, page
    own = owner.client.get("/money/HMSYNTH001").text
    assert marked in own and own.count('aria-current="page"') == 1
    assert own.count('<header class="stay">') == 1 and own.count("<h1>") == 1


def test_stored_lines_alone_and_nothing_at_all(owner) -> None:
    text = shown(owner.client.get("/money/HMSYNTH002"))
    assert "601.40 left for you, EUR" in text and "the guest paid" not in text
    assert "Platform fees -18.60 host_fee -18.60" in text and "Payout (EUR) 601.40" in text
    assert "From the money lines stored for the stay." in text
    assert "hospitable does not say what the guest was charged" in text

    response = owner.client.get("/money/HMSYNTH003")
    assert response.status_code == 200
    text = shown(response)
    assert money.NOT_STORED in text and "left for you" not in text


def test_a_stay_that_is_not_stored_is_answered_like_on_the_other_pages(owner) -> None:
    unknown = owner.client.get("/money/HMNOSUCH")
    assert unknown.status_code == owner.client.get("/guests/HMNOSUCH").status_code
    assert unknown.status_code >= 400
