"""Downloads that go wrong in ordinary ways: a refusal that passes, two runs at the same
moment, a change of channel manager, a folder that cannot be written, a file that is
gone. Nothing may be lost, reported wrongly, or shown with a guest's name."""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
import respx

from rentalkit.backends import http
from rentalkit.backends.http import ApiClient
from rentalkit.errors import (
    AttachmentTooLargeError,
    AttachmentUnavailableError,
    RentalkitError,
)
from rentalkit.models import Attachment, Message, Sender
from rentalkit.services import documents, messages
from rentalkit.services.documents import Vault
from rentalkit.store import MAX_LINK_RETRIES, Store
from tests.fakes import JPG, PNG, FakeBackend, make_reservation

TODAY = date(2027, 3, 1)
LINK = "https://files.example.invalid/a?signature=abc"


def message(id_: str, *attachments: Attachment, reservation_id: str = "1") -> Message:
    return Message(backend="fake", id=id_, reservation_id=reservation_id, sender=Sender.guest,
                   sent_at=datetime(2027, 3, 1, 10, 0, tzinfo=UTC), body="my ID",
                   attachments=list(attachments))


def link(message_id: str, url: str = LINK) -> Attachment:
    return Attachment(backend="fake", message_id=message_id, url=url)


def state(store: Store, message_id: str = "m1"):
    (row,) = [r for r in store.thread_attachments("HMSYNTH001") if r.message_id == message_id]
    return row


