"""Hospitable allows two readings of one conversation a minute. A reply and a link that
did not work both end the reuse of the last reading, so a third reading inside the minute
used to go out and was refused by the platform. Now it is not sent: the adapter knows
when it asked the last two times and says how long is left.

No real network, and the clock is handed in. All data is synthetic.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from rentalkit.errors import (
    AttachmentUnavailableError,
    AuthError,
    BackendError,
    RateLimitError,
    WriteError,
)
from rentalkit.services import messages
from rentalkit.store import Store
from tests.fakes import make_reservation

from .harness import HospitableHarness

HOSP = HospitableHarness.base
ATTACHMENT_URL = "https://files.example.invalid/synthetic/id.png"


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


class Desk:
    """One adapter, its conversation route and a clock the test moves."""

    def __init__(self, router) -> None:
        self.h = HospitableHarness()
        self.route = self.h.messages(router)
        self.h.send(router)
        router.get(ATTACHMENT_URL).mock(return_value=httpx.Response(403))
        self.now = 1000.0
        self.backend = self.h.backend(clock=lambda: self.now)

    def read(self, at: float) -> list:
        self.now = 1000.0 + at
        return self.backend.list_messages(self.h.r1_id)

    def reply(self, at: float) -> None:
        self.now = 1000.0 + at
        self.backend.send_message(self.h.r1_id, "See you soon")

    def refused(self, at: float) -> BackendError:
        with pytest.raises(BackendError) as caught:
            self.read(at)
        return caught.value


def left(seconds: int) -> str:
    return ("hospitable takes no more requests of this kind for the moment: this conversation "
            "was read twice within the last minute, which is all that is allowed, so it was "
            "not asked for again (the answer would have been HTTP 429). Try again in "
            f"{seconds} second{'' if seconds == 1 else 's'}.")


def test_a_third_reading_within_a_minute_is_not_sent_and_says_how_long_is_left(router) -> None:
    """The times the verifier measured: readings 1.5, 13.5, 24.1 and 30.0 s after the run,
    with a reply before each of the later ones."""
    desk = Desk(router)
    desk.read(1.5)
    desk.reply(10)
    desk.read(13.5)
    assert desk.route.call_count == 2, "a reply ends the reuse of the reading before it"
    desk.reply(20)
    error = desk.refused(24.1)
    assert str(error) == left(38)  # 1.5 + 60 - 24.1, rounded up
    assert str(desk.refused(30.0)) == left(32)
    assert desk.route.call_count == 2, "no third and no fourth request"
    assert not isinstance(error, RateLimitError | AuthError | WriteError), \
        "the limit of one conversation: nothing that stops a whole run"
    assert desk.h.sleeps == [], "and nothing waits for it"


def test_the_minute_is_counted_from_the_older_of_the_two_readings(router) -> None:
    desk = Desk(router)
    desk.read(0)
    desk.read(40)  # the first reading is too old to be used again
    assert desk.route.call_count == 2
    desk.reply(41)
    assert str(desk.refused(41.2)) == left(19)
    assert str(desk.refused(59.5)) == left(1)
    assert len(desk.read(60)) == 3, "the first of the two is a minute old"
    assert desk.route.call_count == 3
    desk.reply(61)
    assert str(desk.refused(62)) == left(38), "now counted from the reading at 40 s"
    assert len(desk.read(100)) == 3
    desk.reply(101)
    assert str(desk.refused(102)) == left(18), "and then from the one at 60 s"
    assert desk.route.call_count == 4 and desk.h.sleeps == []


def test_a_link_that_did_not_work_twice_does_not_lead_to_a_third_reading(router) -> None:
    desk = Desk(router)
    for at in (0, 2):
        (attachment,) = desk.read(at)[-1].attachments
        with pytest.raises(AttachmentUnavailableError):
            desk.backend.fetch_attachment(attachment)
    assert desk.route.call_count == 2, "each refused download is followed by a new reading"
    assert str(desk.refused(4)) == left(56)
    assert str(desk.refused(4.5)) == left(56)
    assert desk.route.call_count == 2


def test_a_reading_that_is_still_fresh_is_given_again_at_the_limit(router) -> None:
    """Refusing is for a reading that would need a request. One less than half a minute
    old is answered from memory, as before."""
    desk = Desk(router)
    desk.read(0)
    desk.reply(1)
    first = desk.read(2)
    assert [m.id for m in desk.read(30)] == [m.id for m in first]
    assert desk.route.call_count == 2 and desk.h.sleeps == []
    assert str(desk.refused(34)) == left(26), "the reading of 2 s is too old to be reused"


def test_each_conversation_has_its_own_minute(router) -> None:
    desk = Desk(router)
    other = router.get(f"{HOSP}/reservations/other/messages").mock(
        return_value=httpx.Response(200, json={"data": []}))
    desk.read(0)
    desk.reply(1)
    desk.read(2)
    desk.reply(3)
    desk.refused(4)
    desk.backend.list_messages("other")
    assert other.call_count == 1, "another conversation is read all the same"


def test_a_reading_the_platform_refused_counts_as_one_of_the_two(router) -> None:
    desk = Desk(router)
    desk.route.mock(side_effect=[
        httpx.Response(200, json={"data": []}),
        httpx.Response(429, json={"message": "Too Many Attempts."}),
    ])
    desk.read(0)
    with pytest.raises(BackendError, match="Too Many Attempts.*try again in a minute"):
        desk.read(40)
    assert str(desk.refused(45)) == left(15)
    assert desk.route.call_count == 2


def test_a_sync_reports_the_conversation_and_goes_on(router) -> None:
    """Through the message sync: the conversation that is at its limit is named as failed
    by its id, no request is made for it, and the run is not stopped."""
    desk = Desk(router)
    router.get(f"{HOSP}/reservations").mock(return_value=httpx.Response(200, json={"data": []}))
    store = Store(":memory:")
    reservation = make_reservation(desk.h.r1_id, "HMSYNTH001", backend="hospitable")
    store.upsert_reservations([reservation])
    desk.read(0)
    desk.reply(1)
    desk.read(2)
    desk.reply(3)
    desk.now = 1004.0
    result = messages.sync_messages(desk.backend, store, today=reservation.arrival)
    assert result.failed == [desk.h.r1_id] and result.threads == 0
    assert desk.route.call_count == 2
