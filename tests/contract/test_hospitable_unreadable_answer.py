"""Hospitable takes a reply or a price write (HTTP 202) and its answer cannot be read:
the body says it is compressed and is not.

The owner must be told that the request may have been carried out, in the words used
for an answer that was lost on the way, and a price write must leave its audit record.
Against the mocked API; all data is synthetic.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal

import httpx
import pytest
import respx

from rentalkit.backends.util import daterange
from rentalkit.errors import BackendError, WriteError
from rentalkit.models import PriceRange
from rentalkit.services import prices
from rentalkit.store import Store

from .harness import HospitableHarness

HOSP = HospitableHarness.base
FIRST, LAST = date(2027, 4, 4), date(2027, 4, 13)
MAYBE = ("network error talking to hospitable (DecodingError). The request had been sent and "
         "may have been carried out: look on hospitable before you repeat it.")


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def unreadable(status: int) -> Callable[[httpx.Request], httpx.Response]:
    """Answers with a body that is announced as gzip and is not. It is handed over as a
    stream, so it is decoded inside the client, as on a real connection."""

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"content-encoding": "gzip"},
                              stream=httpx.ByteStream(b"this is not gzip"))

    return answer


def calendar(request: httpx.Request) -> httpx.Response:
    """Any span of the calendar at one price."""
    start = date.fromisoformat(request.url.params["start_date"])
    end = date.fromisoformat(request.url.params["end_date"])
    days = [{"date": day.isoformat(), "price": {"amount": 12000, "currency": "EUR"},
             "min_stay": 2, "status": {"available": True}} for day in daterange(start, end)]
    return httpx.Response(200, json={"data": {"days": days}})


def test_hospitable_a_reply_whose_answer_cannot_be_read_says_to_look_before_sending_again(
        router) -> None:
    h = HospitableHarness()
    sent = router.post(f"{HOSP}/reservations/{h.r1_id}/messages").mock(
        side_effect=unreadable(202))
    with pytest.raises(WriteError) as failed:
        h.backend().send_message(h.r1_id, "See you soon")
    assert str(failed.value) == MAYBE
    assert sent.call_count == 1, "the reply is not sent a second time"


def test_hospitable_a_price_write_whose_answer_cannot_be_read_is_recorded(router) -> None:
    h = HospitableHarness()
    router.get(f"{HOSP}/properties/{h.prop}/calendar").mock(side_effect=calendar)
    write = router.put(f"{HOSP}/properties/{h.prop}/calendar").mock(side_effect=unreadable(202))
    backend = h.backend()
    store = Store(":memory:")
    plan = prices.make_plan(
        backend, store, [PriceRange(start=FIRST, end=LAST, price=Decimal("135.50"))])
    pauses: list[float] = []
    with pytest.raises(WriteError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc", sleep=pauses.append)
    assert str(failed.value) == (
        f"{MAYBE} hospitable applies a write in the background, so the dates it took may "
        "still change: read the calendar again in a few minutes (audit record 1)")
    assert write.call_count == 1 and pauses == []
    (record,) = store.audit_log()
    detail = record["detail"]
    assert record["action"] == "prices.apply" and detail["write_error"] == MAYBE
    assert detail["before"] == [["2027-04-04", "2027-04-13", "120.00", 2]]
    assert (detail["verified"], detail["pending"]) == (False, False)


def test_hospitable_a_conversation_whose_answer_cannot_be_read_is_a_clean_error(router) -> None:
    h = HospitableHarness()
    asked = router.get(f"{HOSP}/reservations/{h.r1_id}/messages").mock(
        side_effect=unreadable(200))
    with pytest.raises(BackendError) as failed:
        h.backend().list_messages(h.r1_id)
    assert str(failed.value) == "network error talking to hospitable (DecodingError)"
    assert not isinstance(failed.value, WriteError)
    assert asked.call_count == 5, "a reading is tried again"
