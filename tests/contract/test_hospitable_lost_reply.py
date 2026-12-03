"""A reply to Hospitable whose answer is lost may have been sent: the error says to look
before sending it again. A reading of the conversation made before it is then out of
date, as it is after a reply that was answered, so the next reading must ask the
platform and not be given again from memory.

No real network, and the clock is handed in. All data is synthetic.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from rentalkit.errors import BackendError, WriteError

from .harness import HospitableHarness

HOSP = HospitableHarness.base


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


class Desk:
    """One adapter that has just read the conversation, and a clock the test moves."""

    def __init__(self, router) -> None:
        self.h = HospitableHarness()
        self.readings = self.h.messages(router)
        self.reply = router.post(f"{HOSP}/reservations/{self.h.r1_id}/messages")
        self.now = 1000.0
        self.backend = self.h.backend(clock=lambda: self.now)
        self.backend.list_messages(self.h.r1_id)

    def read_again(self, after: float) -> None:
        self.now += after
        self.backend.list_messages(self.h.r1_id)


def test_hospitable_a_reply_whose_answer_was_lost_ends_the_reuse_of_a_reading(router) -> None:
    desk = Desk(router)
    desk.reply.mock(side_effect=httpx.ReadTimeout("the answer did not arrive"))
    desk.now += 10
    with pytest.raises(WriteError):
        desk.backend.send_message(desk.h.r1_id, "See you soon")
    desk.read_again(5)
    assert desk.readings.call_count == 2, "the reading made before the reply is not given again"


def test_hospitable_a_refused_reply_leaves_the_reading_in_use(router) -> None:
    """Nothing changed on the platform, and a conversation can be read only twice a
    minute: the reading that is there is not thrown away."""
    desk = Desk(router)
    desk.reply.mock(return_value=httpx.Response(
        422, json={"message": "The body field is required."}))
    desk.now += 10
    with pytest.raises(BackendError) as refused:
        desk.backend.send_message(desk.h.r1_id, "See you soon")
    assert not isinstance(refused.value, WriteError)
    desk.read_again(5)
    assert desk.readings.call_count == 1
