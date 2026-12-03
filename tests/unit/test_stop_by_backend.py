"""Which failures stop the reading of the conversations depends on the backend: only a
request that its client tries again costs the waiting the stop is there to save. With
the real Smoobu adapter over a mocked transport, whose plain 500 is the platform's answer
to a wrong request and is not tried again."""

from __future__ import annotations

from datetime import date, timedelta

import httpx
import pytest
import respx

from rentalkit.backends.http import ApiClient
from rentalkit.errors import BackendError
from rentalkit.models import Message, Reservation
from rentalkit.services import messages
from rentalkit.services.documents import Vault
from rentalkit.services.sync import LAST_ERROR_KEY, LAST_SYNC_KEY, sync_all
from tests.contract.harness import SmoobuHarness
from tests.fakes import FakeBackend, make_reservation

TODAY = date(2027, 3, 1)
# What a platform may put into its answer: it must never reach a reason.
PLATFORM_WORDS = "Example Muller wrote: the code is 4711"
FIRST_ID = 880000


def booking(number: int) -> dict[str, object]:
    """A synthetic booking as Smoobu lists it, arriving `number` days from today."""
    arrival = TODAY + timedelta(days=number)
    return {"id": FIRST_ID + number, "reference-id": f"HMSYNTH{number:03}",
            "type": "reservation", "arrival": arrival.isoformat(),
            "departure": (arrival + timedelta(days=2)).isoformat(),
            "created-at": "2026-12-01 09:30", "apartment": {"id": 7007, "name": "Apartment"},
            "channel": {"id": 13, "name": "Airbnb"}, "guest-name": "Example Muller",
            "adults": 2, "children": 0, "price": 300, "is-blocked-booking": False}


@pytest.fixture
def smoobu():
    """Eight bookings at Smoobu. Returns the harness, the answers to give instead of a
    conversation (by booking number) and the numbers of the conversations asked for."""
    harness = SmoobuHarness()
    instead: dict[int, httpx.Response] = {}
    asked: list[int] = []

    def conversation(request: httpx.Request) -> httpx.Response:
        number = int(request.url.path.split("/")[-2]) - FIRST_ID
        asked.append(number)
        return instead.get(number) or httpx.Response(200, json={
            "page_count": 1, "page": 1,
            "messages": [{"id": 300 + number, "subject": "", "message": "Hello",
                          "messageHtml": "", "type": 1}]})

    with respx.mock() as router:
        router.get(f"{harness.base}/api/reservations").mock(return_value=httpx.Response(
            200, json={"page_count": 1, "page": 1,
                       "bookings": [booking(number) for number in range(1, 9)]}))
        router.get(url__regex=rf"{harness.base}/api/reservations/\d+/messages").mock(
            side_effect=conversation)
        yield harness, instead, asked


def test_conversations_smoobu_refuses_with_a_plain_500_do_not_stop_the_others(
        smoobu, store) -> None:
    """Three bookings in a row whose conversation Smoobu refuses, at once and at every
    run, must not keep every conversation after them from ever being read."""
    harness, instead, asked = smoobu
    for number in (1, 2, 3):
        instead[number] = httpx.Response(500, json={"status": 500, "detail": PLATFORM_WORDS})
    result = messages.sync_messages(harness.backend(), store, today=TODAY, days=30)
    assert asked == [1, 2, 3, 4, 5, 6, 7, 8], "each asked for once: a plain 500 is an answer"
    assert harness.sleeps == [], "which cost no waiting"
    assert result.threads == 5 and not result.gave_up
    assert result.failures() == "HTTP 500 (reservations HMSYNTH001, HMSYNTH002, HMSYNTH003)"
    assert sorted(store.thread_keys()) == [f"HMSYNTH{number:03}" for number in range(4, 9)]


def test_a_fault_of_smoobus_conversations_stays_an_error_at_every_run(
        smoobu, store, config, secrets) -> None:
    """Smoobu's client does not try a plain 500 again, so a fault of the place that
    hands out the conversations looks like each of them being refused. A run that is
    handed none must not turn that into a note and call itself a good run: its exit
    status and the Overview are all that says that no guest message is read."""
    harness, instead, asked = smoobu
    for number in range(1, 9):
        instead[number] = httpx.Response(500, json={"status": 500, "detail": PLATFORM_WORDS})
    backend, vault = harness.backend(), Vault(config.docs_dir, secrets)
    for run in (1, 2, 3):
        report = sync_all(backend, store, vault, config, reader=lambda data, ext: [])
        assert not report.ok and report.threads == 0, f"run {run}"
        assert report.errors[0].startswith(
            "messages: 8 conversation(s) were refused by smoobu. The next run asks for them "
            "again. HTTP 500 (reservations HMSYNTH001, ")
        assert not any("cannot be read" in note for note in report.notes)
        assert " error reservations=8 threads=0 " in store.get_meta(LAST_SYNC_KEY, "smoobu")
        assert store.get_meta(LAST_ERROR_KEY, "smoobu") == report.errors[0]
        assert PLATFORM_WORDS not in " ".join(report.errors + report.notes)
    assert len(asked) == 24 and harness.sleeps == []

    del instead[8]  # one is handed out: the other seven are refused by themselves
    report = sync_all(backend, store, vault, config, reader=lambda data, ext: [])
    assert report.ok and report.threads == 1
    (note,) = [note for note in report.notes if "cannot be read" in note]
    assert note.startswith("7 conversation(s) cannot be read: smoobu refuses each of them at "
                           "every run (HMSYNTH001: HTTP 500, ")


