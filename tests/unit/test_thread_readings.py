"""Which conversations were read, and the ones an earlier version stored as text.

Every reading of a conversation is put on record. A stored conversation without such a
record was never checked for attachments: `docs sync --past` reads those again, a
limited number in one run, and one that cannot be read does not hold up the others.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from rentalkit.errors import AuthError, BackendError, NotSupportedError, RateLimitError
from rentalkit.models import Attachment, Message, Sender
from rentalkit.services import documents, messages
from rentalkit.services.documents import Vault
from rentalkit.store import Store
from tests.fakes import PNG, FakeBackend, make_reservation

TODAY = date(2027, 3, 1)


def code(n: int) -> str:
    return f"HMSYNTH00{n}"


def picture(n: int) -> bytes:
    return PNG + f"-of-stay-{n}".encode()


class Platform(FakeBackend):
    """Stays 1 to `stays`, the later the number the later the arrival, each with one
    picture in its conversation. Counts the readings; some can be made to fail."""

    def __init__(self, stays: int = 3) -> None:
        super().__init__()
        self.readings: list[str] = []
        self.down: set[str] = set()
        self.refusal: Exception | None = None
        for n in range(1, stays + 1):
            self.reservations.append(make_reservation(
                str(n), code(n), arrival=date(2026, n, 10), departure=date(2026, n, 14)))
            self.threads[str(n)] = [Message(
                backend="fake", id=f"m{n}", reservation_id=str(n), sender=Sender.guest,
                sent_at=datetime(2026, n, 1, 10, 0, tzinfo=UTC), body="my ID",
                attachments=[Attachment(backend="fake", message_id=f"m{n}",
                                        url=f"https://files.example.invalid/m{n}")])]
            self.blobs[(f"m{n}", 0)] = picture(n)

    def list_messages(self, reservation_id: str) -> list[Message]:
        self.readings.append(reservation_id)
        if self.refusal is not None:
            raise self.refusal
        if reservation_id in self.down:
            raise BackendError("GET /messages failed: HTTP 500")
        return super().list_messages(reservation_id)


def earlier(store: Store, backend: Platform) -> None:
    """Store every conversation the way an earlier version left the older ones: the
    text, with nothing on record about what it announces or about the reading."""
    store.upsert_reservations(backend.reservations)
    for reservation in backend.reservations:
        store.upsert_messages(reservation, backend.threads[reservation.backend_id],
                              attachments=False)
    store._db.execute("DELETE FROM attachments")
    store._db.execute("DELETE FROM thread_readings")
    store._db.commit()


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


# --------------------------------------------------------------- what is on record


def test_a_sync_puts_every_conversation_it_reads_on_record(store) -> None:
    backend = Platform(stays=2)
    backend.threads["2"] = []  # read, and it holds nothing: that is known too
    backend.reservations = [
        make_reservation("1", code(1)), make_reservation("2", code(2))]
    messages.sync_messages(backend, store, today=TODAY)
    assert store.read_threads("fake") == {code(1), code(2)}
    assert store.unchecked_threads("fake") == []


def test_reading_one_conversation_is_on_record_and_a_kept_reply_is_not(store, vault) -> None:
    backend = Platform(stays=3)
    store.upsert_reservations(backend.reservations)
    one, two, three = backend.reservations
    messages.sync_thread(backend, store, one)
    documents.fetch_thread(backend, store, vault, two)
    store.add_sent(three, Message(
        backend="fake", id="sent-ref1", reservation_id="3", sender=Sender.host,
        sent_at=datetime(2026, 3, 2, 9, 0, tzinfo=UTC), body="See you soon"))
    assert store.read_threads("fake") == {code(1), code(2)}, \
        "a reply kept as it was sent is no reading of the conversation"


def test_stored_conversations_without_a_reading_newest_stay_first(store, monkeypatch) -> None:
    backend = Platform(stays=4)
    earlier(store, backend)
    assert store.read_threads("fake") == set()
    assert store.unchecked_threads("fake") == [code(4), code(3), code(2), code(1)]

    # What cannot be asked for is not listed: another channel manager's conversation,
    # and one whose reservation is not known.
    other = make_reservation("77", "HMOTHER077", backend="other")
    store.upsert_reservations([other])
    store.upsert_messages(other, [Message(
        backend="other", id="o1", reservation_id="77", sender=Sender.guest, body="hello")])
    store._db.execute("DELETE FROM thread_readings")
    store._db.execute("UPDATE messages SET res_key = 'HMGONE' WHERE id = 'm1'")
    store._db.commit()
    assert store.unchecked_threads("fake") == [code(4), code(3), code(2)]
    assert store.unchecked_threads("other") == ["HMOTHER077"]

    # One that could not be read stays on the list, behind those not tried yet; the
    # one that failed longest ago comes first among them.
    moments = iter(["2027-03-01T10:00:00+00:00", "2027-03-01T11:00:00+00:00"])
    monkeypatch.setattr("rentalkit.store._now", lambda: next(moments))
    store.note_reading_failed("fake", code(4))
    store.note_reading_failed("fake", code(2))
    assert store.unchecked_threads("fake") == [code(3), code(4), code(2)]

    monkeypatch.setattr("rentalkit.store._now", lambda: "2027-03-01T12:00:00+00:00")
    store.note_reading("fake", code(4))  # read after all: the failure is forgotten
    store.note_reading("fake", code(3))
    assert store.unchecked_threads("fake") == [code(2)]
    assert store.read_threads("fake") == {code(3), code(4)}


# ------------------------------------------------------- reading the earlier ones


def test_a_run_for_earlier_stays_reads_them_and_stores_their_pictures(store, vault) -> None:
    backend = Platform(stays=3)
    earlier(store, backend)
    assert store.thread_attachments(code(1)) == [], "nothing here knows of the pictures"

    result = documents.sync_documents(backend, store, vault, past=True)
    assert backend.readings == ["3", "2", "1"]
    assert (result.earlier_read, result.earlier_left, result.earlier_failed) == (3, 0, [])
    assert result.stored == 3
    assert {doc.res_key: vault.read(doc.path) for doc in store.documents()} == {
        code(n): picture(n) for n in (1, 2, 3)}

    backend.readings.clear()
    again = documents.sync_documents(backend, store, vault, past=True)
    assert backend.readings == [] and (again.earlier_read, again.stored) == (0, 0)


def test_only_a_run_for_earlier_stays_reads_them_again(store, vault) -> None:
    backend = Platform(stays=2)
    earlier(store, backend)
    runs = [documents.sync_documents(backend, store, vault),
            documents.sync_documents(backend, store, vault, retry_missed=True),
            documents.sync_documents(backend, store, vault, past=True, res_key=code(1))]
    assert backend.readings == [], "the scheduled run stays as quick as it was"
    assert [run.earlier_read for run in runs] == [0, 0, 0]
    assert len(store.unchecked_threads("fake")) == 2


def test_one_conversation_that_cannot_be_read_does_not_stop_the_others(store, vault) -> None:
    backend = Platform(stays=4)
    earlier(store, backend)
    backend.down = {"3"}
    result = documents.sync_documents(backend, store, vault, past=True)
    assert backend.readings == ["4", "3", "2", "1"]
    assert (result.earlier_read, result.earlier_left) == (3, 1)
    assert result.earlier_failed == [code(3)] and result.stored == 3
    assert store.unchecked_threads("fake") == [code(3)], "it is tried again at the next run"

    backend.readings.clear()
    backend.down.clear()
    again = documents.sync_documents(backend, store, vault, past=True)
    assert backend.readings == ["3"]
    assert (again.earlier_read, again.earlier_left, again.stored) == (1, 0, 1)


def test_after_three_in_a_row_that_fail_the_run_stops_asking(store, vault) -> None:
    backend = Platform(stays=6)
    earlier(store, backend)
    backend.down = {str(n) for n in range(1, 7)}
    result = documents.sync_documents(backend, store, vault, past=True)
    assert backend.readings == ["6", "5", "4"], "the platform is taken not to be answering"
    assert (result.earlier_read, result.earlier_left) == (0, 6)
    assert result.earlier_failed == [code(6), code(5), code(4)]

    # At the next run the ones that failed come last, so they cannot hold up the rest.
    backend.readings.clear()
    backend.down = {"6", "5", "4"}
    second = documents.sync_documents(backend, store, vault, past=True)
    assert backend.readings[:3] == ["3", "2", "1"]
    assert sorted(backend.readings[3:]) == ["4", "5", "6"]
    assert (second.earlier_read, second.earlier_left, second.stored) == (3, 3, 3)


def test_failures_that_are_not_in_a_row_do_not_end_the_run(store, vault) -> None:
    backend = Platform(stays=6)
    earlier(store, backend)
    backend.down = {"5", "3", "1"}
    result = documents.sync_documents(backend, store, vault, past=True)
    assert backend.readings == ["6", "5", "4", "3", "2", "1"]
    assert (result.earlier_read, result.earlier_left, result.stored) == (3, 3, 3)


@pytest.mark.parametrize("error", [
    AuthError("the token was rejected"), RateLimitError("still rate limited"),
    NotSupportedError("fake", "reading messages")])
def test_no_access_or_a_rate_limit_ends_the_run_and_marks_nothing(store, vault, error) -> None:
    backend = Platform(stays=2)
    earlier(store, backend)
    backend.refusal = error
    with pytest.raises(type(error)):
        documents.sync_documents(backend, store, vault, past=True)
    assert backend.readings == ["2"]
    assert store.unchecked_threads("fake") == [code(2), code(1)], "the order is as it was"


def test_earlier_conversations_and_waiting_pictures_share_the_readings_of_a_run(
    store, vault
) -> None:
    backend = Platform(stays=4)
    earlier(store, backend)
    # The newest stay was read by this version; its picture waits with a link of then.
    newest = backend.reservations[3]
    store.upsert_messages(newest, backend.threads["4"], attachments=True)
    assert store.unchecked_threads("fake") == [code(3), code(2), code(1)]

    first = documents.sync_documents(backend, store, vault, past=True, relists=2)
    assert backend.readings == ["3", "2"]
    assert (first.earlier_read, first.earlier_left, first.stored, first.later) == (2, 1, 2, 1)

    backend.readings.clear()
    second = documents.sync_documents(backend, store, vault, past=True, relists=2)
    assert sorted(backend.readings) == ["1", "4"]
    assert (second.earlier_read, second.earlier_left, second.stored, second.later) == (
        1, 0, 2, 0)
    assert len(store.documents()) == 4


# ------------------------------------------------- stays that were never read


def test_ended_stays_whose_conversation_was_never_read_oldest_first(store) -> None:
    backend = Platform(stays=3)
    coming = make_reservation("8", code(8), arrival=date(2027, 3, 10),
                              departure=date(2027, 3, 14))
    leaving = make_reservation("7", code(7), arrival=date(2027, 2, 25), departure=TODAY)
    other = make_reservation("77", "HMOTHER077", arrival=date(2026, 5, 1),
                             departure=date(2026, 5, 4), backend="other")
    store.upsert_reservations([*backend.reservations, coming, leaving, other])
    assert [r.key for r in documents.never_read(store, "fake", TODAY)] == [
        code(1), code(2), code(3)], "not the stay that ends today, nor another backend's"

    one, two, three = backend.reservations
    store.upsert_messages(two, [], attachments=True)  # read: it holds nothing
    store.upsert_messages(three, backend.threads["3"], attachments=False)
    assert [r.key for r in documents.never_read(store, "fake", TODAY)] == [code(1)]
    store._db.execute("DELETE FROM thread_readings")
    store._db.commit()
    assert [r.key for r in documents.never_read(store, "fake", TODAY)] == [code(1), code(2)], \
        "a stored conversation without a reading is a different matter (see above)"
