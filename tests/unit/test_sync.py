"""The scheduled job as a whole: guest reading and retention are part of it and never break it."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from rentalkit.errors import AuthError, RentalkitError
from rentalkit.models import Attachment, Guest, Message, Sender
from rentalkit.services import documents, idscan
from rentalkit.services import guests as guest_service
from rentalkit.services.documents import Vault
from rentalkit.services.idscan import Identity
from rentalkit.services.sync import LAST_SYNC_KEY, sync_all
from tests.fakes import JPG, PNG, FakeBackend, make_reservation

ADA = Guest(surname="EXAMPLE", given_names="ADA", sex="F", birth_date=date(1985, 5, 5),
            nationality="DEU", document_type="passport", document_number="C01X00T47")


@pytest.fixture
def vault(config, secrets) -> Vault:
    return Vault(config.docs_dir, secrets)


@pytest.fixture
def backend(config) -> FakeBackend:
    """One stay that starts in ten days; the guest has sent a picture of a document."""
    arrival = config.today() + timedelta(days=10)
    backend = FakeBackend()
    backend.reservations = [make_reservation("1", "HMSYNTH001", arrival=arrival,
                                             departure=arrival + timedelta(days=4))]
    backend.threads["1"] = [
        Message(backend="fake", id="m1", reservation_id="1", sender=Sender.guest,
                sent_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC), body="Here is my ID",
                attachments=[Attachment(backend="fake", message_id="m1", inline_data=PNG)]),
    ]
    return backend


def test_new_documents_are_read_once(backend, store, vault, config) -> None:
    seen: list[bytes] = []

    def reader(data: bytes, ext: str) -> list[Identity]:
        seen.append(data)
        return [Identity(guest=ADA, kind="mrz", verified=True, person_key="1985-05-05")]

    report = sync_all(backend, store, vault, config, reader=reader)
    assert report.ok and report.documents_stored == 1
    assert (report.documents_read, report.guests_added) == (1, 1) and seen == [PNG]
    assert "documents_read=1 guests_added=1" in report.summary()
    assert "EXAMPLE" not in report.summary() and "EXAMPLE" not in str(report.notes)
    [entry] = guest_service.entries(store, vault, "HMSYNTH001")
    assert not entry.confirmed and entry.source == "scan", "a proposal for the owner to check"

    again = sync_all(backend, store, vault, config, reader=reader)
    assert (again.documents_read, again.guests_added) == (0, 0) and seen == [PNG]


def test_a_document_that_cannot_be_read_is_a_note_not_an_error(
    backend, store, vault, config
) -> None:
    def reader(data: bytes, ext: str) -> list[Identity]:
        raise RentalkitError("cannot open this .png file as an image")

    report = sync_all(backend, store, vault, config, reader=reader)
    assert report.ok and report.documents_stored == 1 and report.guests_added == 0
    assert report.notes == ["guest reading: cannot open this .png file as an image"]


def test_without_a_recogniser_the_sync_still_runs(
    backend, store, vault, config, monkeypatch
) -> None:
    monkeypatch.setattr(idscan, "availability", lambda: "the recogniser is not installed")
    report = sync_all(backend, store, vault, config)
    assert report.ok and report.documents_stored == 1 and report.documents_read == 0
    assert report.notes == [
        "1 document(s) not read for guest data: the recogniser is not installed"]


def test_retention_counts_from_the_end_of_the_stay(backend, store, vault, config) -> None:
    today = config.today()
    past = make_reservation("2", "HMSYNTH002", arrival=today - timedelta(days=50),
                            departure=today - timedelta(days=45))
    backend.reservations.append(past)
    kept = config.model_copy(update={"retention_days": 30})
    reader = lambda data, ext: []  # noqa: E731 - nothing to read in this test

    first = sync_all(backend, store, vault, kept, reader=reader)
    assert first.ok and (first.purged, first.guests_purged) == (0, 0)
    old_doc, _ = documents.add_document(store, vault, past, JPG)
    guest_service.save_guest(store, vault, past.key, ADA)
    guest_service.save_guest(store, vault, "HMSYNTH001", ADA)
    long_ago = (datetime.now(UTC) - timedelta(days=60)).isoformat(timespec="seconds")
    store._db.execute("UPDATE documents SET downloaded_at = ?", (long_ago,))
    store._db.commit()

    report = sync_all(backend, store, vault, kept, reader=reader)
    assert report.ok and (report.purged, report.guests_purged) == (1, 1)
    remaining = store.documents()
    assert [doc.res_key for doc in remaining] == ["HMSYNTH001"], \
        "the document of the coming stay stays, however long ago it was sent"
    assert not (vault.root / old_doc.path).exists()
    [erased] = guest_service.entries(store, vault, past.key)
    assert erased.guest.anonymous and erased.guest.nationality == "DEU", \
        "the origin is kept for head counts"
    [coming] = guest_service.entries(store, vault, "HMSYNTH001")
    assert coming.guest.surname == "EXAMPLE"

    off = sync_all(backend, store, vault, config, reader=reader)
    assert (off.purged, off.guests_purged) == (0, 0), "retention_days = 0 never purges"


def nothing_to_read(data: bytes, ext: str) -> list[Identity]:
    return []


def test_a_guest_who_books_months_ahead_has_the_picture_fetched_at_once(
    backend, store, vault, config
) -> None:
    """Guests write when they book. A link to a picture does not wait for the arrival."""
    far = config.today() + timedelta(days=200)
    backend.reservations.append(make_reservation(
        "2", "HMSYNTH002", arrival=far, departure=far + timedelta(days=3)))
    backend.threads["2"] = [
        Message(backend="fake", id="f1", reservation_id="2", sender=Sender.guest,
                sent_at=datetime(2026, 12, 1, 9, 0, tzinfo=UTC), body="our IDs",
                attachments=[Attachment(backend="fake", message_id="f1", inline_data=JPG)])]
    near = sync_all(backend, store, vault, config, ahead_days=30, reader=nothing_to_read)
    assert (near.threads, near.documents_stored) == (1, 1)
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.ok and (report.threads, report.documents_stored) == (2, 1)
    assert [doc.res_key for doc in store.documents()] == ["HMSYNTH001", "HMSYNTH002"]


def test_the_outcome_is_recorded_whatever_goes_wrong(
    backend, store, vault, config, monkeypatch
) -> None:
    def broken(reservation_id: str) -> list[Message]:
        raise ValueError("a guest name could be in this text")

    monkeypatch.setattr(backend, "list_messages", broken)
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert not report.ok
    assert report.errors == ["unexpected error (ValueError); run the step by itself with "
                             "--verbose to see where"]
    recorded = store.get_meta(LAST_SYNC_KEY, "fake")
    assert " error " in recorded and "guest name" not in recorded


def test_no_access_in_the_documents_step_is_an_error_and_costs_no_try(
    backend, store, vault, config, monkeypatch
) -> None:
    def refused(attachment: Attachment) -> bytes:
        raise AuthError("fake: the token was rejected")

    monkeypatch.setattr(backend, "fetch_attachment", refused)
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.errors == ["documents: fake: the token was rejected"]
    (row,) = store.thread_attachments("HMSYNTH001")
    assert (row.status, row.attempts) == ("pending", 0)
    assert " error " in store.get_meta(LAST_SYNC_KEY, "fake")


def test_the_sync_says_when_it_removed_what_was_no_document(
    backend, store, vault, config
) -> None:
    from pathlib import Path

    backend.threads["1"] = [
        Message(backend="fake", id="m1", reservation_id="1", sender=Sender.guest,
                sent_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC), body="Here is my ID",
                attachments=[Attachment(backend="fake", message_id="m1",
                                        url="https://files.example.invalid/a")])]
    backend.blobs[("m1", 0)] = bytes(range(256))
    assert sync_all(backend, store, vault, config, reader=nothing_to_read).documents_stored == 1
    (doc,) = store.documents()
    vault.write(Path(doc.path), b"<html>Please sign in</html>")
    store.set_meta(documents.JUNK_CHECKED_KEY, "")
    backend.blobs[("m1", 0)] = PNG

    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.ok and (report.documents_discarded, report.documents_stored) == (1, 1)
    assert any("were not documents" in note for note in report.notes)
    assert [d.ext for d in store.documents()] == ["png"]