def in_order(asked: list[int]) -> list[int]:
    """The conversations asked for, each once, in the order of their first request."""
    return list(dict.fromkeys(asked))


def test_when_smoobu_does_not_answer_the_others_are_left_for_the_next_run(smoobu, store) -> None:
    harness, instead, asked = smoobu
    for number in range(1, 9):
        instead[number] = httpx.Response(503, json={"status": 503, "detail": PLATFORM_WORDS})
    result = messages.sync_messages(harness.backend(), store, today=TODAY, days=30)
    assert in_order(asked) == [1, 2, 3, 8], "three in a row, then one from the other end"
    assert len(asked) > 4, "each tried again, in vain"
    assert harness.sleeps, "each of them was waited for"
    assert result.threads == 0 and result.gave_up
    assert result.failures() == (
        "HTTP 503 (reservations HMSYNTH001, HMSYNTH002, HMSYNTH003, HMSYNTH008); not tried: "
        "the platform does not answer; the next run retries (4 conversations)")


def test_three_conversations_smoobu_fails_for_good_do_not_stop_the_others(smoobu, store) -> None:
    """Three bookings next to each other whose conversation answers 503 at every run:
    the one asked for from the other end answers, so the platform is there and the
    conversations after the three are read, in this run and in every later one."""
    harness, instead, asked = smoobu
    for number in (1, 2, 3):
        instead[number] = httpx.Response(503, json={"status": 503, "detail": PLATFORM_WORDS})
    result = messages.sync_messages(harness.backend(), store, today=TODAY, days=30)
    assert in_order(asked) == [1, 2, 3, 8, 4, 5, 6, 7]
    assert result.threads == 5 and not result.gave_up
    assert result.failures() == "HTTP 503 (reservations HMSYNTH001, HMSYNTH002, HMSYNTH003)"
    assert sorted(store.thread_keys()) == [f"HMSYNTH{number:03}" for number in range(4, 9)]


def booked(count: int) -> list[Reservation]:
    return [make_reservation(str(n), f"HMSYNTH{n:03}", arrival=TODAY + timedelta(days=n),
                             departure=TODAY + timedelta(days=n + 2))
            for n in range(1, count + 1)]


def answering(backend: FakeBackend, status: int, numbers: tuple[str, ...]) -> list[str]:
    """Make these conversations fail with this status; returns the list of those asked for."""
    asked: list[str] = []
    listing = backend.list_messages

    def reading(reservation_id: str) -> list[Message]:
        asked.append(reservation_id)
        if reservation_id in numbers:
            raise BackendError(f"fake API error: HTTP {status} on GET /reservations/"
                               f"{reservation_id}/messages ({PLATFORM_WORDS})")
        return listing(reservation_id)

    backend.list_messages = reading  # type: ignore[method-assign]
    return asked


CLIENTS = [
    (None, 500, True),  # the shared client as it is: every 5xx is tried again
    (frozenset({502, 503, 504}), 500, False),
    (frozenset({502, 503, 504}), 502, True),
    (frozenset({502, 503, 504}), 404, False),
]


def with_client(tried_again: frozenset[int] | None) -> FakeBackend:
    backend = FakeBackend()
    backend.reservations = booked(6)
    backend.client = ApiClient(  # type: ignore[attr-defined]
        backend="fake", base_url="https://api.example.invalid", sleep=lambda _: None,
        retry_statuses=tried_again)
    return backend


@pytest.mark.parametrize(("tried_again", "status", "stops"), CLIENTS)
def test_only_what_the_client_tries_again_counts_towards_the_stop(
        store, tried_again, status, stops) -> None:
    """Every conversation fails the same way. Where the client tries that failure again
    the run gives up after three and one from the other end; where it does not, each
    conversation is asked for."""
    backend = with_client(tried_again)
    asked = answering(backend, status, ("1", "2", "3", "4", "5", "6"))
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert asked == (["1", "2", "3", "6"] if stops else ["1", "2", "3", "4", "5", "6"])
    assert result.gave_up is stops and result.threads == 0


@pytest.mark.parametrize(("tried_again", "status", "counts"), CLIENTS)
def test_three_in_a_row_that_fail_for_good_do_not_keep_the_others_from_being_read(
        store, tried_again, status, counts) -> None:
    """Only the first three fail. Where their failure counts towards the stop, the next
    one is asked for from the other end of the list; it answers, and the reading goes on."""
    backend = with_client(tried_again)
    asked = answering(backend, status, ("1", "2", "3"))
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert asked == (["1", "2", "3", "6", "4", "5"] if counts
                     else ["1", "2", "3", "4", "5", "6"])
    assert not result.gave_up and result.threads == 3
    assert result.failed == ["1", "2", "3"]
