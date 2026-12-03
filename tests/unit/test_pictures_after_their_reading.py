"""A picture is asked for right after the reading that gave its link, and a run that has
stopped asking uses up no try.

A link to a picture may stop working within minutes. A run that reads every conversation
first and downloads afterwards asks for the first pictures with links as old as the whole
reading: with a few hundred conversations they are refused, and the pictures end as
missed. So each conversation's pictures are asked for before the next conversation is
read; what the caller has just read comes first; and a link of the caller that is refused
is tried once more, with the link of a new reading, before the refusal counts.

When the platform does not answer, the run stops asking: a picture whose conversation
would have to be read waits for the next run, and none of its tries is used, also when
its conversation is one of those that were asked and got no answer. The same holds for
a conversation that was only read too often within a minute.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from rentalkit.errors import AttachmentUnavailableError, BackendError
from rentalkit.models import Attachment, Message, Sender
from rentalkit.services import documents
from rentalkit.services.documents import MAX_UNREAD_IN_A_ROW, READ_TOO_SOON, Vault
from rentalkit.store import Store
from tests.fakes import PNG, FakeBackend, make_reservation

TODAY = date(2027, 3, 1)
UNREAD = "the conversation could not be read again (BackendError)"


def code(n: int) -> str:
    return f"HMSYNTH{n:03}"


class Platform(FakeBackend):
    """Stays 1 to `stays` that ended long ago, the later the number the later the
    arrival, each with `pictures` pictures in one message of its conversation. Every
    reading hands out new links. Each call is noted in order: ("read", reservation id) or
    ("fetch", message id), and takes one second of a clock kept here. With `lifetime`, a
    link is refused when it is asked for more than that many seconds after the reading
    that handed it out. A conversation can be made to get no answer (HTTP 503), to be
    refused (HTTP 404) or to ask to wait (HTTP 429)."""

    def __init__(self, stays: int, pictures: int = 1, *, lifetime: int | None = None) -> None:
        super().__init__()
        self.calls: list[tuple[str, str]] = []
        self.clock = 0
        self.lifetime = lifetime
        self.down: set[str] = set()
        self.gone: set[str] = set()
        self.too_soon: set[str] = set()
        self.withdrawn: set[str] = set()  # messages whose pictures the storage refuses
        self._handed_out: dict[str, int] = {}
        for n in range(1, stays + 1):
            arrival = TODAY - timedelta(days=500 - n)
            self.reservations.append(make_reservation(
                str(n), code(n), arrival=arrival, departure=arrival + timedelta(days=2)))
            self.threads[str(n)] = [Message(
                backend="fake", id=f"m{n}", reservation_id=str(n), sender=Sender.guest,
                sent_at=datetime.combine(arrival, datetime.min.time(), tzinfo=UTC),
                body="my ID",
                attachments=[Attachment(backend="fake", message_id=f"m{n}", index=index)
                             for index in range(pictures)])]
            for index in range(pictures):
                self.blobs[(f"m{n}", index)] = PNG + f"-{n}-{index}".encode()

    def list_messages(self, reservation_id: str) -> list[Message]:
        self.calls.append(("read", reservation_id))
        self.clock += 1
        what = f"GET /reservations/{reservation_id}/messages"
        if reservation_id in self.down:
            raise BackendError(f"fake API error: HTTP 503 on {what}")
        if reservation_id in self.gone:
            raise BackendError(f"fake API error: HTTP 404 on {what}")
        if reservation_id in self.too_soon:
            raise BackendError("fake takes no more requests of this kind for the moment "
                               f"(HTTP 429 on {what}): try again in a minute")
        thread = []
        for message in super().list_messages(reservation_id):
            links = []
            for attachment in message.attachments:
                link = (f"https://files.example.invalid/{attachment.message_id}/"
                        f"{attachment.index}?handed-out={self.clock}")
                self._handed_out[link] = self.clock
                links.append(attachment.model_copy(update={"url": link}))
            thread.append(message.model_copy(update={"attachments": links}))
        return thread

    def fetch_attachment(self, attachment: Attachment) -> bytes:
        self.calls.append(("fetch", attachment.message_id))
        self.clock += 1
        handed_out = self._handed_out.get(attachment.url or "")
        expired = (handed_out is None or self.lifetime is not None
                   and self.clock - handed_out > self.lifetime)
        if expired or attachment.message_id in self.withdrawn:
            raise AttachmentUnavailableError(
                f"the link of message {attachment.message_id} answered HTTP 403: it has "
                "expired or was withdrawn")
        return self.blobs[(attachment.message_id, attachment.index)]

    def readings(self) -> list[str]:
        return [what for kind, what in self.calls if kind == "read"]


def earlier(store: Store, backend: Platform, stays: range | None = None) -> None:
    """Store these conversations (all of them, when not told) the way an earlier version
    left the older ones: the text, with nothing on record about what it announces or
    about the reading."""
    store.upsert_reservations(backend.reservations)
    for reservation in backend.reservations:
        if stays is None or int(reservation.backend_id) in stays:
            store.upsert_messages(reservation, backend.threads[reservation.backend_id],
                                  attachments=False)
            store._db.execute("DELETE FROM attachments WHERE res_key = ?", (reservation.key,))
            store._db.execute("DELETE FROM thread_readings WHERE res_key = ?",
                              (reservation.key,))
    store._db.commit()


def read_by_the_caller(
    store: Store, backend: Platform, stays: range
) -> dict[tuple[str, int], Attachment]:
    """Read these conversations the way a sync of the messages does, just before the
    downloads: what they announce is on record, and the links are handed over."""
    store.upsert_reservations(backend.reservations)
    fresh: dict[tuple[str, int], Attachment] = {}
    for n in stays:
        thread = backend.list_messages(str(n))
        store.upsert_messages(backend.reservations[n - 1], thread, attachments=True)
        fresh.update({(a.message_id, a.index): a for m in thread for a in m.attachments})
    return fresh


def waiting(store: Store, backend: Platform, stays: range) -> None:
    """The pictures of these conversations are known from an earlier run and still wait:
    the run has to read each conversation again for a link."""
    read_by_the_caller(store, backend, stays)
    backend.calls.clear()


def tries(store: Store) -> dict[str, tuple[str, int]]:
    """State and tries used of every picture that is not stored, by message id."""
    return {row.message_id: (row.status, row.attempts)
            for row in store.attachments("fake", ["pending", "missed"])}


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


# ------------------------------------------------------------------- the order


def test_the_pictures_of_an_earlier_conversation_are_asked_for_before_the_next_is_read(
    store, vault
) -> None:
    backend = Platform(3, pictures=2)
    earlier(store, backend)
    result = documents.sync_documents(backend, store, vault, past=True)
    assert backend.calls == [
        ("read", "3"), ("fetch", "m3"), ("fetch", "m3"),
        ("read", "2"), ("fetch", "m2"), ("fetch", "m2"),
        ("read", "1"), ("fetch", "m1"), ("fetch", "m1"),
    ]
    assert (result.earlier_read, result.stored, result.earlier_left) == (3, 6, 0)


def test_the_pictures_of_a_conversation_read_again_are_asked_for_before_the_next_is_read(
    store, vault
) -> None:
    backend = Platform(3, pictures=2)
    waiting(store, backend, range(1, 4))
    result = documents.sync_documents(backend, store, vault)
    assert backend.calls == [
        ("read", "1"), ("fetch", "m1"), ("fetch", "m1"),
        ("read", "2"), ("fetch", "m2"), ("fetch", "m2"),
        ("read", "3"), ("fetch", "m3"), ("fetch", "m3"),
    ]
    assert result.stored == 6


def test_what_the_caller_has_just_read_is_asked_for_before_anything_else_is_read(
    store, vault
) -> None:
    backend = Platform(4)
    earlier(store, backend, range(1, 3))
    fresh = read_by_the_caller(store, backend, range(3, 5))
    backend.calls.clear()
    result = documents.sync_documents(backend, store, vault, fresh=fresh, past=True)
    assert backend.calls == [
        ("fetch", "m3"), ("fetch", "m4"),
        ("read", "2"), ("fetch", "m2"),
        ("read", "1"), ("fetch", "m1"),
    ]
    assert (result.stored, result.earlier_read) == (4, 2)


def test_the_pictures_of_150_earlier_stays_are_stored_in_one_run_with_links_that_live_briefly(
    store, vault
) -> None:
    """Every picture is asked for within three seconds of its reading; a link works for
    five. Read first and downloaded afterwards, all but the last would be refused."""
    backend = Platform(150, pictures=3, lifetime=5)
    earlier(store, backend)
    result = documents.sync_documents(backend, store, vault, past=True, relists=300)
    assert (result.earlier_read, result.earlier_left) == (150, 0)
    assert (result.stored, result.missed, result.failed, result.later) == (450, [], [], 0)
    assert len(store.documents()) == 450 and tries(store) == {}
    assert len(backend.readings()) == 150, "each conversation read once"


def test_a_link_refused_right_after_its_own_reading_is_the_answer(store, vault) -> None:
    backend = Platform(2)
    earlier(store, backend)
    backend.withdrawn = {"m2"}
    result = documents.sync_documents(backend, store, vault, past=True)
    assert backend.calls == [("read", "2"), ("fetch", "m2"), ("read", "1"), ("fetch", "m1")], \
        "no second reading: the link was as new as a link can be"
    assert (result.stored, result.missed) == (1, ["m2"])
    assert tries(store) == {"m2": ("missed", 1)}


# -------------------------------------------------- a link of the caller that is old


def test_links_of_the_caller_that_went_stale_are_fetched_through_one_new_reading_each(
    store, vault
) -> None:
    backend = Platform(6, lifetime=20)
    fresh = read_by_the_caller(store, backend, range(1, 4))
    backend.clock += 100  # the caller went on reading, for longer than a link lives
    fresh.update(read_by_the_caller(store, backend, range(4, 7)))
    backend.calls.clear()
    result = documents.sync_documents(backend, store, vault, fresh=fresh)
    assert backend.calls == [
        ("fetch", "m1"), ("fetch", "m2"), ("fetch", "m3"),  # refused: the links are old
        ("fetch", "m4"), ("fetch", "m5"), ("fetch", "m6"),
        ("read", "1"), ("fetch", "m1"),
        ("read", "2"), ("fetch", "m2"),
        ("read", "3"), ("fetch", "m3"),
    ]
    assert (result.stored, result.missed, result.failed, result.later) == (6, [], [], 0)
    assert {row.message_id: row.attempts for row in store.attachments("fake", ["stored"])} == {
        "m1": 2, "m2": 2, "m3": 2, "m4": 1, "m5": 1, "m6": 1}


def test_a_stale_link_of_the_caller_whose_new_link_is_refused_too_is_missed(
    store, vault
) -> None:
    backend = Platform(1, lifetime=20)
    fresh = read_by_the_caller(store, backend, range(1, 2))
    backend.clock += 100
    backend.withdrawn = {"m1"}
    backend.calls.clear()
    result = documents.sync_documents(backend, store, vault, fresh=fresh)
    assert backend.calls == [("fetch", "m1"), ("read", "1"), ("fetch", "m1")]
    assert result.missed == ["m1"] and tries(store) == {"m1": ("missed", 2)}, \
        "only the second answer is final"


def test_a_run_reads_no_more_conversations_than_it_may_whatever_the_reason(
    store, vault
) -> None:
    backend = Platform(6, lifetime=20)
    earlier(store, backend, range(1, 3))
    waiting(store, backend, range(3, 5))
    fresh = read_by_the_caller(store, backend, range(5, 7))
    backend.clock += 100  # the caller's links are old by now
    backend.calls.clear()
    result = documents.sync_documents(backend, store, vault, fresh=fresh, past=True, relists=3)
    assert backend.readings() == ["2", "1", "3"], \
        "the earlier ones first, then one of those whose pictures wait"
    assert (result.earlier_read, result.stored, result.later) == (2, 3, 3)
    assert tries(store) == {"m4": ("pending", 0), "m5": ("pending", 1), "m6": ("pending", 1)}, \
        "a refused link of the caller has used its try; nothing is missed"

    backend.calls.clear()
    result = documents.sync_documents(backend, store, vault, relists=3)
    assert sorted(backend.readings()) == ["4", "5", "6"]
    assert (result.stored, result.later) == (3, 0) and tries(store) == {}


# ------------------------------------------------- a run that has stopped asking


def test_once_the_earlier_conversations_got_no_answer_one_waiting_conversation_is_asked(
    store, vault
) -> None:
    """Three earlier conversations in a row without an answer may be three that fail for
    good, so one conversation of a waiting picture is asked all the same. It gets no
    answer either: the platform is not answering, and nothing more is asked."""
    assert MAX_UNREAD_IN_A_ROW == 3
    backend = Platform(10)
    waiting(store, backend, range(1, 6))
    earlier(store, backend, range(6, 11))
    backend.down = {str(n) for n in range(1, 11)}
    for _ in range(9):  # more runs than a picture has tries
        backend.calls.clear()
        result = documents.sync_documents(backend, store, vault, past=True, relists=300)
        asked = backend.readings()
        assert len(backend.calls) == 4 and set(asked[:3]) <= {"6", "7", "8", "9", "10"}, \
            "three earlier conversations in a row without an answer"
        assert asked[3] in {"1", "2", "3", "4", "5"}, \
            "then one of those whose pictures wait, and nothing after that"
        assert (result.earlier_read, result.earlier_left, len(result.earlier_failed)) == (0, 5, 3)
        assert (result.later, result.failed, result.missed) == (5, [], [])
    assert set(tries(store).values()) == {("pending", 0)}, "no try was used"

    backend.down.clear()
    result = documents.sync_documents(backend, store, vault, past=True, relists=300)
    assert (result.stored, result.earlier_left, result.later) == (10, 0, 0)


def test_three_earlier_conversations_that_never_answer_do_not_starve_the_waiting_pictures(
    store, vault
) -> None:
    """The earlier conversations that failed before come last and together, and a
    missing answer is never counted against one of them: three that give no answer for
    good end the earlier step the same way at every run. The pictures of the other
    stays, which are known and wait, must still be fetched by the same command."""
    backend = Platform(10)
    waiting(store, backend, range(1, 8))
    earlier(store, backend, range(8, 11))
    backend.down = {"8", "9", "10"}
    result = documents.sync_documents(backend, store, vault, past=True, relists=300)
    assert backend.readings() == ["10", "9", "8", "1", "2", "3", "4", "5", "6", "7"]
    assert (result.stored, result.later, result.failed, result.missed) == (7, 0, [], [])
    assert sorted(result.earlier_failed) == [code(8), code(9), code(10)]
    assert (result.earlier_read, result.earlier_left) == (0, 3)
    assert tries(store) == {}, "every waiting picture is stored"

    backend.calls.clear()  # the next run: the three still fail, and nothing else waits
    result = documents.sync_documents(backend, store, vault, past=True, relists=300)
    assert len(backend.readings()) == 3 and (result.stored, result.later) == (0, 0)


def test_a_waiting_conversation_that_is_refused_shows_that_the_platform_answers(
    store, vault
) -> None:
    """The one asked after the earlier step stopped is refused (HTTP 404): that is the
    platform's answer about it, so the platform is there and the others are asked."""
    backend = Platform(8)
    waiting(store, backend, range(1, 6))
    earlier(store, backend, range(6, 9))
    backend.down = {"6", "7", "8"}
    backend.gone = {"1"}
    result = documents.sync_documents(backend, store, vault, past=True, relists=300)
    assert backend.readings() == ["8", "7", "6", "1", "2", "3", "4", "5"]
    assert (result.stored, result.failed, result.later) == (4, ["m1"], 0)


