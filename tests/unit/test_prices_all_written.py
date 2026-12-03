"""A platform that writes at once took the whole write, and the command does not learn
it: the answer is lost on the way, or the command is interrupted after the last part.

The reading after such a write shows every date as written, and the error must say so.
By itself "the write was interrupted" leaves open what became of the dates, and "look on
the platform" sends the owner to do what the command has just done.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from rentalkit.errors import BackendError, WriteError
from rentalkit.models import PriceRange
from rentalkit.services import prices
from rentalkit.store import Store
from tests.fakes import FakeBackend

FIRST, LAST = date(2027, 1, 1), date(2027, 1, 4)
LOST = ("network error talking to fake (ReadTimeout). The request had been sent and may have "
        "been carried out: look on fake before you repeat it.")
SHOWS = "The calendar was read again and every date shows the new values"


class AllWritten(FakeBackend):
    """Every date is written, and then the call ends as if it had not been."""

    def __init__(self, ending: BaseException, **caps) -> None:
        super().__init__(**caps)
        self.ending = ending

    def set_prices(self, ranges):
        super().set_prices(ranges)
        raise self.ending


@pytest.fixture
def store() -> Store:
    return Store(":memory:")


def failed_apply(backend: FakeBackend, store: Store) -> tuple[str, dict]:
    backend.set_calendar(FIRST, LAST, "100")
    plan = prices.make_plan(
        backend, store, [PriceRange(start=FIRST, end=LAST, price=Decimal("130"), min_stay=3)])
    with pytest.raises(WriteError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc", sleep=lambda _: None)
    (record,) = store.audit_log()
    return str(failed.value), record["detail"]


def test_an_interrupted_write_that_went_out_whole_says_what_the_reading_showed(store) -> None:
    text, detail = failed_apply(AllWritten(KeyboardInterrupt()), store)
    assert text == f"the write was interrupted. {SHOWS} (audit record 1)"
    assert detail["write_error"] == "the write was interrupted" and detail["mismatches"] == []
    assert detail["after"] == [["2027-01-01", "2027-01-04", "130", 3]]
    assert detail["verified"] is False, "a write that did not end is not recorded as verified"


def test_a_write_whose_answer_was_lost_says_what_the_reading_showed(store) -> None:
    text, detail = failed_apply(AllWritten(WriteError(LOST)), store)
    assert text == f"{LOST} {SHOWS} (audit record 1)"
    assert detail["write_error"] == LOST and detail["mismatches"] == []


def test_dates_that_differ_are_still_listed_and_nothing_is_said_to_show(store) -> None:
    class HalfWritten(FakeBackend):
        def set_prices(self, ranges):
            (wanted,) = ranges
            super().set_prices([wanted.model_copy(update={"end": date(2027, 1, 2)})])
            raise KeyboardInterrupt

    text, _ = failed_apply(HalfWritten(), store)
    assert text.startswith("the write was interrupted. 2 date(s) do not match after re-reading: ")
    assert SHOWS not in text


def test_on_a_background_platform_a_reading_right_after_the_write_proves_nothing(store) -> None:
    text, _ = failed_apply(AllWritten(WriteError(LOST), write_settle_seconds=60), store)
    assert text == (
        f"{LOST} fake applies a write in the background, so the dates it took may still "
        "change: read the calendar again in a few minutes (audit record 1)")


def test_nothing_is_said_to_show_when_the_calendar_could_not_be_read(store) -> None:
    class Blind(AllWritten):
        def get_calendar(self, start, end):
            if self.price_writes:
                raise BackendError("fake API error: HTTP 502 on GET /calendar")
            return super().get_calendar(start, end)

    text, detail = failed_apply(Blind(KeyboardInterrupt()), store)
    assert text == ("the write was interrupted. The calendar could not be read again after "
                    "that: fake API error: HTTP 502 on GET /calendar (audit record 1)")
    assert detail["after"] is None
