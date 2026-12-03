"""The reservations list of Hospitable: every published state is asked for by name, and
each of them ends in the store as what it means for the owner.

The published description names five values for the `status[]` filter and states no
default, so what the list holds without the filter is not known. Asking for all five
keeps a cancelled booking in the list, where it can be seen to be cancelled.
"""

from __future__ import annotations

from datetime import date

import httpx
import pytest
import respx

from rentalkit.models import ReservationStatus
from rentalkit.services import reports, reservations
from rentalkit.store import Store

from .harness import HospitableHarness, fixture

HOSP = HospitableHarness.base
PUBLISHED = ["request", "accepted", "cancelled", "not_accepted", "checkpoint"]
MARCH = (date(2027, 3, 1), date(2027, 3, 31))


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def row(code: str, category: str, sub: str | None = None) -> dict:
    """The fixture's stay of March 2027 under another id, code and state."""
    return {**fixture("hospitable", "reservations_p1.json")["data"][0],
            "id": f"id-{code}", "code": code, "platform_id": code,
            "reservation_status": {"current": {"category": category, "sub_category": sub}}}


def listed(router, rows: list[dict]) -> respx.Route:
    return router.get(f"{HOSP}/reservations").mock(
        return_value=httpx.Response(200, json={"data": rows}))


def test_hospitable_asks_for_every_published_state_by_name(router) -> None:
    h = HospitableHarness()
    route = h.reservations(router)
    h.backend().list_reservations(*MARCH)
    assert route.call_count == 2, "both pages"
    for call in route.calls:
        assert call.request.url.params.get_list("status[]") == PUBLISHED
        assert call.request.url.query.count(b"status%5B%5D=") == 5
    assert b"status%5B%5D=request&status%5B%5D=accepted&status%5B%5D=cancelled" \
        b"&status%5B%5D=not_accepted&status%5B%5D=checkpoint" in route.calls.last.request.url.query


def test_each_published_state_ends_in_the_store_as_what_it_means(router) -> None:
    h = HospitableHarness()
    # The category as the list answers it: "not accepted" is written with a space there.
    listed(router, [
        row("HMSYNTH101", "accepted", "accepted"),
        row("HMSYNTH102", "request", "awaiting approval"),
        row("HMSYNTH103", "cancelled"),
        row("HMSYNTH104", "not accepted", "declined"),
        row("HMSYNTH105", "checkpoint", "checkpoint"),
    ])
    store = Store(":memory:")
    assert reservations.sync_reservations(h.backend(), store, *MARCH) == 5
    stored = {r.airbnb_code: r.status for r in store.reservations()}
    assert stored == {
        "HMSYNTH101": ReservationStatus.confirmed,
        "HMSYNTH102": ReservationStatus.request,
        "HMSYNTH103": ReservationStatus.cancelled,
        "HMSYNTH104": ReservationStatus.cancelled,
        "HMSYNTH105": ReservationStatus.request,
    }
    active = {r.airbnb_code for r in reservations.list_reservations(store, *MARCH)}
    assert active == {"HMSYNTH101", "HMSYNTH102", "HMSYNTH105"}, \
        "neither the cancelled booking nor the request that was not accepted"
    march = reports.monthly_report(store.reservations(by="overlap"), 2027).months[2]
    assert (march.bookings, march.arrivals) == (1, 3), "only the accepted booking is a stay"


def test_a_booking_that_is_cancelled_later_ends_as_cancelled_in_the_store(router) -> None:
    h = HospitableHarness()
    store = Store(":memory:")
    backend = h.backend()
    listed(router, [row("HMSYNTH101", "accepted", "accepted"),
                    row("HMSYNTH102", "request", "request to book")])
    reservations.sync_reservations(backend, store, *MARCH)
    listed(router, [row("HMSYNTH101", "cancelled"),
                    row("HMSYNTH102", "not accepted", "expired")])
    reservations.sync_reservations(backend, store, *MARCH)
    assert {r.airbnb_code: r.status for r in store.reservations()} == {
        "HMSYNTH101": ReservationStatus.cancelled, "HMSYNTH102": ReservationStatus.cancelled}
    assert reservations.list_reservations(store, *MARCH) == []
    march = reports.monthly_report(store.reservations(by="overlap"), 2027).months[2]
    assert (march.bookings, march.arrivals, march.nights) == (0, 0, 0)
