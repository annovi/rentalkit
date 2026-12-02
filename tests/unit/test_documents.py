from __future__ import annotations

import stat
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from rentalkit.errors import NotSupportedError, RentalkitError
from rentalkit.models import Attachment, Message, Sender
from rentalkit.secrets import DOCUMENTS_KEY, MemorySecrets
from rentalkit.services import documents, messages
from rentalkit.services.documents import Vault, build_relpath, detect_type
from tests.fakes import JPG, PNG, FakeBackend, make_reservation

TODAY = date(2027, 3, 1)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def message(id_: str, *attachments: Attachment, reservation_id: str = "1") -> Message:
    return Message(backend="fake", id=id_, reservation_id=reservation_id, sender=Sender.guest,
                   sent_at=datetime(2027, 3, 1, 10, 0, tzinfo=UTC), body="my ID",
                   attachments=list(attachments))


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


@pytest.fixture
def backend() -> FakeBackend:
    fake = FakeBackend()
    fake.reservations = [make_reservation("1", "HMSYNTH001", name="Ada Éxample-Müller")]
    return fake


def run_sync(backend, store, vault, **kwargs):
    result = messages.sync_messages(backend, store, today=TODAY)
    return documents.sync_documents(backend, store, vault, fresh=result.fresh_attachments,
                                    **kwargs)


def test_detects_type_from_content() -> None:
    assert detect_type(PNG) == ("png", "image/png")
    assert detect_type(JPG) == ("jpg", "image/jpeg")
    assert detect_type(b"%PDF-1.7 ...") == ("pdf", "application/pdf")
    assert detect_type(b"GIF89a....") == ("gif", "image/gif")
    assert detect_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == ("webp", "image/webp")
    assert detect_type(b"\x00\x00\x00\x18ftypheic\x00") == ("heic", "image/heic")
    assert detect_type(b"<html>not a picture</html>") == ("bin", "application/octet-stream")


def test_path_layout_and_sanitising() -> None:
    res = make_reservation("1", "HMSYNTH001", name="Ada Éxample-Müller")
    path = build_relpath(res, res.key, "9003", 0, "jpg")
    assert path == Path("2027-03/HMSYNTH001_Example-Muller/9003_0.jpg.enc")
    hostile = make_reservation("1", None, name="../../etc passwd", backend="beds24")
    path = build_relpath(hostile, hostile.key, "../m/1", 2, "png")
    assert ".." not in path.parts and path.parts[0] == "2027-03"
    assert path.parts[1] == "beds24_1_passwd" and path.name == "m_1_2.png.enc"
    assert build_relpath(None, "HMX", "5", 0, "bin") == Path("unknown/HMX_guest/5_0.bin.enc")


def test_inline_attachment_is_stored_encrypted_with_strict_permissions(backend, store, vault):
    backend.threads["1"] = [
        message("m1", Attachment(backend="fake", message_id="m1", name="x.jpg", inline_data=PNG))]
    result = run_sync(backend, store, vault)
    assert (result.stored, result.duplicates, result.missed, result.failed) == (1, 0, [], [])
    (doc,) = store.documents()
    assert doc.ext == "png", "type comes from the content, not from the name x.jpg"
    assert doc.path == "2027-03/HMSYNTH001_Example-Muller/m1_0.png.enc"
    assert doc.size == len(PNG) and doc.res_key == "HMSYNTH001" and doc.message_id == "m1"
    file = vault.root / doc.path
    assert PNG not in file.read_bytes(), "the file on disk must be encrypted"
    assert vault.read(doc.path) == PNG
    assert mode(file) == 0o600
    assert mode(file.parent) == 0o700 and mode(vault.root) == 0o700
    assert vault._secrets.get(DOCUMENTS_KEY), "the key lives in the secret store"


def test_same_content_is_never_stored_twice(backend, store, vault) -> None:
    backend.threads["1"] = [
        message("m1", Attachment(backend="fake", message_id="m1", inline_data=PNG)),
        message("m2", Attachment(backend="fake", message_id="m2", inline_data=PNG),
                Attachment(backend="fake", message_id="m2", index=1, inline_data=JPG)),
    ]
    result = run_sync(backend, store, vault)
    assert (result.stored, result.duplicates) == (2, 1)
    assert len(list(vault.root.rglob("*.enc"))) == 2
    again = run_sync(backend, store, vault)
    assert (again.stored, again.duplicates) == (0, 0), "nothing is fetched again"


