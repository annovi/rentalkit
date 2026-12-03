"""The contract every adapter must meet. Runs once per backend, HTTP fully mocked."""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal

import httpx
import pytest
import respx

from rentalkit.backends.base import RentalBackend
from rentalkit.errors import AuthError, BackendError, NotSupportedError, RateLimitError
from rentalkit.models import (
    Attachment,
    InvoiceKind,
    PriceRange,
    ReservationStatus,
    Sender,
)

from .harness import HARNESSES, Harness

START, END = date(2027, 1, 1), date(2027, 12, 31)


@pytest.fixture(params=sorted(HARNESSES))
def h(request: pytest.FixtureRequest) -> Harness:
    return HARNESSES[request.param]()


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def test_implements_protocol(h: Harness) -> None:
    backend = h.backend()
    assert isinstance(backend, RentalBackend)
    assert backend.name == h.name
    assert backend.credential_fields()


def test_check_auth_accepted(h: Harness, router) -> None:
    h.auth(router)
    status = h.backend().check_auth()
    assert status.ok and status.backend == h.name


def test_check_auth_rejected_is_reported_not_raised(h: Harness, router) -> None:
    h.auth(router, accepted=False)
    status = h.backend().check_auth()
    assert not status.ok and status.detail


def test_missing_credentials_give_a_clear_error(h: Harness, router) -> None:
    h.secrets.data.clear()
    h.units(router)
    with pytest.raises(AuthError, match="rentalkit auth setup"):
        h.backend().list_units()


def test_list_units(h: Harness, router) -> None:
    h.units(router)
    units = h.backend().list_units()
    assert len(units) == 1
    assert units[0].backend == h.name and units[0].id and "Synthetic" in units[0].name


def test_reservations_are_mapped_and_paginated(h: Harness, router) -> None:
    route = h.reservations(router)
    backend = h.backend()
    found = {r.airbnb_code: r for r in backend.list_reservations(START, END)}
    assert route.call_count == 2, "the second page must be fetched"

    r1 = found["HMSYNTH001"]
    assert r1.backend == h.name and r1.backend_id == h.r1_id
    assert r1.status is ReservationStatus.confirmed
    assert (r1.arrival, r1.departure, r1.nights) == (date(2027, 3, 10), date(2027, 3, 14), 4)
    assert (r1.adults, r1.children, r1.guests) == (2, 1, 3)
    assert r1.guest_name == "Ada Example" and r1.last_name == "Example"
    assert r1.total_price == Decimal("620") and isinstance(r1.total_price, Decimal)
    assert r1.currency == "EUR" and r1.channel.lower().startswith("airbnb")
    assert r1.created_at is not None and r1.created_at.tzinfo is not None
    assert r1.raw, "raw backend JSON is kept for backfills"
    assert r1.key == "HMSYNTH001"

    assert found["HMSYNTH002"].status is ReservationStatus.cancelled
    r3 = found["HMSYNTH003"]
    assert r3.status is ReservationStatus.confirmed
    assert r3.total_price == Decimal("450.50")

    if backend.capabilities().guest_country:
        assert r1.guest_country == "DE" and r3.guest_country == "ES"
    else:
        assert r1.guest_country is None


def test_rate_limit_backs_off_then_succeeds(h: Harness, router) -> None:
    pages = h.reservation_pages()
    h.reservations(router, [httpx.Response(429, headers={"retry-after": "7"}), *pages])
    result = h.backend().list_reservations(START, END)
    assert len(result) >= 3
    assert h.sleeps == [7.0]


def test_rate_limit_gives_up_with_a_clear_error(h: Harness, router) -> None:
    h.reservations(router, [httpx.Response(429)] * 10)
    with pytest.raises(RateLimitError, match=h.name):
        h.backend().list_reservations(START, END)
    assert len(h.sleeps) == 4


def test_server_errors_are_retried_on_reads(h: Harness, router) -> None:
    h.reservations(router, [httpx.Response(503), *h.reservation_pages()])
    assert len(h.backend().list_reservations(START, END)) >= 3


