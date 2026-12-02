"""The scheduled job as a whole: guest reading and retention are part of it and never break it."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from rentalkit.errors import RentalkitError
from rentalkit.models import Attachment, Guest, Message, Sender
from rentalkit.services import documents, idscan
from rentalkit.services import guests as guest_service
from rentalkit.services.documents import Vault
from rentalkit.services.idscan import Identity
from rentalkit.services.sync import sync_all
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
