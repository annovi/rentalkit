"""Blocking and opening nights on the platforms that take it, against the mocked APIs:
what is asked, what is sent, and that a night in a stay is never opened. All data is
synthetic.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import httpx
import pytest
import respx

from rentalkit.backends.util import daterange
from rentalkit.errors import NotSentError
from rentalkit.services import availability
from rentalkit.store import Store

from .harness import HospitableHarness, HostexHarness, envelope

TODAY = date(2026, 12, 2)


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture
def store() -> Store:
    return Store(":memory:")


def spans(found) -> list[str]:
    return [f"{run} {run.reason}".strip() for run in found]


def test_hospitable_sends_only_the_availability(router, store) -> None:
    h = HospitableHarness()
    h.seed_credentials()
    first, last = date(2027, 4, 4), date(2027, 4, 13)
    blocked = {"2027-04-05", "2027-04-06"}

    def answer(request: httpx.Request) -> httpx.Response:
        start = date.fromisoformat(request.url.params["start_date"])
        end = date.fromisoformat(request.url.params["end_date"])
        days = []
        for day in daterange(start, end):
            reserved = day.day == 8
            closed = day.isoformat() in blocked
            days.append({
                "date": day.isoformat(), "price": {"amount": 12000, "currency": "EUR"},
                "min_stay": 2,
                "status": {"available": not (closed or reserved),
                           "reason": "BLOCKED" if closed else
                                     "RESERVED" if reserved else "AVAILABLE"}})
        return httpx.Response(200, json={"data": {"days": days}})

    def taken(request: httpx.Request) -> httpx.Response:
        for entry in json.loads(request.content)["dates"]:
            (blocked.discard if entry["available"] else blocked.add)(entry["date"])
        return httpx.Response(202, json={"status": "accepted"})

    router.get(f"{h.base}/properties/{h.prop}/calendar").mock(side_effect=answer)
    write = router.put(f"{h.base}/properties/{h.prop}/calendar").mock(side_effect=taken)
    stays = router.get(f"{h.base}/reservations").mock(
        return_value=httpx.Response(200, json={"data": [], "meta": {}}))
    backend = h.backend()
    # Hospitable says why a night is closed: the stays are not asked for the list.
    assert spans(availability.read(backend, store, first, last)) == [
        "2027-04-05..2027-04-06 blocked", "2027-04-08 reserved"]
    assert not stays.called
    plan = availability.make_plan(backend, store, first, last, today=TODAY)
    assert stays.called and not write.called
    assert availability.apply_plan(backend, store, plan, sleep=lambda _: None).verified
    assert json.loads(write.calls.last.request.content) == {"dates": [
        {"date": "2027-04-05", "available": True}, {"date": "2027-04-06", "available": True}]}
    block = availability.make_plan(backend, store, first, first, today=TODAY, available=False)
    assert availability.apply_plan(backend, store, block, sleep=lambda _: None).verified
    assert json.loads(write.calls.last.request.content) == {"dates": [
        {"date": "2027-04-04", "available": False}]}
    assert spans(availability.read(backend, store, first, last))[0] == "2027-04-04 blocked"
    with pytest.raises(NotSentError, match="days ahead"):
        backend.set_availability([TODAY + timedelta(days=1200)], True)
    assert write.call_count == 2


def test_hostex_writes_to_the_calendar_of_the_property(router, store) -> None:
    """Hostex does not say why a night is closed: the nights of the reservation it
    lists (10 to 13 March) are reserved, the other closed night can be opened."""
    h = HostexHarness()
    h.seed_credentials()
    first, last = date(2027, 3, 8), date(2027, 3, 16)
    closed = {"2027-03-10", "2027-03-11", "2027-03-12", "2027-03-13", "2027-03-15"}

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.params["property_ids"] == str(h.prop)
        start = date.fromisoformat(request.url.params["start_date"])
        end = date.fromisoformat(request.url.params["end_date"])
        return envelope({"properties": [{"id": h.prop, "availabilities": [
            {"date": day.isoformat(), "available": day.isoformat() not in closed,
             "remarks": ""} for day in daterange(start, end)]}]})

    def taken(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["property_ids"] == [h.prop]
        for night in body["dates"]:
            (closed.discard if body["available"] else closed.add)(night)
        return envelope()

    router.get(f"{h.base}/availabilities").mock(side_effect=answer)
    write = router.post(f"{h.base}/availabilities").mock(side_effect=taken)
    h.reservations(router, h.reservation_pages() * 3)
    backend = h.backend()
    assert spans(availability.read(backend, store, first, last)) == [
        "2027-03-10..2027-03-13 reserved", "2027-03-15 closed"]
    plan = availability.make_plan(backend, store, first, last, today=TODAY)
    assert spans(plan.to_change) == ["2027-03-15"] and len(plan.reserved) == 4
    assert not write.called
    assert availability.apply_plan(backend, store, plan, sleep=lambda _: None).verified
    assert json.loads(write.calls.last.request.content) == {
        "property_ids": [h.prop], "dates": ["2027-03-15"], "available": True}
    block = availability.make_plan(backend, store, first, date(2027, 3, 9), today=TODAY,
                                   available=False)
    assert availability.apply_plan(backend, store, block, sleep=lambda _: None).verified
    assert json.loads(write.calls.last.request.content) == {
        "property_ids": [h.prop], "dates": ["2027-03-08", "2027-03-09"], "available": False}
    assert spans(availability.read(backend, store, first, last)) == [
        "2027-03-08..2027-03-09 closed", "2027-03-10..2027-03-13 reserved"]
    assert [record["action"] for record in store.audit_log()] == [
        "calendar.block", "calendar.open"]
    with pytest.raises(NotSentError, match="days ahead"):
        backend.set_availability([TODAY + timedelta(days=1200)], False)
    assert write.call_count == 2