def test_calendar_is_one_day_per_date_in_plain_euros(h: Harness, router) -> None:
    h.calendar(router)
    days = h.backend().get_calendar(date(2027, 1, 1), date(2027, 1, 7))
    assert [d.day.day for d in days] == [1, 2, 3, 4, 5, 6, 7]
    assert all(isinstance(d.price, Decimal) for d in days)
    assert days[0].price == Decimal("150") and days[0].min_stay == 2
    assert days[6].price == Decimal("180") and days[6].min_stay == 3
    assert days[0].available is True and days[6].available is False
    # Why a night cannot be booked is said only where the platform says it.
    assert days[0].reason is None and days[6].reason in (None, "reserved", "blocked")


def test_set_prices_sends_the_right_dates_and_money_unit(h: Harness, router) -> None:
    route = h.price_write(router)
    backend = h.backend()
    min_stay = 3 if backend.capabilities().set_min_stay else None
    # A platform that takes whole amounts only is given one.
    price = Decimal("166") if h.whole_prices else Decimal("165.50")
    backend.set_prices([
        PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 3), price=price,
                   min_stay=min_stay),
        PriceRange(start=date(2027, 2, 10), end=date(2027, 2, 10), price=Decimal("200")),
    ])
    assert h.sent_prices(route) == {
        "2027-01-01": float(price), "2027-01-02": float(price), "2027-01-03": float(price),
        "2027-02-10": 200,
    }


def test_failed_price_write_raises(h: Harness, router) -> None:
    h.price_write(router, fail=True)
    with pytest.raises(BackendError):
        h.backend().set_prices(
            [PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 2), price=Decimal("160"))]
        )


def test_messages_are_mapped(h: Harness, router) -> None:
    h.messages(router)
    thread = h.backend().list_messages(h.r1_id)
    assert [m.sender for m in thread] == [Sender.guest, Sender.host, Sender.guest]
    assert thread[0].body == "Hello, we arrive at 15:00"
    assert all(m.reservation_id == h.r1_id and m.backend == h.name for m in thread)
    assert len({m.id for m in thread}) == 3


def test_send_message(h: Harness, router) -> None:
    route = h.send(router)
    h.backend().send_message(h.r1_id, "See you soon")
    assert route.called and h.sent_body(route) == "See you soon"


def test_invoice_lines(h: Harness, router) -> None:
    h.invoice(router)
    lines = h.backend().get_invoice(h.r1_id)
    by_kind = {line.kind: line for line in lines}
    assert by_kind[InvoiceKind.accommodation].amount == Decimal("500")
    assert by_kind[InvoiceKind.cleaning].amount == Decimal("120")
    assert all(line.currency == "EUR" and isinstance(line.amount, Decimal) for line in lines)


def test_unsupported_features_fail_clearly(h: Harness, router) -> None:
    backend = h.backend()
    caps = backend.capabilities()
    attachment = Attachment(backend=h.name, message_id="1", url="https://x.invalid/a")
    probes = {
        "mark_read": lambda: backend.mark_read(["1"]),
        "attachments": lambda: backend.fetch_attachment(attachment),
        "set_min_stay": lambda: backend.set_prices(
            [PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 1), price=Decimal("100"),
                        min_stay=2)]),
        "calendar_defaults": backend.calendar_defaults,
    }
    for capability, probe in probes.items():
        if getattr(caps, capability):
            continue
        with pytest.raises(NotSupportedError, match=f"not supported by {h.name}"):
            probe()


def test_capability_notes_are_strings(h: Harness) -> None:
    notes = h.backend().capabilities().notes
    assert notes and all(isinstance(k, str) and isinstance(v, str) for k, v in notes.items())


def test_secrets_never_reach_the_log(h: Harness, router, caplog) -> None:
    h.units(router)
    with caplog.at_level(logging.DEBUG):
        h.backend().list_units()
    assert caplog.text, "debug logging should record the request"
    for value in h.secret_values:
        assert value not in caplog.text
    assert "<redacted>" in caplog.text