def test_a_waiting_conversation_read_too_soon_does_not_start_the_asking_again(
    store, vault
) -> None:
    """Asked to wait says nothing about the platform: only one is asked after the stop."""
    backend = Platform(8)
    waiting(store, backend, range(1, 6))
    earlier(store, backend, range(6, 9))
    backend.down = {"6", "7", "8"}
    backend.too_soon = {"1"}
    result = documents.sync_documents(backend, store, vault, past=True, relists=300)
    assert backend.readings() == ["8", "7", "6", "1"]
    assert (result.stored, result.failed, result.missed, result.later) == (0, [], [], 5)
    assert set(tries(store).values()) == {("pending", 0)}


def test_the_one_asked_after_the_stop_is_among_the_readings_a_run_may_make(
    store, vault
) -> None:
    backend = Platform(8)
    waiting(store, backend, range(1, 6))
    earlier(store, backend, range(6, 9))
    backend.down = {"6", "7", "8"}
    result = documents.sync_documents(backend, store, vault, past=True, relists=3)
    assert backend.readings() == ["8", "7", "6"], "three readings were allowed"
    assert (result.stored, result.later) == (0, 5)


def test_the_conversations_of_waiting_pictures_are_not_all_asked_for_when_none_answers(
    store, vault
) -> None:
    backend = Platform(8)
    waiting(store, backend, range(1, 9))
    backend.down = {str(n) for n in range(1, 9)}
    result = documents.sync_documents(backend, store, vault)
    assert backend.calls == [("read", "1"), ("read", "2"), ("read", "3")], \
        "three in a row without an answer: the platform is taken not to be answering"
    assert (result.failed, result.missed, result.later) == ([], [], 8)
    assert set(tries(store).values()) == {("pending", 0)}, \
        "no try is used: not of those that were not asked for, and not of the three asked"
    assert {row.message_id: row.error for row in store.attachments("fake", ["pending"])} == {
        **{f"m{n}": UNREAD for n in (1, 2, 3)},
        **{f"m{n}": None for n in (4, 5, 6, 7, 8)}}, \
        "the three that were asked keep the reason, so the pages can say why they wait"


