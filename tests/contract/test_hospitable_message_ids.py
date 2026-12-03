"""A Hospitable message that is first listed without the booking site's id and later with
it is one message: in the store it must end as one row, with what was kept for it.

While `platform_id` is 0 the id is derived from time, sender and text. All data here is
synthetic.
"""

from __future__ import annotations

from collections import Counter

import httpx
import pytest
import respx

from rentalkit.store import Store
from tests.fakes import make_reservation

from .harness import HospitableHarness

HOSP = HospitableHarness.base
PICTURE = "https://files.example.invalid/synthetic/id.png"


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def conversation(h: HospitableHarness, ids: tuple[str, str, str]) -> list[dict]:
    """The owner's reply, an automatic message and a guest's message with a picture."""
    base = {"platform": "airbnb", "reservation_id": h.r1_id, "attachments": []}
    reply, automatic, picture = ids
    return [
        base | {"platform_id": reply, "sender_type": "host", "body": "See you on Friday",
                "created_at": "2027-03-01T10:00:00Z"},
        base | {"platform_id": automatic, "sender_type": "host", "source": "automated",
                "body": "Your check-in guide", "created_at": "2027-03-01T10:05:00Z"},
        base | {"platform_id": picture, "sender_type": "guest", "body": "Here is my ID",
                "created_at": "2027-03-01T10:07:00Z",
                "attachments": [{"type": "image", "url": PICTURE}]},
    ]


def listed(router, h: HospitableHarness, data: list[dict]) -> None:
    router.get(f"{HOSP}/reservations/{h.r1_id}/messages").mock(
        return_value=httpx.Response(200, json={"data": data}))


class Run:
    """One adapter and one store over the same conversation, a minute between readings."""

    def __init__(self, router) -> None:
        self.router = router
        self.h = HospitableHarness()
        self.now = 1000.0
        self.backend = self.h.backend(clock=lambda: self.now)
        self.store = Store(":memory:")
        self.reservation = make_reservation(self.h.r1_id, "HMSYNTH001", backend="hospitable")
        self.store.upsert_reservations([self.reservation])

    def sync(self, data: list[dict]) -> list:
        listed(self.router, self.h, data)
        self.now += 61
        messages = self.backend.list_messages(self.h.r1_id)
        self.store.upsert_messages(self.reservation, messages)
        return messages

    def ids(self) -> list[str]:
        return [m.id for m in self.store.thread("HMSYNTH001")]


def test_a_message_that_gets_its_booking_site_id_later_stays_one_row(router) -> None:
    run = Run(router)
    first = run.sync(conversation(run.h, ("0", "0", "0")))
    assert all(m.id.startswith("m") and len(m.id) == 17 for m in first), "derived ids"
    assert run.ids() == [m.id for m in first]
    # The owner has read the conversation, and the picture was stored as a document.
    assert run.store.mark_local_read("HMSYNTH001") == 3
    (waiting,) = run.store.thread_attachments("HMSYNTH001")
    document = run.store.add_document(sha256="a" * 64, size=10, ext="png",
                                      mime_type="image/png", path="synthetic", attachment=waiting)
    run.store.set_attachment_status(waiting, "stored", document_id=document)

    run.sync(conversation(run.h, ("9001", "9002", "9003")))
    assert run.ids() == ["airbnb-9001", "airbnb-9002", "airbnb-9003"], "one row per message"
    thread = run.store.thread("HMSYNTH001")
    assert [m.body for m in thread] == ["See you on Friday", "Your check-in guide",
                                        "Here is my ID"]
    assert all(m.local_read for m in thread), "what was read stays read"
    (attachment,) = run.store.thread_attachments("HMSYNTH001")
    assert (attachment.message_id, attachment.status, attachment.document_id) == (
        "airbnb-9003", "stored", document), "the stored picture went with its message"
    (kept,) = run.store.documents("HMSYNTH001")
    assert kept.message_id == "airbnb-9003"

    run.sync(conversation(run.h, ("9001", "9002", "9003")))
    assert run.ids() == ["airbnb-9001", "airbnb-9002", "airbnb-9003"], "and it stays so"


def test_one_message_after_the_other_may_get_its_id(router) -> None:
    run = Run(router)
    run.sync(conversation(run.h, ("0", "0", "0")))
    run.sync(conversation(run.h, ("9001", "0", "0")))
    assert len(run.ids()) == 3 and run.ids()[0] == "airbnb-9001"
    run.sync(conversation(run.h, ("9001", "0", "9003")))
    run.sync(conversation(run.h, ("9001", "9002", "9003")))
    assert run.ids() == ["airbnb-9001", "airbnb-9002", "airbnb-9003"]
    assert len(run.store.thread_attachments("HMSYNTH001")) == 1


