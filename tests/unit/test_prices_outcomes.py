"""What becomes of a price write: the record that is kept and what the owner is told.

A write that was sent is recorded whatever happens after it. A price the platform cannot
hold is refused in the dry run. A refusal says that dates may still change only when the
platform may hold part of the write.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from rentalkit.errors import (
    AuthError,
    BackendError,
    NotSentError,
    RateLimitError,
    RentalkitError,
    WriteError,
)
from rentalkit.models import PriceRange
from rentalkit.services import prices
from tests.fakes import FakeBackend

FIRST, LAST = date(2027, 1, 1), date(2027, 1, 4)
OLD_RUN = [["2027-01-01", "2027-01-04", "100", 2]]


def ranges(price: str = "130") -> list[PriceRange]:
    return [PriceRange(start=FIRST, end=LAST, price=Decimal(price), min_stay=3)]


class Flaky(FakeBackend):
    """A calendar that cannot be read from a given reading on, counted from the write."""

    def __init__(self, fail_from: int, error: BaseException, **caps) -> None:
        super().__init__(**caps)
        self.fail_from = fail_from  # 1 = the reading right after the write
        self.error = error
        self.readings_after_write = 0

    def get_calendar(self, start, end):
        if self.price_writes:
            self.readings_after_write += 1
            if self.readings_after_write >= self.fail_from:
                raise self.error
        return super().get_calendar(start, end)


class Refusing(FakeBackend):
    """A platform that answers the write with an error."""

    def __init__(self, error: BackendError, **caps) -> None:
        super().__init__(**caps)
        self.error = error
        self.readings = 0

    def get_calendar(self, start, end):
        self.readings += 1
        return super().get_calendar(start, end)

    def set_prices(self, ranges):
        raise self.error


class StoppedHalfway(FakeBackend):
    """A long write goes out in parts, and Ctrl-C comes after the first of them."""

    def set_prices(self, ranges):
        (wanted,) = ranges
        super().set_prices([wanted.model_copy(update={"end": date(2027, 1, 2)})])
        raise KeyboardInterrupt


class Cents(FakeBackend):
    """A platform whose calendar holds whole cents only."""

    def price_step(self) -> Decimal | None:
        return Decimal("0.01")


def planned(backend: FakeBackend, store, price: str = "130") -> prices.PricePlan:
    backend.set_calendar(FIRST, date(2027, 1, 10), "100")
    return prices.make_plan(backend, store, ranges(price))


@pytest.mark.parametrize(("settle", "error", "said"), [
    (0, BackendError("fake API error: HTTP 502 on GET /calendar"), "HTTP 502 on GET /calendar"),
    (60, RateLimitError("fake is still rate limiting after 4 retries"), "still rate limiting"),
    (60, BackendError("network error talking to fake (ReadTimeout)"), "(ReadTimeout)"),
])
def test_a_write_that_cannot_be_read_back_is_recorded_and_named(store, settle, error, said):
    backend = Flaky(1, error, write_settle_seconds=settle)
    plan = planned(backend, store)
    pauses: list[float] = []
    with pytest.raises(WriteError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc", sleep=pauses.append)
    text = str(failed.value)
    assert text.startswith("fake took the prices, but they could not be checked: ")
    assert said in text and "before you write a second time (audit record 1)" in text
    assert len(backend.price_writes) == 1 and pauses == []
    assert backend.calendar[FIRST].price == Decimal("130"), "the write was made"
    (record,) = store.audit_log()
    detail = record["detail"]
    assert (record["id"], record["action"]) == (1, "prices.apply")
    assert detail["read_error"] == str(error) and detail["write_error"] is None
    assert (detail["verified"], detail["pending"]) == (False, False)
    assert detail["before"] == OLD_RUN, "the prices before the write are kept"
    assert detail["after"] is None, "no reading after the write worked"


def test_a_reading_that_fails_during_the_wait_is_recorded_with_what_was_read_last(store):
    backend = Flaky(3, BackendError("network error talking to fake (ReadTimeout)"),
                    write_settle_seconds=60)
    plan = planned(backend, store)
    backend.stale_reads = 5  # the write does not show yet
    pauses: list[float] = []
    with pytest.raises(WriteError, match=r"fake took the prices, but they could not be "
                                         r"checked: network error talking to fake"):
        prices.apply_plan(backend, store, plan, csv_sha256="abc", sleep=pauses.append)
    assert pauses == [2, 3]
    (record,) = store.audit_log()
    detail = record["detail"]
    assert detail["read_error"] == "network error talking to fake (ReadTimeout)"
    assert detail["after"] == OLD_RUN, "the last reading that worked"
    assert detail["waited_seconds"] == 5 and len(detail["mismatches"]) == 4
    assert (detail["verified"], detail["pending"]) == (False, False)


def test_an_interrupted_wait_is_recorded_and_says_that_the_write_was_taken(store):
    backend = FakeBackend(write_settle_seconds=60)
    plan = planned(backend, store)
    backend.stale_reads = 5
    pauses: list[float] = []

    def interrupted(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 2:
            raise KeyboardInterrupt

    with pytest.raises(WriteError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc", sleep=interrupted)
    assert str(failed.value) == (
        "fake took the prices, but they could not be checked: the check was interrupted. "
        "Look at the calendar before you write a second time (audit record 1)")
    assert backend.calendar[FIRST].price == Decimal("130")
    (record,) = store.audit_log()
    assert record["detail"]["read_error"] == "the check was interrupted"
    assert record["detail"]["verified"] is False and record["detail"]["before"] == OLD_RUN


def test_the_record_is_stored_even_when_the_check_ends_in_a_way_nobody_expected(store):
    backend = Flaky(1, RuntimeError("a defect"))
    plan = planned(backend, store)
    with pytest.raises(RuntimeError, match="a defect"):
        prices.apply_plan(backend, store, plan, csv_sha256="abc")
    (record,) = store.audit_log()
    assert record["detail"]["read_error"] == "the check did not finish"
    assert record["detail"]["verified"] is False and record["detail"]["write_error"] is None


def test_a_write_that_is_interrupted_is_read_back_and_recorded(store):
    """What had been sent stays sent: the record holds the prices before and after."""
    backend = StoppedHalfway()
    plan = planned(backend, store)
    with pytest.raises(WriteError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc")
    assert str(failed.value) == (
        "the write was interrupted. 2 date(s) do not match after re-reading: 2027-01-03: "
        "price is 100, expected 130; 2027-01-04: price is 100, expected 130 (audit record 1)")
    (record,) = store.audit_log()
    detail = record["detail"]
    assert detail["write_error"] == "the write was interrupted" and detail["read_error"] is None
    assert detail["before"] == OLD_RUN
    assert detail["after"] == [["2027-01-01", "2027-01-02", "130", 3],
                               ["2027-01-03", "2027-01-04", "100", 2]]
    assert (detail["verified"], detail["pending"]) == (False, False)


def test_an_interrupted_write_on_a_background_platform_says_dates_may_still_change(store):
    backend = StoppedHalfway(write_settle_seconds=60)
    plan = planned(backend, store)
    pauses: list[float] = []
    with pytest.raises(WriteError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc", sleep=pauses.append)
    assert str(failed.value) == (
        "the write was interrupted. fake applies a write in the background, so the dates it "
        "took may still change: read the calendar again in a few minutes (audit record 1)")
    assert pauses == [], "nothing is waited for after an interruption"
    (record,) = store.audit_log()
    assert record["detail"]["write_error"] == "the write was interrupted"


def test_a_refusal_made_before_anything_was_sent_passes_through_as_it_is(store):
    refusal = "130 cannot be written: the smallest amount in JPY is 1. Nothing was written."
    backend = Refusing(NotSentError(refusal), write_settle_seconds=60)
    plan = planned(backend, store)
    readings = backend.readings
    with pytest.raises(NotSentError) as refused:
        prices.apply_plan(backend, store, plan, csv_sha256="abc")
    assert str(refused.value) == refusal, "no sentence about re-reading or the background"
    assert backend.readings == readings + 1, "only the reading before the write"
    assert store.audit_log() == [], "nothing was sent, so there is no write to record"


@pytest.mark.parametrize("error", [
    BackendError("fake API error: HTTP 422 on PUT /calendar (The calendar is restricted)"),
    AuthError("fake accepts the token but refused PUT /calendar (HTTP 403)."),
])
def test_a_write_refused_as_a_whole_says_that_nothing_was_changed(store, error):
    backend = Refusing(error, write_settle_seconds=60)
    plan = planned(backend, store)
    pauses: list[float] = []
    with pytest.raises(WriteError) as refused:
        prices.apply_plan(backend, store, plan, csv_sha256="abc", sleep=pauses.append)
    text = str(refused.value)
    assert text == f"{str(error).rstrip('.')}. Nothing was changed (audit record 1)"
    assert "may still change" not in text and "do not match" not in text
    assert pauses == [], "a refusal is not waited for"
    detail = store.audit_log()[0]["detail"]
    assert detail["write_error"] == str(error)
    assert (detail["verified"], detail["pending"], detail["read_error"]) == (False, False, None)


def test_a_write_the_platform_may_hold_in_part_says_that_dates_may_still_change(store):
    error = WriteError("fake API error: HTTP 500 on PUT /calendar. The 60 date(s) sent "
                       "before that had been taken")
    backend = Refusing(error, write_settle_seconds=60)
    plan = planned(backend, store)
    with pytest.raises(WriteError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc")
    assert str(failed.value) == (
        f"{error}. fake applies a write in the background, so the dates it took may still "
        "change: read the calendar again in a few minutes (audit record 1)")
    assert "Nothing was changed" not in str(failed.value)


def test_on_a_platform_that_writes_at_once_a_failed_write_is_checked_by_reading(store):
    error = WriteError("fake reported problems for 1 of 2 calendar writes. Some changes may "
                       "still have been applied; re-read before retrying.")
    backend = Refusing(error)
    plan = planned(backend, store)
    with pytest.raises(WriteError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc")
    assert str(failed.value) == (
        "fake reported problems for 1 of 2 calendar writes. Some changes may still have been "
        "applied; re-read before retrying. 4 date(s) do not match after re-reading: "
        "2027-01-01: price is 100, expected 130; 2027-01-02: price is 100, expected 130; "
        "2027-01-03: price is 100, expected 130; 2027-01-04: price is 100, expected 130 "
        "(audit record 1)")


def test_a_failed_write_whose_check_fails_too_names_both(store):
    class Down(Refusing):
        """The calendar cannot be read any more once the write was tried."""

        tried = False

        def set_prices(self, ranges):
            self.tried = True
            raise self.error

        def get_calendar(self, start, end):
            if self.tried:
                raise BackendError("network error talking to fake (ConnectError)")
            return super().get_calendar(start, end)

    backend = Down(BackendError("fake API error: HTTP 422 on PUT /calendar"),
                   write_settle_seconds=60)
    plan = planned(backend, store)
    with pytest.raises(WriteError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc")
    assert str(failed.value) == (
        "fake API error: HTTP 422 on PUT /calendar. Nothing was changed. The calendar could "
        "not be read again after that: network error talking to fake (ConnectError) "
        "(audit record 1)")
    detail = store.audit_log()[0]["detail"]
    assert detail["write_error"] and detail["read_error"] and detail["after"] is None


def test_the_dry_run_refuses_a_price_the_calendar_cannot_hold(store):
    backend = Cents()
    backend.set_calendar(FIRST, date(2027, 1, 10), "100")
    wanted = [
        PriceRange(start=FIRST, end=LAST, price=Decimal("133.333")),
        PriceRange(start=date(2027, 1, 5), end=date(2027, 1, 6), price=Decimal("120.50")),
        PriceRange(start=date(2027, 1, 7), end=date(2027, 1, 8), price=Decimal("100.005")),
    ]
    with pytest.raises(RentalkitError) as refused:
        prices.make_plan(backend, store, wanted)
    assert str(refused.value) == (
        "133.333 (2027-01-01..2027-01-04); 100.005 (2027-01-07..2027-01-08) cannot be "
        "written: the smallest amount fake takes for this calendar is 0.01. Round the "
        "price in the file and try again.")
    assert not isinstance(refused.value, WriteError), "nothing was tried"
    assert backend.price_writes == []
    assert prices.make_plan(backend, store, wanted[1:2]).dates_total == 2


def test_a_backend_that_names_no_smallest_amount_takes_any_price(store):
    backend = FakeBackend()
    assert backend.price_step() is None
    assert planned(backend, store, "133.333").dates_changed == 4