class Platform(FakeBackend):
    """Counts the downloads it is asked for."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[str] = []
        self.reservations = [make_reservation("1", "HMSYNTH001")]

    def fetch_attachment(self, attachment: Attachment) -> bytes:
        self.asked.append(attachment.message_id)
        return super().fetch_attachment(attachment)


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


@pytest.fixture
def backend() -> Platform:
    return Platform()


@pytest.fixture
def shared(tmp_path) -> Store:
    """A database in a file, as the commands use it: a second run can open it too."""
    return Store(tmp_path / "db" / "r.db")


def run_sync(backend, store, vault, **kwargs):
    result = messages.sync_messages(backend, store, today=TODAY)
    return documents.sync_documents(backend, store, vault, fresh=result.fresh_attachments,
                                    **kwargs)


# -------------------------------------------------- a refusal that may be a passing one


def test_a_link_that_stays_the_same_and_starts_to_work_is_stored_by_a_later_run(
    backend, store, vault
) -> None:
    """A picture asked for seconds after it was sent, before its link serves it."""
    backend.threads["1"] = [message("m1", link("m1"))]
    assert run_sync(backend, store, vault).missed == ["m1"]
    backend.blobs[("m1", 0)] = JPG  # the same link answers now
    result = run_sync(backend, store, vault)
    assert result.stored == 1 and result.missed == []
    row = state(store)
    # The first run asked twice (its link, and the one of a new reading); this is the third.
    assert (row.status, row.attempts, row.url) == ("stored", 3, LINK)
    assert vault.read(store.documents()[0].path) == JPG


def test_a_link_that_is_refused_for_good_costs_five_tries_and_no_more(
    backend, store, vault
) -> None:
    backend.threads["1"] = [message("m1", link("m1"))]
    for _ in range(MAX_LINK_RETRIES + 3):
        assert run_sync(backend, store, vault).missed == ["m1"], "reported at every run"
    assert len(backend.asked) == MAX_LINK_RETRIES
    assert (state(store).status, state(store).attempts) == ("missed", MAX_LINK_RETRIES)

    backend.blobs[("m1", 0)] = JPG
    assert run_sync(backend, store, vault).stored == 0, "given up: only when the owner asks"
    assert run_sync(backend, store, vault, retry_missed=True).stored == 1


def test_a_reading_that_does_not_ask_for_pictures_leaves_a_missed_one_alone(
    backend, store, vault
) -> None:
    backend.threads["1"] = [message("m1", link("m1"))]
    assert run_sync(backend, store, vault).missed == ["m1"]
    (reservation,) = backend.reservations
    store.upsert_messages(reservation, backend.threads["1"], attachments=False)
    assert (state(store).status, state(store).attempts) == ("missed", 2)


# ------------------------------------------------------ a file that is too large


def test_the_size_limit_has_an_error_of_its_own(monkeypatch) -> None:
    monkeypatch.setattr(http, "MAX_DOWNLOAD_BYTES", 10)
    client = ApiClient(backend="fake", base_url="https://api.example.invalid",
                       sleep=lambda _: None)
    with respx.mock() as router:
        router.get(LINK).mock(return_value=httpx.Response(200, content=b"x" * 11))
        with pytest.raises(AttachmentTooLargeError, match="larger than the 50 MB"):
            client.download(LINK)
    assert issubclass(AttachmentTooLargeError, AttachmentUnavailableError)


def test_a_file_over_the_size_limit_is_put_aside_and_never_asked_for_again(
    backend, store, vault, monkeypatch
) -> None:
    def too_large(attachment: Attachment) -> bytes:
        backend.asked.append(attachment.message_id)
        raise AttachmentTooLargeError("the file is larger than the 50 MB that are downloaded")

    monkeypatch.setattr(backend, "fetch_attachment", too_large)
    for n in range(MAX_LINK_RETRIES + 2):  # each reading hands out another link
        backend.threads["1"] = [message("m1", link("m1", f"{LINK}{n}"))]
        result = run_sync(backend, store, vault)
        assert result.missed == [] and result.failed == []
    row = state(store)
    assert (row.status, row.attempts) == ("ignored", 1)
    assert row.error == "the file is larger than the 50 MB that are downloaded"

    run_sync(backend, store, vault, retry_missed=True, past=True)
    documents.fetch_thread(backend, store, vault, backend.reservations[0])
    assert backend.asked == ["m1"], "read up to the limit once, whoever asks"
    assert state(store).status == "ignored"


# ----------------------------------------------------- a change of channel manager


def test_pictures_a_former_channel_manager_left_waiting_become_misses_with_the_reason(
    backend, store, vault
) -> None:
    """Only the active channel manager is ever asked, so what waits under another one
    would wait for ever and be counted nowhere."""
    store.upsert_reservations(backend.reservations)
    rows = [("f1", "pending", "network error downloading an attachment (ConnectTimeout)", 1),
            ("f2", "skipped", None, 0), ("f3", "dismissed", None, 2)]
    for message_id, status, error, attempts in rows:
        store._db.execute(
            "INSERT INTO attachments (backend, message_id, idx, res_key, url, status, error, "
            "attempts, updated_at) VALUES ('first',?,0,'HMSYNTH001',?,?,?,?,"
            "'2026-11-01T10:00:00+00:00')", (message_id, LINK, status, error, attempts))
    store._db.commit()
    assert store.attachments(None, ["missed"]) == []

    result = run_sync(backend, store, vault)
    assert backend.asked == [] and result.missed == [], "nothing of the other one is fetched"
    (missed,) = store.attachments(None, ["missed"])
    assert (missed.backend, missed.message_id, missed.attempts) == ("first", "f1", 1)
    assert missed.error == ("recorded while first was the channel manager, which is no longer "
                            "asked")
    assert documents.describe(missed) == "could not be downloaded: " + missed.error
    assert state(store, "f2").status == "skipped" and state(store, "f3").status == "dismissed"
    assert store.dismiss_attachments("HMSYNTH001", message_id="f1") == 1, \
        "the owner can mark it as dealt with"

    assert store.strand_attachments("fake") == 0, "once is enough"


# ----------------------------------------------------- two runs at the same moment


def other_run_files(path: Path, message_id: str, content: bytes, relpath: str) -> None:
    """What a second run (another command, the scheduled job) does when it stores the
    picture of this message: through its own connection to the same database."""
    other = Store(path)
    (row,) = [r for r in other.attachments("fake", ["pending"]) if r.message_id == message_id]
    doc_id = other.add_document(
        sha256=hashlib.sha256(content).hexdigest(), size=len(content), ext="png",
        mime_type="image/png", path=relpath, attachment=row)
    other.set_attachment_status(row, "stored", document_id=doc_id, attempted=True)
    other.close()


def test_another_run_filing_the_same_picture_at_that_moment_is_no_error(
    backend, shared, vault, tmp_path, monkeypatch
) -> None:
    backend.threads["1"] = [message("m1", link("m1"))]
    backend.blobs[("m1", 0)] = PNG
    write = vault.write

    def write_while_another_run_files_it(relpath: Path, data: bytes) -> Path:
        target = write(relpath, data)
        other_run_files(tmp_path / "db" / "r.db", "m1", data, str(relpath))
        return target

    monkeypatch.setattr(vault, "write", write_while_another_run_files_it)
    result = run_sync(backend, shared, vault)
    assert (result.stored, result.duplicates, result.failed, result.missed) == (0, 0, [], [])
    (doc,) = shared.documents()
    row = state(shared)
    assert (row.status, row.document_id) == ("stored", doc.id), \
        "the document on file is this picture's own: it is not a copy of something else"
    assert [path.name for path in vault.root.rglob("*.enc")] == ["m1_0.png.enc"]
    assert vault.read(doc.path) == PNG


def test_the_same_content_filed_by_another_run_for_another_message_leaves_one_file(
    backend, shared, vault, tmp_path, monkeypatch
) -> None:
    backend.threads["1"] = [message("m1", link("m1")), message("m2", link("m2", LINK + "2"))]
    backend.blobs.update({("m1", 0): PNG, ("m2", 0): PNG})
    write = vault.write
    elsewhere = "2027-03/HMSYNTH001_Example/m2_0.png.enc"

    def write_while_another_run_files_it(relpath: Path, data: bytes) -> Path:
        target = write(relpath, data)
        if not shared.documents():
            write(Path(elsewhere), data)
            other_run_files(tmp_path / "db" / "r.db", "m2", data, elsewhere)
        return target

    monkeypatch.setattr(vault, "write", write_while_another_run_files_it)
    result = run_sync(backend, shared, vault)
    assert (result.stored, result.failed, result.missed) == (0, [], [])
    (doc,) = shared.documents()
    assert doc.path == elsewhere and vault.read(doc.path) == PNG
    assert [path.name for path in vault.root.rglob("*.enc")] == ["m2_0.png.enc"], \
        "the copy this run wrote is removed"
    # Both messages point at the one document: the first as a second copy of it, the
    # second as the picture it was made from. This run does not ask for the second one:
    # by the time its turn comes the other run has stored it.
    assert [(state(shared, name).status, state(shared, name).document_id)
            for name in ("m1", "m2")] == [("duplicate", doc.id), ("stored", doc.id)]
    assert backend.asked == ["m1"]


def test_a_try_that_fails_does_not_undo_what_another_run_stored(
    backend, shared, vault, tmp_path, monkeypatch
) -> None:
    backend.threads["1"] = [message("m1", link("m1"))]
    relpath = "2027-03/HMSYNTH001_Example/m1_0.png.enc"

    def refused_while_another_run_stores_it(attachment: Attachment) -> bytes:
        vault.write(Path(relpath), PNG)
        other_run_files(tmp_path / "db" / "r.db", "m1", PNG, relpath)
        raise AttachmentUnavailableError("the link of message m1 answered HTTP 403")

    monkeypatch.setattr(backend, "fetch_attachment", refused_while_another_run_stores_it)
    result = run_sync(backend, shared, vault)
    row = state(shared)
    assert (row.status, row.document_id, row.error) == ("stored", 1, None), \
        "the picture is on file: it is not reported as one that could not be had"
    assert result.missed == [] and vault.read(relpath) == PNG


def test_a_folder_another_run_made_in_the_meantime_is_no_error(vault, monkeypatch) -> None:
    folder = vault.root / "2027-03" / "HMSYNTH001_Example"
    folder.mkdir(parents=True)
    exists = Path.exists
    looked: list[Path] = []

    def not_yet(self: Path) -> bool:
        # The folder was not there a moment ago, when this run looked.
        if self == folder and not looked:
            looked.append(self)
            return False
        return exists(self)

    monkeypatch.setattr(Path, "exists", not_yet)
    vault.write(Path("2027-03/HMSYNTH001_Example/m1_0.png.enc"), PNG)
    assert looked and vault.read("2027-03/HMSYNTH001_Example/m1_0.png.enc") == PNG


# ------------------------------------------- what an error may say about a document


def test_a_file_that_is_gone_is_reported_without_its_path(backend, store, vault) -> None:
    backend.threads["1"] = [message("m1", link("m1"))]
    backend.blobs[("m1", 0)] = PNG
    assert run_sync(backend, store, vault).stored == 1
    (doc,) = store.documents()
    assert "HMSYNTH001_Example" in doc.path
    (vault.root / doc.path).unlink()
    with pytest.raises(RentalkitError) as caught:
        vault.read(doc.path)
    assert str(caught.value) == ("the file of a stored document is not in the documents folder "
                                 "(`rentalkit docs check` says which)")
    with pytest.raises(RentalkitError) as caught, documents.decrypted_copy(store, vault, doc.id):
        pass
    assert "Example" not in str(caught.value) and ".enc" not in str(caught.value)


def test_a_folder_that_cannot_be_written_is_named_and_the_file_is_not(
    backend, store, vault
) -> None:
    (reservation,) = backend.reservations
    store.upsert_reservations([reservation])
    vault.root.mkdir(parents=True)
    os.chmod(vault.root, 0o500)
    try:
        if os.access(vault.root, os.W_OK):
            pytest.skip("this user can write into any folder")
        with pytest.raises(RentalkitError) as caught:
            documents.add_document(store, vault, reservation, PNG)
    finally:
        os.chmod(vault.root, 0o700)
    assert str(caught.value).startswith(f"cannot write into the documents folder {vault.root}: ")
    assert "HMSYNTH001_Example" not in str(caught.value)
    assert store.documents() == [], "nothing is on record for a file that was not written"


def test_a_file_handed_in_again_is_put_back_when_it_was_gone(backend, store, vault) -> None:
    """What `docs check` advises for a document whose file is missing."""
    (reservation,) = backend.reservations
    store.upsert_reservations([reservation])
    doc, new = documents.add_document(store, vault, reservation, PNG)
    (vault.root / doc.path).unlink()
    same, again = documents.add_document(store, vault, reservation, PNG)
    assert new and not again and same.id == doc.id
    assert vault.read(doc.path) == PNG