def pictures(h: HospitableHarness, ids: tuple[str, str]) -> list[dict]:
    """Two pictures without text sent in the same second: the same time, sender and
    (empty) text, so the derived id of the second one carries a number."""
    return [{"platform": "airbnb", "platform_id": platform_id, "reservation_id": h.r1_id,
             "sender_type": "guest", "body": "", "created_at": "2027-03-01T10:07:00Z",
             "attachments": [{"type": "image",
                              "url": f"https://files.example.invalid/synthetic/{name}.jpg"}]}
            for platform_id, name in zip(ids, ("front", "back"), strict=True)]


@pytest.mark.parametrize("steps", [
    [("7001", "7002")],
    [("7001", "0"), ("7001", "7002")],
    [("0", "7002"), ("7001", "7002")],
])
def test_two_pictures_of_the_same_second_stay_two_rows_when_their_ids_arrive(
        router, steps) -> None:
    run = Run(router)
    first = run.sync(pictures(run.h, ("0", "0")))
    assert first[1].id == first[0].id + "-2"
    for ids in steps:
        named = run.sync(pictures(run.h, ids))
        assert len(run.ids()) == 2, f"two messages after {ids}"
        rows = run.store.thread_attachments("HMSYNTH001")
        assert sorted(a.message_id for a in rows) == sorted(m.id for m in named)
        assert {a.message_id: a.url.rsplit("/", 1)[1] for a in rows} == {
            named[0].id: "front.jpg", named[1].id: "back.jpg"}, "each picture with its message"
    assert run.ids() == ["airbnb-7001", "airbnb-7002"]


def test_the_derived_id_of_a_picture_does_not_change_when_its_twin_gets_an_id(router) -> None:
    run = Run(router)
    first = run.sync(pictures(run.h, ("0", "0")))
    mixed = run.sync(pictures(run.h, ("7001", "0")))
    assert mixed[1].id == first[1].id, "still the second of the two"
    assert mixed[0].previous_ids[-1] == first[0].id


def as_earlier_versions_listed(messages: list) -> list:
    """Earlier versions named only the hash of time, sender and text as the id a message
    had before, so a message that got its id was stored a second time. They also numbered
    the messages without an id among themselves only."""
    seen: Counter[str] = Counter()
    earlier = []
    for m in messages:
        legacy, message_id = m.previous_ids[0], m.id
        if message_id.startswith("m"):
            seen[legacy] += 1
            message_id = f"m{legacy}" if seen[legacy] == 1 else f"m{legacy}-{seen[legacy]}"
        attachments = [a.model_copy(update={"message_id": message_id}) for a in m.attachments]
        earlier.append(m.model_copy(update={
            "id": message_id, "previous_ids": [legacy], "attachments": attachments}))
    return earlier


def test_a_store_that_already_holds_a_message_twice_is_put_right_at_the_next_sync(
        router) -> None:
    run = Run(router)
    run.sync(conversation(run.h, ("0", "0", "0")))
    assert run.store.mark_local_read("HMSYNTH001") == 3
    listed(router, run.h, conversation(run.h, ("9001", "9002", "9003")))
    run.now += 61
    named = run.backend.list_messages(run.h.r1_id)
    run.store.upsert_messages(run.reservation, as_earlier_versions_listed(named))
    assert len(run.ids()) == 6, "the state an earlier version left behind"

    run.sync(conversation(run.h, ("9001", "9002", "9003")))
    assert run.ids() == ["airbnb-9001", "airbnb-9002", "airbnb-9003"]
    assert all(m.local_read for m in run.store.thread("HMSYNTH001")), "read stays read"
    assert len(run.store.thread_attachments("HMSYNTH001")) == 1


def test_two_pictures_an_earlier_version_stored_four_times_end_as_two_rows(router) -> None:
    run = Run(router)
    first = run.sync(pictures(run.h, ("0", "0")))
    for ids in (("7001", "0"), ("7001", "7002")):
        listed(router, run.h, pictures(run.h, ids))
        run.now += 61
        run.store.upsert_messages(
            run.reservation, as_earlier_versions_listed(run.backend.list_messages(run.h.r1_id)))
    assert sorted(run.ids()) == sorted(
        ["airbnb-7001", "airbnb-7002", first[0].id, first[1].id]), \
        "the state an earlier version left behind"

    named = run.sync(pictures(run.h, ("7001", "7002")))
    assert run.ids() == ["airbnb-7001", "airbnb-7002"]
    rows = run.store.thread_attachments("HMSYNTH001")
    assert {a.message_id: a.url.rsplit("/", 1)[1] for a in rows} == {
        named[0].id: "front.jpg", named[1].id: "back.jpg"}