def test_a_platform_that_gives_no_answer_run_after_run_costs_no_picture_a_try(
    store, vault
) -> None:
    """Three conversations wait, so every run asks for all of them before it stops."""
    backend = Platform(3)
    waiting(store, backend, range(1, 4))
    backend.down = {"1", "2", "3"}
    for _ in range(9):  # more runs than a picture has tries
        backend.calls.clear()
        result = documents.sync_documents(backend, store, vault, relists=300)
        assert sorted(backend.readings()) == ["1", "2", "3"]
        assert (result.later, result.failed, result.missed) == (3, [], [])
    assert tries(store) == {f"m{n}": ("pending", 0) for n in (1, 2, 3)}

    backend.down.clear()
    assert documents.sync_documents(backend, store, vault).stored == 3, \
        "the platform is back: a plain run has them"


def test_in_a_run_that_stops_asking_no_conversation_without_an_answer_costs_a_try(
    store, vault
) -> None:
    backend = Platform(7)
    waiting(store, backend, range(1, 8))
    backend.down = {"1", "3", "4", "5"}
    result = documents.sync_documents(backend, store, vault)
    assert backend.readings() == ["1", "2", "3", "4", "5"], "three in a row end it"
    assert (result.stored, result.failed, result.later) == (1, [], 6)
    assert set(tries(store).values()) == {("pending", 0)}, \
        "also the first one, which got no answer before the three in a row"


