"""Guest data read from documents: one file that belongs to two stays, a guest the owner
typed in already, and the record of what was read as an earlier version kept it."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime

import pytest

from rentalkit.models import Attachment, Guest, Message, Sender
from rentalkit.services import documents, messages
from rentalkit.services import guests as guest_service
from rentalkit.services.diagnose import report
from rentalkit.services.documents import Vault
from rentalkit.services.idscan import Identity
from rentalkit.store import Store
from tests.fakes import JPG, PNG, FakeBackend, make_reservation

TODAY = date(2027, 3, 1)
ADA = Guest(surname="EXAMPLE", given_names="ADA", sex="F", birth_date=date(1985, 5, 5),
            nationality="DEU", document_type="passport", document_number="C01X00T47",
            document_country="DEU")
BEN = Guest(surname="EXAMPLE", given_names="BEN", sex="M", birth_date=date(1983, 3, 3),
            nationality="DEU", document_type="id_card", document_number="T22000129")
FIRST, SECOND = "HMSYNTH001", "HMSYNTH002"


def identity(guest: Guest) -> Identity:
    return Identity(guest=guest, kind="mrz", verified=True,
                    person_key=guest.birth_date.isoformat())


def reader(data: bytes, ext: str) -> list[Identity]:
    """PNG is Ada's passport, JPG is Ben's identity card."""
    return [identity(ADA if data == PNG else BEN)]


def names(store: Store, vault: Vault, key: str) -> list[str]:
    return [entry.guest.given_names for entry in guest_service.entries(store, vault, key)]


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


@pytest.fixture
def stays(store):
    """A first stay, and a later one of the same guest."""
    first = make_reservation("1", FIRST, arrival=date(2026, 3, 10), departure=date(2026, 3, 14))
    second = make_reservation("2", SECOND, arrival=date(2027, 3, 10),
                              departure=date(2027, 3, 14))
    store.upsert_reservations([first, second])
    return first, second


def sent_for_both(store: Store, vault: Vault, stays) -> None:
    """The guest sends the same passport picture in the conversation of each stay."""
    backend = FakeBackend()
    backend.reservations = list(stays)
    for reservation in stays:
        message_id = f"m{reservation.backend_id}"
        backend.threads[reservation.backend_id] = [Message(
            backend="fake", id=message_id, reservation_id=reservation.backend_id,
            sender=Sender.guest, sent_at=datetime(2026, 3, 1, 10, 0, tzinfo=UTC), body="my ID",
            attachments=[Attachment(backend="fake", message_id=message_id, inline_data=PNG)])]
    synced = messages.sync_messages(backend, store, today=TODAY, days=400)
    result = documents.sync_documents(backend, store, vault, fresh=synced.fresh_attachments)
    assert (result.stored, result.duplicates) == (1, 1)


def test_one_file_sent_for_two_stays_gives_each_stay_its_guest(store, vault, stays) -> None:
    sent_for_both(store, vault, stays)
    (doc,) = store.documents()
    assert doc.res_key == FIRST and sorted(store.document_keys(doc.id)) == [FIRST, SECOND]

    result = guest_service.scan_documents(store, vault, reader)
    assert (result.documents, result.recognised, result.guests_added) == (1, 1, 2), \
        "read once, filed under both stays"
    assert names(store, vault, FIRST) == ["ADA"] and names(store, vault, SECOND) == ["ADA"]
    assert [store.document_scan(doc.sha256, key) for key in (FIRST, SECOND)] == ["mrz", "mrz"]
    assert guest_service.unread(store) == 0
    assert guest_service.scan_documents(store, vault, reader).documents == 0


def test_reading_again_for_the_second_stay_leaves_the_first_alone(store, vault, stays) -> None:
    """The first stay ended a year ago and its guest was erased by the retention."""
    sent_for_both(store, vault, stays)
    (doc,) = store.documents()
    guest_service.scan_documents(store, vault, reader, res_key=FIRST)
    assert names(store, vault, FIRST) == ["ADA"] and names(store, vault, SECOND) == []
    guest_service.purge(store, vault, older_than_days=90, apply=True, today=TODAY)
    (erased,) = guest_service.entries(store, vault, FIRST)
    assert erased.guest.anonymous

    result = guest_service.scan_documents(store, vault, reader, res_key=SECOND, rescan=True)
    assert (result.documents, result.guests_added) == (1, 1)
    assert names(store, vault, SECOND) == ["ADA"], "the stay that was asked for gets the guest"
    (still,) = guest_service.entries(store, vault, FIRST)
    assert still.guest.anonymous and still.id == erased.id, \
        "nothing is written into the stay that ended a year ago"
    assert store.document_scan(doc.sha256, SECOND) == "mrz"


def test_a_file_handed_in_for_a_second_stay_belongs_to_it_too(
    store, vault, stays, monkeypatch
) -> None:
    # When it was stored counts for how long it is kept: not the clock of the test run.
    monkeypatch.setattr("rentalkit.store._now", lambda: "2026-03-01T10:00:00+00:00")
    first, second = stays
    doc, new = documents.add_document(store, vault, first, PNG)
    same, again = documents.add_document(store, vault, second, PNG)
    assert new and not again and same.id == doc.id, "stored once"
    assert len(list(vault.root.rglob("*.enc"))) == 1
    assert [d.id for d in store.documents(SECOND)] == [doc.id], "and listed for the second stay"
    assert sorted(store.document_keys(doc.id)) == [FIRST, SECOND]

    result = guest_service.scan_documents(store, vault, reader)
    assert result.guests_added == 2 and names(store, vault, SECOND) == ["ADA"]

    documents.add_document(store, vault, second, PNG)  # handing it in again changes nothing
    assert sorted(store.document_keys(doc.id)) == [FIRST, SECOND]
    linked = [entry for entry in store.audit_log() if entry["action"] == "documents.add"]
    assert len(linked) == 2, "one entry for the file, one for the second stay"
    assert all("Example" not in str(entry["detail"]) for entry in linked)

    # No message announced it: the conversation of the stay holds no attachment, and the
    # attachments check does not take it for one of another channel manager.
    assert store.thread_attachments(SECOND) == []
    assert report(store, "fake").elsewhere == {}

    # It is kept until the later of the two stays is over.
    after_first = datetime(2026, 9, 1, tzinfo=UTC)
    assert documents.purge(store, vault, older_than_days=30, apply=True, now=after_first) == []
    after_both = datetime(2027, 9, 1, tzinfo=UTC)
    assert [d.id for d in documents.purge(store, vault, older_than_days=30, apply=True,
                                          now=after_both)] == [doc.id]


def test_a_guest_typed_in_by_hand_is_not_added_again_by_a_reading(store, vault, stays) -> None:
    first, _ = stays
    typed = ADA.model_copy(update={"surname": "EXAMPLE-MULLER", "birth_place": "SPRINGFIELD"})
    guest_id = guest_service.save_guest(store, vault, FIRST, typed)
    documents.add_document(store, vault, first, PNG)  # her passport
    documents.add_document(store, vault, first, JPG)  # and somebody else's card

    result = guest_service.scan_documents(store, vault, reader)
    assert (result.documents, result.recognised) == (2, 2)
    assert (result.guests_added, result.guests_completed) == (1, 0), \
        "the same date of birth is the same person: only the other one is new"
    ada, ben = guest_service.entries(store, vault, FIRST)
    assert (ada.id, ada.source, ada.confirmed) == (guest_id, "manual", True)
    assert ada.guest == typed, "what the owner typed stands as it is"
    assert (ben.guest.given_names, ben.source, ben.confirmed) == ("BEN", "scan", False)

    again = guest_service.scan_documents(store, vault, reader, res_key=FIRST, rescan=True)
    assert again.guests_added == 0 and len(store.guests(FIRST)) == 2


def test_a_reading_before_the_typing_is_still_one_person_by_the_reading(
    store, vault, stays
) -> None:
    """The other order is untouched: a guest read first is known by that reading."""
    first, _ = stays
    documents.add_document(store, vault, first, PNG)
    guest_service.scan_documents(store, vault, reader)
    guest_service.scan_documents(store, vault, reader, rescan=True)
    assert names(store, vault, FIRST) == ["ADA"]


def test_the_record_of_what_was_read_is_upgraded_in_place(tmp_path) -> None:
    """An earlier version kept one record for each file; now each stay has its own."""
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE document_scans (sha256 TEXT PRIMARY KEY, res_key TEXT NOT NULL, "
               "status TEXT NOT NULL, scanned_at TEXT NOT NULL)")
    db.execute("INSERT INTO document_scans VALUES ('abc', ?, 'mrz', '2026-11-01T10:00:00+00:00')",
               (FIRST,))
    db.commit()
    db.close()

    store = Store(path)
    key = [row["name"] for row in store._db.execute("PRAGMA table_info(document_scans)")
           if row["pk"]]
    assert key == ["sha256", "res_key"]
    assert store.document_scan("abc", FIRST) == "mrz", "what was read is not read again"
    assert store.document_scan("abc", SECOND) is None
    store.set_document_scan("abc", SECOND, "none")
    store.set_document_scan("abc", SECOND, "licence")
    store.close()

    again = Store(path)  # opening it once more changes nothing
    assert [again.document_scan("abc", stay) for stay in (FIRST, SECOND)] == ["mrz", "licence"]
    tables = {row["name"] for row in again._db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "document_scans_before" not in tables