def test_expired_link_is_recorded_as_missed_and_reported_every_run(backend, store, vault):
    backend.threads["1"] = [
        message("m9", Attachment(backend="fake", message_id="m9", url="https://x.invalid/gone"))]
    assert run_sync(backend, store, vault).missed == ["m9"]
    assert run_sync(backend, store, vault).missed == ["m9"], "still reported on later runs"
    assert store.documents() == []
    backend.blobs[("m9", 0)] = JPG  # the platform hands out a working link again
    assert run_sync(backend, store, vault).missed == ["m9"], "not retried unless asked"
    result = run_sync(backend, store, vault, retry_missed=True)
    assert result.stored == 1 and result.missed == []


def test_document_sync_needs_attachment_support(store, vault) -> None:
    with pytest.raises(NotSupportedError,
                       match="downloading guest attachments: not supported by fake"):
        documents.sync_documents(FakeBackend(attachments=False), store, vault)


def test_decrypted_copy_is_removed_afterwards(backend, store, vault) -> None:
    backend.threads["1"] = [
        message("m1", Attachment(backend="fake", message_id="m1", inline_data=PNG))]
    run_sync(backend, store, vault)
    doc_id = store.documents()[0].id
    with documents.decrypted_copy(store, vault, doc_id) as path:
        assert path.read_bytes() == PNG and path.suffix == ".png"
        assert mode(path) == 0o600 and mode(path.parent) == 0o700
        kept = path
    assert not kept.exists() and not kept.parent.exists()
    with pytest.raises(RentalkitError, match="no document with id 999"):
        documents.get_document(store, 999)


def test_wrong_or_missing_key_is_a_clear_error(backend, store, vault, tmp_path) -> None:
    backend.threads["1"] = [
        message("m1", Attachment(backend="fake", message_id="m1", inline_data=PNG))]
    run_sync(backend, store, vault)
    doc = store.documents()[0]
    with pytest.raises(RentalkitError, match="key is missing"):
        Vault(vault.root, MemorySecrets()).read(doc.path)
    other = Vault(tmp_path / "other", MemorySecrets())
    other.write(Path("a/b.enc"), b"x")
    with pytest.raises(RentalkitError, match="does not match"):
        Vault(vault.root, other._secrets).read(doc.path)


def test_purge_is_a_dry_run_by_default_and_is_not_undone_by_the_next_sync(backend, store, vault):
    backend.threads["1"] = [
        message("m1", Attachment(backend="fake", message_id="m1", inline_data=PNG)),
        message("m2", Attachment(backend="fake", message_id="m2", inline_data=PNG)),
    ]
    run_sync(backend, store, vault)
    doc = store.documents()[0]
    stay_end = datetime(2027, 3, 14, tzinfo=UTC)
    later = stay_end + timedelta(days=40)

    during = documents.purge(store, vault, older_than_days=1, apply=True,
                             now=stay_end - timedelta(days=1))
    assert during == [], "nothing is deleted before the guest has left, whatever its age"
    assert documents.purge(store, vault, older_than_days=90, apply=True, now=later) == []
    listed = documents.purge(store, vault, older_than_days=30, apply=False, now=later)
    assert [d.id for d in listed] == [doc.id]
    assert (vault.root / doc.path).exists(), "a dry run deletes nothing"

    documents.purge(store, vault, older_than_days=30, apply=True, now=later)
    assert not (vault.root / doc.path).exists() and store.documents() == []
    assert list(vault.root.iterdir()) == [], "empty folders are removed"
    assert store.audit_log()[0]["action"] == "documents.purge"
    assert run_sync(backend, store, vault).stored == 0, "purged items are not downloaded again"
    with pytest.raises(RentalkitError, match="at least 1 day"):
        documents.purge(store, vault, older_than_days=0, apply=True)