def test_a_conversation_without_an_answer_in_a_run_that_goes_on_has_used_a_try(
    store, vault
) -> None:
    backend = Platform(5)
    waiting(store, backend, range(1, 6))
    backend.down = {"1", "2", "4"}
    result = documents.sync_documents(backend, store, vault)
    assert backend.readings() == ["1", "2", "3", "4", "5"], "never three in a row"
    assert (result.stored, sorted(result.failed), result.later) == (2, ["m1", "m2", "m4"], 0)
    assert tries(store) == {f"m{n}": ("pending", 1) for n in (1, 2, 4)}
    assert {row.error for row in store.attachments("fake", ["pending"])} == {UNREAD}


def test_a_conversation_the_platform_refuses_does_not_count_towards_that_stop(
    store, vault
) -> None:
    backend = Platform(6)
    waiting(store, backend, range(1, 7))
    backend.down = {"1", "2", "4"}
    backend.gone = {"3"}
    result = documents.sync_documents(backend, store, vault)
    assert backend.readings() == ["1", "2", "3", "4", "5", "6"]
    assert (result.stored, result.later) == (2, 0)
    assert sorted(result.failed) == ["m1", "m2", "m3", "m4"]


def test_a_conversation_that_was_only_read_too_soon_costs_its_pictures_no_try(
    store, vault
) -> None:
    backend = Platform(4)
    waiting(store, backend, range(1, 5))
    backend.too_soon = {"1", "2", "3"}
    for run in range(9):  # more runs than a picture has tries
        backend.calls.clear()
        result = documents.sync_documents(backend, store, vault)
        assert (result.later, result.failed, result.missed) == (3, [], [])
        if run == 0:
            assert backend.readings() == ["1", "2", "3", "4"], "and the run goes on"
            assert result.stored == 1
    assert tries(store) == {f"m{n}": ("pending", 0) for n in (1, 2, 3)}
    assert {row.error for row in store.attachments("fake", ["pending"])} == {READ_TOO_SOON}, \
        "the reason says why they wait"

    backend.too_soon.clear()
    assert documents.sync_documents(backend, store, vault).stored == 3
