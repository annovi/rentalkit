"""A price push on Hospitable from the dry run to the audit record, against the mocked API.

What the write would refuse is refused in the dry run, a write that was sent is recorded
whatever the readings after it do, and a refusal says that dates may still change only
when part of the push may have been taken. All data is synthetic.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
import respx

from rentalkit.backends.util import daterange
from rentalkit.errors import AuthError, BackendError, NotSentError, RentalkitError, WriteError
from rentalkit.models import PriceRange
from rentalkit.services import prices
from rentalkit.store import Store

from .harness import HospitableHarness

HOSP = HospitableHarness.base
TODAY = date(2026, 12, 2)
FIRST, LAST = date(2027, 4, 4), date(2027, 4, 13)
BACKGROUND = ("hospitable applies a write in the background, so the dates it took may still "
              "change: read the calendar again in a few minutes")


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture
def store() -> Store:
    return Store(":memory:")


def live_calendar(router, h, *, amount: int = 12000, currency: str = "EUR",
                  fail_after: int | None = None) -> respx.Route:
    """A calendar that answers any span with one price; from the reading after
    `fail_after` on it answers 502."""
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if fail_after is not None and len(seen) > fail_after:
            return httpx.Response(502, json={"message": "Bad gateway"})
        start = date.fromisoformat(request.url.params["start_date"])
        end = date.fromisoformat(request.url.params["end_date"])
        days = [{"date": day.isoformat(), "price": {"amount": amount, "currency": currency},
                 "min_stay": 2, "status": {"available": True}}
                for day in daterange(start, end)]
        return httpx.Response(200, json={"data": {"days": days}})

    return router.get(f"{HOSP}/properties/{h.prop}/calendar").mock(side_effect=answer)


def wanted(price: str = "135.50", last: date = LAST) -> list[PriceRange]:
    return [PriceRange(start=FIRST, end=last, price=Decimal(price))]


def test_hospitable_dry_run_refuses_a_price_its_calendar_cannot_hold(router, store) -> None:
    h = HospitableHarness()
    live_calendar(router, h)
    write = h.price_write(router)
    asked = router.get(f"{HOSP}/properties/{h.prop}")
    with pytest.raises(RentalkitError) as refused:
        prices.make_plan(h.backend(), store, wanted("133.333"), today=TODAY)
    assert str(refused.value) == (
        "133.333 (2027-04-04..2027-04-13) cannot be written: the smallest amount hospitable "
        "takes for this calendar is 0.01. Round the price in the file and try again.")
    assert not isinstance(refused.value, WriteError), "nothing was tried"
    assert not write.called and store.audit_log() == []
    assert not asked.called, "the calendar reading had shown the currency"
    assert prices.make_plan(h.backend(), store, wanted("133.33"), today=TODAY).dates_changed == 10


@pytest.mark.parametrize(("currency", "step", "refused", "taken"), [
    ("JPY", "1", "16000.5", "16000"),
    ("KWD", "0.001", "45.5055", "45.505"),
    ("EUR", "0.01", "45.505", "45.50"),
])
def test_hospitable_smallest_amount_is_one_minor_unit_of_the_calendar_currency(
        router, store, currency, step, refused, taken) -> None:
    h = HospitableHarness()
    live_calendar(router, h, currency=currency)
    backend = h.backend()
    backend.get_calendar(FIRST, LAST)
    assert backend.price_step() == Decimal(step)
    with pytest.raises(RentalkitError, match=f"smallest amount hospitable takes .* is {step}"):
        prices.make_plan(backend, store, wanted(refused), today=TODAY)
    assert prices.make_plan(backend, store, wanted(taken), today=TODAY).dates_total == 10


def test_hospitable_asks_the_property_when_no_reading_showed_the_currency(router) -> None:
    h = HospitableHarness()
    asked = router.get(f"{HOSP}/properties/{h.prop}").mock(
        return_value=httpx.Response(200, json={"id": h.prop, "currency": "JPY"}))
    backend = h.backend()
    assert backend.price_step() == Decimal(1) and backend.price_step() == Decimal(1)
    assert asked.call_count == 1


def test_hospitable_refusals_made_before_a_write_pass_through_as_they_are(router, store) -> None:
    h = HospitableHarness()
    live_calendar(router, h)
    write = h.price_write(router)
    backend = h.backend()
    plan = prices.make_plan(backend, store, wanted())
    beyond = TODAY + timedelta(days=1096)
    for ranges, said in (
        (wanted("133.333"),
         "133.333 cannot be written: the smallest amount in EUR is 0.01. Nothing was written."),
        (wanted(last=beyond),
         "Hospitable takes calendar changes up to 1095 days ahead (until 2029-12-01); these "
         "go on until 2029-12-02. Nothing was written."),
    ):
        with pytest.raises(NotSentError) as direct:
            backend.set_prices(ranges)
        assert str(direct.value) == said
        plan.ranges = ranges
        with pytest.raises(NotSentError) as through:
            prices.apply_plan(backend, store, plan, csv_sha256="abc")
        assert str(through.value) == said, "no sentence about re-reading or the background"
    assert not write.called and store.audit_log() == []


def test_hospitable_a_write_that_cannot_be_read_back_is_recorded_and_named(router, store):
    h = HospitableHarness()
    live_calendar(router, h, fail_after=2)  # the dry run and the reading before the write
    write = h.price_write(router)
    backend = h.backend()
    plan = prices.make_plan(backend, store, wanted(), today=TODAY)
    pauses: list[float] = []
    with pytest.raises(WriteError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc", sleep=pauses.append)
    assert str(failed.value) == (
        "hospitable took the prices, but they could not be checked: hospitable API error: "
        f"HTTP 502 on GET /properties/{h.prop}/calendar (Bad gateway). Look at the calendar "
        "before you write a second time (audit record 1)")
    assert write.call_count == 1 and pauses == []
    (record,) = store.audit_log()
    detail = record["detail"]
    assert record["action"] == "prices.apply" and detail["write_error"] is None
    assert detail["read_error"].startswith("hospitable API error: HTTP 502 on GET")
    assert detail["before"] == [["2027-04-04", "2027-04-13", "120.00", 2]]
    assert (detail["after"], detail["verified"], detail["pending"]) == (None, False, False)


@pytest.mark.parametrize(("answer", "said", "kind"), [
    (httpx.Response(422, json={"reason_phrase": "The calendar of this property is restricted."}),
     "hospitable API error: HTTP 422 on PUT /properties/{prop}/calendar (The calendar of this "
     "property is restricted.). Nothing was changed (audit record 1)", BackendError),
    (httpx.Response(403, json={"message": "This action is unauthorized."}),
     "hospitable accepts the credentials but does not let them do this (HTTP 403 on PUT "
     "/properties/{prop}/calendar (This action is unauthorized.)). A write needs "
     "credentials with write access: create them and store them with `rentalkit auth "
     "setup`. Nothing was changed (audit record 1)", AuthError),
])
def test_hospitable_a_write_refused_as_a_whole_says_that_nothing_was_changed(
        router, store, answer, said, kind) -> None:
    h = HospitableHarness()
    live_calendar(router, h)
    write = router.put(f"{HOSP}/properties/{h.prop}/calendar").mock(return_value=answer)
    backend = h.backend()
    plan = prices.make_plan(backend, store, wanted(), today=TODAY)
    with pytest.raises(kind) as direct:
        backend.set_prices(plan.ranges)
    assert not isinstance(direct.value, WriteError), "a refusal, not a write in doubt"
    with pytest.raises(WriteError) as refused:
        prices.apply_plan(backend, store, plan, csv_sha256="abc")
    text = str(refused.value)
    assert text == said.replace("{prop}", h.prop)
    assert "may still change" not in text and "do not match" not in text
    assert write.call_count == 2
    assert store.audit_log()[0]["detail"]["pending"] is False


@pytest.mark.parametrize("second", [
    httpx.Response(500, json={"message": "Server Error"}),
    httpx.Response(422, json={"reason_phrase": "The calendar of this property is restricted."}),
])
def test_hospitable_a_push_whose_second_part_fails_says_what_was_taken(
        router, store, second) -> None:
    h = HospitableHarness()
    live_calendar(router, h)
    taken = httpx.Response(202, json={"status": "accepted"})
    write = router.put(f"{HOSP}/properties/{h.prop}/calendar").mock(
        side_effect=[taken, second, taken])
    backend = h.backend()
    last = FIRST + timedelta(days=149)  # 150 dates: three parts of 60, 60 and 30
    plan = prices.make_plan(backend, store, wanted(last=last), today=TODAY)
    with pytest.raises(WriteError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc")
    text = str(failed.value)
    assert text.startswith(
        f"hospitable API error: HTTP {second.status_code} on PUT /properties/{h.prop}/calendar")
    assert text.endswith(
        f". The 60 date(s) sent before that had been taken. {BACKGROUND} (audit record 1)")
    assert "Nothing was changed" not in text and "do not match" not in text
    assert write.call_count == 2, "the part after the failed one is not sent"
    detail = store.audit_log()[0]["detail"]
    assert "had been taken" in detail["write_error"] and len(detail["mismatches"]) == 50


def test_hospitable_a_price_write_whose_answer_was_lost_is_not_called_refused(router, store):
    h = HospitableHarness()
    live_calendar(router, h)
    write = router.put(f"{HOSP}/properties/{h.prop}/calendar").mock(
        side_effect=httpx.ReadTimeout("no answer"))
    backend = h.backend()
    plan = prices.make_plan(backend, store, wanted(), today=TODAY)
    with pytest.raises(WriteError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc")
    assert str(failed.value) == (
        "network error talking to hospitable (ReadTimeout). The request had been sent and may "
        f"have been carried out: look on hospitable before you repeat it. {BACKGROUND} "
        "(audit record 1)")
    assert write.call_count == 1


def test_hospitable_says_why_a_night_cannot_be_booked(router, store) -> None:
    """The calendar tells a reserved night from a blocked one, and the dry run passes it
    on for the nights that no reservation stored here covers."""
    h = HospitableHarness()
    states = {FIRST: ("RESERVED", False), FIRST + timedelta(days=1): ("RESERVED", False),
              FIRST + timedelta(days=5): ("BLOCKED", False)}

    def answer(request: httpx.Request) -> httpx.Response:
        start = date.fromisoformat(request.url.params["start_date"])
        end = date.fromisoformat(request.url.params["end_date"])
        days = []
        for day in daterange(start, end):
            reason, available = states.get(day, ("AVAILABLE", True))
            days.append({"date": day.isoformat(), "price": {"amount": 12000, "currency": "EUR"},
                         "min_stay": 2, "status": {"reason": reason, "available": available}})
        return httpx.Response(200, json={"data": {"days": days}})

    router.get(f"{HOSP}/properties/{h.prop}/calendar").mock(side_effect=answer)
    backend = h.backend()
    read = {day.day: (day.available, day.reason) for day in backend.get_calendar(FIRST, LAST)}
    assert read[FIRST] == (False, "reserved")
    assert read[FIRST + timedelta(days=5)] == (False, "blocked")
    assert read[FIRST + timedelta(days=2)] == (True, None)

    plan = prices.make_plan(backend, store, wanted(), today=TODAY)
    assert plan.warnings == [
        "2 night(s) of the file are reserved on the calendar of hospitable and belong to no "
        "reservation stored here (2027-04-04..2027-04-05): the new price does not change "
        "what was booked. `rentalkit reservations sync` reads the reservations.",
        "1 night(s) of the file are blocked on the calendar of hospitable (2027-04-09): the "
        "price is written and the nights stay blocked.",
    ]


def test_hospitable_opens_blocked_nights_without_touching_their_price(router, store) -> None:
    """Only the availability is sent for the nights the calendar calls blocked."""
    from rentalkit.services import availability

    h = HospitableHarness()
    h.seed_credentials()
    opened: set[str] = set()

    def answer(request: httpx.Request) -> httpx.Response:
        start = date.fromisoformat(request.url.params["start_date"])
        end = date.fromisoformat(request.url.params["end_date"])
        days = []
        for day in daterange(start, end):
            blocked = day.day in (5, 6) and day.isoformat() not in opened
            reserved = day.day == 8
            days.append({
                "date": day.isoformat(), "price": {"amount": 12000, "currency": "EUR"},
                "min_stay": 2,
                "status": {"available": not (blocked or reserved),
                           "reason": "BLOCKED" if blocked else
                                     "RESERVED" if reserved else "AVAILABLE"}})
        return httpx.Response(200, json={"data": {"days": days}})

    def taken(request: httpx.Request) -> httpx.Response:
        opened.update(entry["date"] for entry in json.loads(request.content)["dates"])
        return httpx.Response(202, json={"status": "accepted"})

    router.get(f"{HOSP}/properties/{h.prop}/calendar").mock(side_effect=answer)
    write = router.put(f"{HOSP}/properties/{h.prop}/calendar").mock(side_effect=taken)
    backend = h.backend()
    assert [str(run) + " " + run.reason for run in availability.read(
        backend, store, FIRST, LAST)] == ["2027-04-05..2027-04-06 blocked",
                                          "2027-04-08 reserved"]
    plan = availability.make_plan(backend, store, FIRST, LAST, today=TODAY)
    assert not write.called
    done = availability.apply_plan(backend, store, plan, sleep=lambda _: None)
    assert done.verified
    assert json.loads(write.calls.last.request.content) == {"dates": [
        {"date": "2027-04-05", "available": True}, {"date": "2027-04-06", "available": True}]}
    far = TODAY + timedelta(days=1200)
    with pytest.raises(NotSentError, match="days ahead"):
        backend.open_nights([far])
    assert write.call_count == 1
