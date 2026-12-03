from __future__ import annotations

import stat
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from rentalkit.errors import (
    AttachmentUnavailableError,
    AuthError,
    BackendError,
    NotSupportedError,
    RateLimitError,
    RentalkitError,
)
from rentalkit.models import Attachment, Message, Sender
from rentalkit.secrets import DOCUMENTS_KEY, MemorySecrets
from rentalkit.services import documents, messages
from rentalkit.services.documents import Vault, build_relpath, detect_type
from rentalkit.store import AttachmentRow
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


def ftyp(major: bytes, *compatible: bytes) -> bytes:
    """The start of a file of the ISO media family (HEIC, AVIF, MP4, QuickTime)."""
    body = major + b"\x00\x00\x00\x00" + b"".join(compatible)
    return (8 + len(body)).to_bytes(4, "big") + b"ftyp" + body + b"\x00" * 8


def test_phone_pictures_and_videos_are_told_apart() -> None:
    assert detect_type(ftyp(b"heic", b"mif1", b"heic")) == ("heic", "image/heic")
    assert detect_type(ftyp(b"hevx", b"mif1")) == ("heic", "image/heic")
    assert detect_type(ftyp(b"mif1", b"mif1", b"heic")) == ("heic", "image/heic")
    assert detect_type(ftyp(b"mif1", b"mif1", b"avif")) == ("avif", "image/avif")
    assert detect_type(ftyp(b"avif")) == ("avif", "image/avif")
    assert detect_type(ftyp(b"mp42", b"isom", b"mp42")) == ("mp4", "video/mp4")
    assert detect_type(ftyp(b"qt  ")) == ("mov", "video/quicktime")
    assert detect_type(ftyp(b"zzzz")) == ("bin", "application/octet-stream")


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
    from rentalkit.store import MAX_LINK_RETRIES

    assert run_sync(backend, store, vault).missed == ["m9"]
    assert run_sync(backend, store, vault).missed == ["m9"], "still reported on later runs"
    assert store.documents() == []
    for _ in range(MAX_LINK_RETRIES):
        run_sync(backend, store, vault)  # tried again at each reading, then given up
    backend.blobs[("m9", 0)] = JPG  # the platform hands out a working link again
    assert run_sync(backend, store, vault).missed == ["m9"], \
        "given up: not retried unless asked"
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


def test_purge_is_a_dry_run_by_default_and_is_not_undone_by_the_next_sync(
    backend, store, vault, monkeypatch
):
    # The day a document was stored counts for the purge: not the day the test is run.
    monkeypatch.setattr("rentalkit.store._now", lambda: "2027-03-01T10:00:00+00:00")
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


# --------------------------------------------------- why a picture is not stored


def link(message_id: str, url: str = "https://files.example.invalid/a") -> Attachment:
    return Attachment(backend="fake", message_id=message_id, url=url)


def state(store, message_id: str = "m1"):
    (row,) = [r for r in store.thread_attachments("HMSYNTH001") if r.message_id == message_id]
    return row


@pytest.mark.parametrize(("content", "what"), [
    (b"<!DOCTYPE html><html><body>Please sign in</body></html>", "a web page"),
    (b'\n {"error": "expired"}', "a data message"),
    (b"Access denied", "plain text"),
    (b"", "returned nothing"),
])
def test_an_answer_that_is_not_a_file_is_not_stored_as_one(backend, store, vault, content, what):
    """An expired link often answers with a page or a message instead of an error."""
    backend.threads["1"] = [message("m1", link("m1"))]
    backend.blobs[("m1", 0)] = content
    result = run_sync(backend, store, vault)
    assert result.stored == 0 and result.missed == ["m1"] and store.documents() == []
    row = state(store)
    # Two tries: the link the sync handed over, and the one of a new reading.
    assert row.status == "missed" and what in row.error and row.attempts == 2
    assert list(vault.root.rglob("*.enc")) == []


def test_a_file_of_an_unknown_kind_is_still_kept(backend, store, vault) -> None:
    backend.threads["1"] = [message("m1", link("m1"))]
    backend.blobs[("m1", 0)] = b"\x00\x01\x02 some binary format \xff\xfe" * 4
    assert run_sync(backend, store, vault).stored == 1
    assert store.documents()[0].ext == "bin" and state(store).status == "stored"


def test_a_few_bytes_of_an_unknown_kind_are_not_a_document(backend, store, vault) -> None:
    backend.threads["1"] = [message("m1", link("m1"))]
    backend.blobs[("m1", 0)] = b"\xb5\xeb-"
    assert run_sync(backend, store, vault).missed == ["m1"]
    assert "only 3 bytes" in state(store).error and store.documents() == []


def test_the_reason_stays_with_the_attachment(backend, store, vault) -> None:
    backend.threads["1"] = [message("m1", link("m1"))]
    run_sync(backend, store, vault)
    row = state(store)
    assert (row.status, row.error, row.attempts) == ("missed", "expired", 2)
    assert row.res_key == "HMSYNTH001" and row.updated_at is not None


def test_a_new_link_gets_a_missed_picture_tried_again(backend, store, vault) -> None:
    """The platform hands out a fresh link at a later listing: no need to ask twice."""
    backend.threads["1"] = [message("m1", link("m1", "https://files.example.invalid/old"))]
    assert run_sync(backend, store, vault).missed == ["m1"]
    assert run_sync(backend, store, vault).missed == ["m1"]
    # Each run asks twice: with the link it was handed, and with one of a new reading.
    assert state(store).attempts == 4, "tried again at the later reading, same link or not"

    backend.threads["1"] = [message("m1", link("m1", "https://files.example.invalid/new"))]
    backend.blobs[("m1", 0)] = JPG
    result = run_sync(backend, store, vault)
    assert result.stored == 1 and result.missed == []
    row = state(store)
    assert row.status == "stored" and row.attempts == 5 and row.document_id is not None
    assert row.url == "https://files.example.invalid/new", "asked for with the new link"


def test_new_links_are_not_followed_for_ever(backend, store, vault) -> None:
    from rentalkit.store import MAX_LINK_RETRIES

    for n in range(MAX_LINK_RETRIES + 3):
        backend.threads["1"] = [message("m1", link("m1", f"https://files.example.invalid/{n}"))]
        run_sync(backend, store, vault)
    row = state(store)
    assert row.status == "missed" and row.attempts == MAX_LINK_RETRIES
    assert row.url == f"https://files.example.invalid/{MAX_LINK_RETRIES + 2}", \
        "the newest link is kept for when the owner asks"


def test_a_download_that_keeps_failing_is_given_up(backend, store, vault, monkeypatch) -> None:
    from rentalkit.errors import BackendError

    def broken(attachment):
        raise BackendError("network error downloading an attachment (ConnectTimeout)")

    backend.threads["1"] = [message("m1", link("m1"))]
    monkeypatch.setattr(backend, "fetch_attachment", broken)
    first = run_sync(backend, store, vault)
    assert first.failed == ["m1"] and first.missed == []
    row = state(store)
    assert (row.status, row.attempts) == ("pending", 1) and "ConnectTimeout" in row.error
    for _ in range(documents.MAX_ATTEMPTS):
        last = run_sync(backend, store, vault)
    assert last.failed == [] and last.missed == ["m1"]
    assert state(store).status == "missed" and state(store).attempts == documents.MAX_ATTEMPTS


def test_pictures_of_an_older_stay_are_known_and_fetched_on_request(store, vault) -> None:
    """Outside the sync window nothing is downloaded, and nothing is hidden either."""
    backend = FakeBackend()
    old = make_reservation("1", "HMSYNTH001", arrival=date(2026, 6, 1),
                           departure=date(2026, 6, 5))
    backend.reservations = [old]
    backend.threads["1"] = [
        message("m1", Attachment(backend="fake", message_id="m1", inline_data=PNG)),
        message("m2", link("m2")),
    ]
    result = messages.sync_messages(backend, store, today=TODAY, back_days=365)
    synced = documents.sync_documents(backend, store, vault, fresh=result.fresh_attachments)
    assert (synced.stored, synced.skipped, synced.missed) == (0, 2, [])
    assert [row.status for row in store.thread_attachments("HMSYNTH001")] == ["skipped"] * 2

    fetched = documents.fetch_thread(backend, store, vault, old)
    assert fetched.stored == 1 and fetched.missed == ["m2"] and fetched.skipped == 0
    assert state(store, "m1").status == "stored" and state(store, "m2").status == "missed"

    backend.blobs[("m2", 0)] = JPG  # same link, but the platform serves it again
    again = documents.fetch_thread(backend, store, vault, old)
    assert again.stored == 1 and again.missed == []
    assert len(store.documents("HMSYNTH001")) == 2

    other = make_reservation("9", "HMSYNTH009", backend="elsewhere")
    with pytest.raises(RentalkitError, match="last synced from elsewhere"):
        documents.fetch_thread(backend, store, vault, other)
    with pytest.raises(NotSupportedError):
        documents.fetch_thread(FakeBackend(attachments=False), store, vault, old)


def test_one_reservation_at_a_time(backend, store, vault) -> None:
    second = make_reservation("2", "HMSYNTH002")
    backend.reservations.append(second)
    backend.threads["1"] = [message("m1", link("m1"))]
    backend.threads["2"] = [message("m2", link("m2"), reservation_id="2")]
    messages.sync_messages(backend, store, today=TODAY)
    backend.blobs[("m1", 0)] = PNG
    backend.blobs[("m2", 0)] = JPG
    only = documents.sync_documents(backend, store, vault, res_key="HMSYNTH002")
    assert only.stored == 1 and [d.res_key for d in store.documents()] == ["HMSYNTH002"]
    assert state(store, "m1").status == "pending"


# ------------------------------------------- links that do not last, and what follows

OLD = "https://files.example.invalid/handed-out-earlier"
NEW = "https://files.example.invalid/handed-out-now"


class LinkBackend(FakeBackend):
    """A platform whose picture links work for a while only: a download succeeds with a
    link it serves right now, and every reading of a conversation is counted."""

    def __init__(self) -> None:
        super().__init__()
        self.served: dict[str, bytes] = {}
        self.readings: list[str] = []
        self.reservations = [make_reservation("1", "HMSYNTH001")]

    def list_messages(self, reservation_id: str) -> list[Message]:
        self.readings.append(reservation_id)
        return super().list_messages(reservation_id)

    def fetch_attachment(self, attachment: Attachment) -> bytes:
        try:
            return self.served[attachment.url or ""]
        except KeyError:
            raise AttachmentUnavailableError("the link has expired") from None


def test_a_waiting_picture_is_asked_for_with_a_link_handed_out_just_now(store, vault) -> None:
    """The cause of pictures that never arrived: the link stored at an earlier sync had
    stopped working by the time the download was tried."""
    backend = LinkBackend()
    backend.threads["1"] = [message("m1", link("m1", OLD))]
    messages.sync_messages(backend, store, today=TODAY)  # the picture is known, not fetched
    backend.readings.clear()
    backend.threads["1"] = [message("m1", link("m1", NEW))]  # later the platform hands out another
    backend.served[NEW] = JPG

    result = documents.sync_documents(backend, store, vault)
    assert result.stored == 1 and result.missed == []
    assert backend.readings == ["1"], "the conversation is read again, once"
    assert state(store).url == NEW and state(store).status == "stored"


def test_right_after_a_reading_nothing_is_read_twice(store, vault) -> None:
    backend = LinkBackend()
    backend.threads["1"] = [message("m1", link("m1", NEW)), message("m2", link("m2", NEW + "2"))]
    backend.served.update({NEW: JPG, NEW + "2": PNG})
    synced = messages.sync_messages(backend, store, today=TODAY)
    backend.readings.clear()
    result = documents.sync_documents(backend, store, vault, fresh=synced.fresh_attachments)
    assert (result.stored, result.missed) == (2, []) and backend.readings == []


def test_a_link_the_caller_handed_over_that_is_refused_is_tried_with_one_new_reading(
    store, vault
) -> None:
    """The caller may have read hundreds of conversations before the downloads began:
    by then a link of its reading can simply be old."""
    backend = LinkBackend()
    backend.threads["1"] = [message("m1", link("m1", OLD)), message("m2", link("m2", OLD + "2"))]
    synced = messages.sync_messages(backend, store, today=TODAY)
    backend.readings.clear()
    # A new reading hands out new links; the picture of the second message is gone.
    backend.threads["1"] = [message("m1", link("m1", NEW)), message("m2", link("m2", NEW + "2"))]
    backend.served[NEW] = JPG

    result = documents.sync_documents(backend, store, vault, fresh=synced.fresh_attachments)
    assert backend.readings == ["1"], "one new reading of the conversation, for both pictures"
    assert (result.stored, result.missed, result.later, result.failed) == (1, ["m2"], 0, [])
    first, second = state(store, "m1"), state(store, "m2")
    assert (first.status, first.attempts, first.url) == ("stored", 2, NEW)
    assert (second.status, second.attempts, second.error) == (
        "missed", 2, "the link has expired"), "the link of the new reading is the answer"


def test_a_refused_link_of_the_caller_waits_when_no_reading_is_left_in_the_run(
    store, vault
) -> None:
    backend = LinkBackend()
    backend.threads["1"] = [message("m1", link("m1", OLD))]
    synced = messages.sync_messages(backend, store, today=TODAY)
    backend.readings.clear()
    backend.threads["1"] = [message("m1", link("m1", NEW))]
    backend.served[NEW] = JPG

    result = documents.sync_documents(backend, store, vault, fresh=synced.fresh_attachments,
                                      relists=0)
    assert backend.readings == [], "the run may read no conversation"
    assert (result.later, result.missed, result.failed, result.stored) == (1, [], [], 0)
    row = state(store)
    assert (row.status, row.attempts, row.error) == ("pending", 1, "the link has expired"), \
        "not missed yet: the reason is kept and the try is counted"

    assert documents.sync_documents(backend, store, vault).stored == 1
    assert backend.readings == ["1"] and state(store).attempts == 2


def test_content_the_backend_delivered_itself_is_not_asked_for_again_when_it_is_no_file(
    backend, store, vault
) -> None:
    """Only a link can be old. What came with the reading itself would come again."""
    asked: list[str] = []
    listing = backend.list_messages

    def reading(reservation_id: str) -> list[Message]:
        asked.append(reservation_id)
        return listing(reservation_id)

    backend.list_messages = reading  # type: ignore[method-assign]
    backend.threads["1"] = [message("m1", Attachment(
        backend="fake", message_id="m1", inline_data=b"<html>Please sign in</html>"))]
    result = run_sync(backend, store, vault)
    assert asked == ["1"] and result.missed == ["m1"]
    assert (state(store).status, state(store).attempts) == ("missed", 1)


def test_only_so_many_conversations_are_read_again_in_one_run(store, vault) -> None:
    backend = LinkBackend()
    backend.reservations.append(make_reservation("2", "HMSYNTH002"))
    backend.threads["1"] = [message("m1", link("m1", NEW))]
    backend.threads["2"] = [message("m2", link("m2", NEW + "2"), reservation_id="2")]
    backend.served.update({NEW: JPG, NEW + "2": PNG})
    messages.sync_messages(backend, store, today=TODAY)
    backend.readings.clear()

    first = documents.sync_documents(backend, store, vault, relists=1)
    assert (first.stored, first.later, len(backend.readings)) == (1, 1, 1)
    second = documents.sync_documents(backend, store, vault, relists=1)
    assert (second.stored, second.later) == (1, 0) and len(store.documents()) == 2


def test_a_conversation_that_cannot_be_read_again_is_a_failed_try(
    store, vault, monkeypatch
) -> None:
    backend = LinkBackend()
    backend.threads["1"] = [message("m1", link("m1", OLD))]
    messages.sync_messages(backend, store, today=TODAY)

    def down(reservation_id: str) -> list[Message]:
        raise BackendError("GET /messages failed: HTTP 500")

    monkeypatch.setattr(backend, "list_messages", down)
    first = documents.sync_documents(backend, store, vault)
    assert first.failed == ["m1"] and first.missed == []
    row = state(store)
    assert (row.status, row.attempts) == ("pending", 1)
    assert row.error == "the conversation could not be read again (BackendError)"
    for _ in range(documents.MAX_ATTEMPTS):
        last = documents.sync_documents(backend, store, vault)
    assert last.missed == ["m1"] and state(store).attempts == documents.MAX_ATTEMPTS


@pytest.mark.parametrize("error", [AuthError("the token was rejected"),
                                   RateLimitError("still rate limited")])
def test_no_access_or_a_rate_limit_stops_the_run_and_costs_no_try(
    backend, store, vault, monkeypatch, error
) -> None:
    backend.threads["1"] = [message("m1", link("m1")), message("m2", link("m2"))]

    def refused(attachment: Attachment) -> bytes:
        raise error

    monkeypatch.setattr(backend, "fetch_attachment", refused)
    with pytest.raises(type(error)):
        run_sync(backend, store, vault)
    assert [(r.status, r.attempts) for r in store.thread_attachments("HMSYNTH001")] == [
        ("pending", 0), ("pending", 0)], "nothing is written off because of it"


def test_one_odd_answer_does_not_stop_the_other_pictures(
    backend, store, vault, monkeypatch
) -> None:
    backend.threads["1"] = [message("m1", link("m1")), message("m2", link("m2"))]

    def fetch(attachment: Attachment) -> bytes:
        if attachment.message_id == "m1":
            raise ValueError("a guest name could be in here")
        return JPG

    monkeypatch.setattr(backend, "fetch_attachment", fetch)
    result = run_sync(backend, store, vault)
    assert result.stored == 1 and result.failed == ["m1"]
    row = state(store, "m1")
    assert (row.status, row.error) == ("pending", "unexpected answer (ValueError)")


def test_text_filed_as_a_document_by_an_earlier_version_is_removed_once(
    backend, store, vault
) -> None:
    """Earlier versions stored whatever a link answered, also the page of a dead link."""
    real = bytes(range(256))  # a file of a kind this package does not know
    backend.threads["1"] = [message("m1", link("m1")), message("m2", link("m2", OLD))]
    backend.blobs[("m1", 0)] = real
    backend.blobs[("m2", 0)] = real[::-1]
    assert run_sync(backend, store, vault).stored == 2
    junk = next(doc for doc in store.documents() if doc.message_id == "m2")
    vault.write(Path(junk.path), b"<html><body>Please sign in</body></html>")
    store.set_meta(documents.JUNK_CHECKED_KEY, "")  # as a database of the earlier version

    backend.blobs[("m2", 0)] = JPG  # the platform now hands out the picture itself
    result = documents.sync_documents(backend, store, vault)
    assert (result.discarded, result.stored) == (1, 1)
    assert not (vault.root / junk.path).exists()
    kinds = {doc.message_id: doc.ext for doc in store.documents()}
    assert kinds == {"m1": "bin", "m2": "jpg"}, "the unknown kind stays, the page is gone"
    assert state(store, "m2").status == "stored"
    assert store.audit_log()[0]["action"] == "documents.discard"
    assert documents.sync_documents(backend, store, vault).discarded == 0
    assert store.get_meta(documents.JUNK_CHECKED_KEY) == "1"


def test_a_lost_key_is_not_replaced_while_documents_exist(
    backend, store, vault, tmp_path
) -> None:
    backend.threads["1"] = [
        message("m1", Attachment(backend="fake", message_id="m1", inline_data=PNG))]
    run_sync(backend, store, vault)
    backend.threads["1"].append(
        message("m2", Attachment(backend="fake", message_id="m2", inline_data=JPG)))

    lost = Vault(vault.root, MemorySecrets())
    with pytest.raises(RentalkitError, match="holds encrypted documents"):
        run_sync(backend, store, lost)
    assert lost._secrets.get(DOCUMENTS_KEY) is None, "a new key would hide the loss"
    assert (state(store, "m2").status, state(store, "m2").attempts) == ("pending", 0)
    with pytest.raises(RentalkitError, match="Restore the key"):
        lost.write(Path("a/b.enc"), b"x")
    assert run_sync(backend, store, vault).stored == 1, "with the key back it goes on"

    empty = Vault(tmp_path / "new", MemorySecrets())
    empty.require_key()
    assert empty._secrets.get(DOCUMENTS_KEY), "an empty folder gets a key of its own"


def test_the_same_file_sent_for_two_stays_belongs_to_both(
    backend, store, vault, monkeypatch
) -> None:
    """A returning guest sends the same passport picture again."""
    # The day a document was stored counts for the purge: not the day the test is run.
    monkeypatch.setattr("rentalkit.store._now", lambda: "2027-03-01T10:00:00+00:00")
    backend.reservations.append(make_reservation(
        "2", "HMSYNTH002", arrival=date(2027, 6, 1), departure=date(2027, 6, 5)))
    backend.threads["1"] = [
        message("m1", Attachment(backend="fake", message_id="m1", inline_data=PNG))]
    backend.threads["2"] = [message(
        "m2", Attachment(backend="fake", message_id="m2", inline_data=PNG), reservation_id="2")]
    synced = messages.sync_messages(backend, store, today=TODAY, ahead_days=365)
    result = documents.sync_documents(backend, store, vault, fresh=synced.fresh_attachments)
    assert (result.stored, result.duplicates) == (1, 1)
    (doc,) = store.documents()
    assert [d.id for d in store.documents("HMSYNTH002")] == [doc.id], "listed under both stays"
    assert sorted(store.document_keys(doc.id)) == ["HMSYNTH001", "HMSYNTH002"]

    between = datetime(2027, 5, 1, tzinfo=UTC)  # long after the first stay, before the second
    assert documents.purge(store, vault, older_than_days=30, apply=True, now=between) == []
    after = datetime(2027, 7, 10, tzinfo=UTC)
    assert [d.id for d in documents.purge(store, vault, older_than_days=30, apply=True,
                                          now=after)] == [doc.id]


def test_two_pictures_that_shared_one_id_are_both_there_afterwards(backend, store, vault):
    """An earlier version gave two pictures sent in the same second one id, and kept one."""
    backend.threads["1"] = [message("legacy", link("legacy"))]
    backend.blobs[("legacy", 0)] = PNG
    assert run_sync(backend, store, vault).stored == 1

    def renamed(id_: str, content: bytes) -> Message:
        backend.blobs[(id_, 0)] = content
        return message(id_, link(id_)).model_copy(
            update={"previous_ids": ["legacy"], "previous_shared": True})

    backend.threads["1"] = [renamed("mlegacy", JPG), renamed("mlegacy-2", PNG)]
    result = run_sync(backend, store, vault)
    assert (result.stored, result.duplicates, result.missed) == (1, 0, []), \
        "the picture stored before is this message's own: it is no second copy"
    assert [m.id for m in store.thread("HMSYNTH001")] == ["mlegacy", "mlegacy-2"]
    rows = {row.message_id: row for row in store.thread_attachments("HMSYNTH001")}
    by_content = {doc.sha256: doc.id for doc in store.documents()}
    assert len(by_content) == 2, "both pictures are stored now"
    assert rows["mlegacy-2"].document_id != rows["mlegacy"].document_id
    assert (rows["mlegacy"].status, rows["mlegacy-2"].status) == ("stored", "stored")
    assert vault.read(store.document(rows["mlegacy"].document_id).path) == JPG
    assert vault.read(store.document(rows["mlegacy-2"].document_id).path) == PNG
    listed = {doc.message_id: vault.read(doc.path) for doc in store.documents()}
    assert listed == {"mlegacy": JPG, "mlegacy-2": PNG}, \
        "each document is listed under the message that carried it"


def with_ids_of_the_booking_site(backend: FakeBackend) -> None:
    """Two pictures sent in the same second had ids made up here ("mhash", "mhash-2").
    Now the booking site's ids arrive, and the conversation names what each message was
    known as: an id that stood for several, so the pictures are looked at again."""
    backend.threads["1"] = [
        message(new, link(new)).model_copy(
            update={"previous_ids": ["hash", old], "previous_shared": True})
        for new, old in (("airbnb-9001", "mhash"), ("airbnb-9002", "mhash-2"))]


def stored_twins(backend: FakeBackend, store, vault) -> dict[str, int]:
    """Both pictures are stored, each as a document of its own. Returns the document of
    each message, by the id the booking site gives the message later."""
    backend.threads["1"] = [message("mhash", link("mhash")), message("mhash-2", link("mhash-2"))]
    backend.blobs.update({("mhash", 0): PNG, ("mhash-2", 0): JPG})
    assert run_sync(backend, store, vault).stored == 2
    ids = {doc.message_id: doc.id for doc in store.documents()}
    return {"airbnb-9001": ids["mhash"], "airbnb-9002": ids["mhash-2"]}


def test_a_stored_picture_that_is_looked_at_again_is_not_missed_when_its_link_is_refused(
    backend, store, vault
) -> None:
    """The pictures are on file. Looking at them again needs a download, and by then the
    platform refuses the links for good. Given up, such a picture is what it was before:
    stored, as the document that is still listed under its message. Reported as missed,
    the owner would be sent to fetch by hand what is on file."""
    on_file = stored_twins(backend, store, vault)
    with_ids_of_the_booking_site(backend)
    backend.blobs.clear()  # every link is refused from now on
    for tries in (2, 4):
        result = run_sync(backend, store, vault)
        assert sorted(result.missed) == ["airbnb-9001", "airbnb-9002"], \
            "not given up yet: a later download can still say which picture is which"
        assert {row.attempts for row in store.thread_attachments("HMSYNTH001")} == {tries}

    result = run_sync(backend, store, vault)  # the last of the tries a refused link gets
    assert (result.stored, result.duplicates, result.missed, result.failed) == (0, 0, [], [])
    rows = {row.message_id: row for row in store.thread_attachments("HMSYNTH001")}
    assert {key: (row.status, row.document_id, row.error) for key, row in rows.items()} == {
        "airbnb-9001": ("stored", on_file["airbnb-9001"], None),
        "airbnb-9002": ("stored", on_file["airbnb-9002"], None)}
    assert documents.describe(rows["airbnb-9001"]) == (
        f"stored as document {on_file['airbnb-9001']}")
    assert {doc.message_id: vault.read(doc.path) for doc in store.documents()} == {
        "airbnb-9001": PNG, "airbnb-9002": JPG}, "the files were not touched"
    assert run_sync(backend, store, vault).missed == [], "and it stays that way"


def test_a_stored_picture_that_is_looked_at_again_is_not_missed_when_the_download_fails(
    backend, store, vault, monkeypatch
) -> None:
    """The same when the download fails in another way, try after try."""
    on_file = stored_twins(backend, store, vault)
    with_ids_of_the_booking_site(backend)

    def broken(attachment: Attachment) -> bytes:
        raise BackendError(f"attachment download failed with HTTP 500 (message "
                           f"{attachment.message_id})")

    monkeypatch.setattr(backend, "fetch_attachment", broken)
    for _ in range(documents.MAX_ATTEMPTS - 1):
        result = run_sync(backend, store, vault)
        assert sorted(result.failed) == ["airbnb-9001", "airbnb-9002"] and result.missed == []
    result = run_sync(backend, store, vault)
    assert (result.failed, result.missed) == ([], [])
    assert {row.message_id: (row.status, row.document_id)
            for row in store.thread_attachments("HMSYNTH001")} == {
        "airbnb-9001": ("stored", on_file["airbnb-9001"]),
        "airbnb-9002": ("stored", on_file["airbnb-9002"])}


def test_of_two_pictures_that_shared_one_id_only_the_one_on_file_is_stored_when_given_up(
    backend, store, vault
) -> None:
    """An earlier version kept one of two pictures under an id that stood for both. The
    links are refused for good when they are looked at again: one document is on file,
    so one picture is stored and the other is missed, which is true."""
    backend.threads["1"] = [message("legacy", link("legacy"))]
    backend.blobs[("legacy", 0)] = PNG
    assert run_sync(backend, store, vault).stored == 1
    (doc,) = store.documents()
    backend.threads["1"] = [
        message(id_, link(id_)).model_copy(
            update={"previous_ids": ["legacy"], "previous_shared": True})
        for id_ in ("mlegacy", "mlegacy-2")]
    backend.blobs.clear()
    for _ in range(3):
        result = run_sync(backend, store, vault)
    assert result.missed == ["mlegacy-2"]
    assert {row.message_id: (row.status, row.document_id)
            for row in store.thread_attachments("HMSYNTH001")} == {
        "mlegacy": ("stored", doc.id), "mlegacy-2": ("missed", None)}


@pytest.mark.parametrize("copy", ["sent for a later stay", "added by hand for a later stay"])
def test_a_copy_for_another_stay_does_not_keep_a_document_from_its_own_message(
    backend, store, vault, copy
) -> None:
    """As above, and the same file is also on record for a later stay: a message of that
    stay carried it again, or the owner handed it in for it. Such a copy does not hold
    the document as its own, so the message that carried it takes it over all the same.
    Otherwise the document has copies only and is listed under the message that carried
    the other picture, until the next start puts that right."""
    later = make_reservation("2", "HMSYNTH002", arrival=date(2027, 6, 1),
                             departure=date(2027, 6, 5))
    backend.reservations.append(later)
    backend.threads["1"] = [message("legacy", link("legacy"))]
    backend.blobs[("legacy", 0)] = PNG
    assert run_sync(backend, store, vault).stored == 1
    (doc,) = store.documents()
    if copy == "sent for a later stay":
        backend.threads["2"] = [message("m2", link("m2"), reservation_id="2")]
        backend.blobs[("m2", 0)] = PNG
        assert run_sync(backend, store, vault).duplicates == 1
    else:
        assert documents.add_document(store, vault, later, PNG) == (doc, False)
    (other,) = [row for row in store._db.execute(
        "SELECT message_id, status, document_id FROM attachments WHERE res_key = 'HMSYNTH002'")]
    assert (other["status"], other["document_id"]) == ("duplicate", doc.id)

    def renamed(id_: str, content: bytes) -> Message:
        backend.blobs[(id_, 0)] = content
        return message(id_, link(id_)).model_copy(
            update={"previous_ids": ["legacy"], "previous_shared": True})

    backend.threads["1"] = [renamed("mlegacy", JPG), renamed("mlegacy-2", PNG)]
    result = run_sync(backend, store, vault)
    assert (result.stored, result.duplicates, result.missed) == (1, 0, []), \
        "the picture stored before is this message's own: it is no second copy"
    rows = {row.message_id: row for row in store.thread_attachments("HMSYNTH001")}
    assert (rows["mlegacy"].status, rows["mlegacy-2"].status) == ("stored", "stored")
    assert rows["mlegacy-2"].document_id == doc.id
    listed = {found.message_id: vault.read(found.path) for found in store.documents()}
    assert listed == {"mlegacy": JPG, "mlegacy-2": PNG}, \
        "each document is listed under the message that carried it"
    (other,) = [row for row in store._db.execute(
        "SELECT status, document_id FROM attachments WHERE res_key = 'HMSYNTH002'")]
    assert (other["status"], other["document_id"]) == ("duplicate", doc.id), \
        "the copy of the later stay is still a copy"
    store._settle_copies()  # what the next start does
    assert store.audit_actions("documents.settle") == [], "nothing is left for it to repair"


def test_a_file_added_by_hand_is_not_taken_for_the_picture_of_a_message(
    backend, store, vault
) -> None:
    """The same file handed in by the owner and sent by the guest: the message's picture
    is a second copy of it, as before, and the document stays the owner's."""
    (reservation,) = backend.reservations
    store.upsert_reservations([reservation])
    mine, _ = documents.add_document(store, vault, reservation, PNG)
    backend.threads["1"] = [message("m1", link("m1"))]
    backend.blobs[("m1", 0)] = PNG
    result = run_sync(backend, store, vault)
    assert (result.stored, result.duplicates) == (0, 1)
    row = state(store)
    assert (row.status, row.document_id) == ("duplicate", mine.id)
    (doc,) = store.documents()
    assert (doc.backend, doc.message_id) == ("manual", mine.message_id)


def test_only_an_attachment_of_the_same_backend_and_stay_claims_a_document(
    backend, store, vault
) -> None:
    backend.threads["1"] = [message("m1", link("m1"))]
    backend.blobs[("m1", 0)] = PNG
    assert run_sync(backend, store, vault).stored == 1
    (doc,) = store.documents()
    # As after an update: the attachment the document was made from waits to be looked
    # at again, so nothing points at the document.
    store._db.execute("UPDATE attachments SET status = 'pending', document_id = NULL")
    store._db.commit()

    def row(message_id: str, *, source: str = "fake", key: str = "HMSYNTH001") -> AttachmentRow:
        return AttachmentRow(backend=source, message_id=message_id, idx=1, res_key=key,
                             name=None, mime_type=None, url=None, status="pending",
                             document_id=None)

    assert not store.claim_document(doc.id, row("m2", key="HMSYNTH002")), "another stay"
    assert not store.claim_document(doc.id, row("m3", source="elsewhere")), "another backend"
    assert store.document(doc.id).message_id == "m1"
    assert store.claim_document(doc.id, row("m4"))
    assert (store.document(doc.id).message_id, store.document(doc.id).idx) == ("m4", 1)

    store._db.execute("UPDATE attachments SET status = 'stored', document_id = ?", (doc.id,))
    store._db.commit()
    assert not store.claim_document(doc.id, row("m5")), "an attachment points at it now"
    assert store.document(doc.id).message_id == "m4"


def test_what_was_missed_or_left_out_is_fetched_for_every_stay_on_request(store, vault) -> None:
    backend = FakeBackend()
    old = make_reservation("1", "HMSYNTH001", arrival=date(2026, 6, 1),
                           departure=date(2026, 6, 5))
    recent = make_reservation("2", "HMSYNTH002")
    backend.reservations = [old, recent]
    backend.threads["1"] = [
        message("m1", Attachment(backend="fake", message_id="m1", inline_data=PNG))]
    backend.threads["2"] = [message("m2", link("m2"), reservation_id="2")]
    synced = messages.sync_messages(backend, store, today=TODAY, back_days=365)
    first = documents.sync_documents(backend, store, vault, fresh=synced.fresh_attachments)
    assert (first.stored, first.skipped, first.missed) == (0, 1, ["m2"])

    backend.blobs[("m2", 0)] = JPG
    plain = documents.sync_documents(backend, store, vault)
    assert plain.stored == 0, "neither is taken up again unless asked"
    retried = documents.sync_documents(backend, store, vault, retry_missed=True)
    assert (retried.stored, retried.missed, retried.skipped) == (1, [], 1)
    everything = documents.sync_documents(backend, store, vault, past=True)
    assert (everything.stored, everything.skipped) == (1, 0)
    assert sorted(doc.res_key for doc in store.documents()) == ["HMSYNTH001", "HMSYNTH002"]


def test_a_picture_put_aside_stays_aside_until_its_conversation_is_asked_for(
    backend, store, vault
) -> None:
    backend.threads["1"] = [message("m1", link("m1", OLD))]
    assert run_sync(backend, store, vault).missed == ["m1"]
    assert store.dismiss_attachments("HMSYNTH001", message_id="other") == 0
    assert store.dismiss_attachments("HMSYNTH001") == 1
    assert state(store).status == "dismissed"

    backend.threads["1"] = [message("m1", link("m1", NEW))]  # even with a new link
    backend.blobs[("m1", 0)] = JPG
    quiet = run_sync(backend, store, vault, retry_missed=True)
    assert (quiet.stored, quiet.missed) == (0, []) and state(store).status == "dismissed"
    asked = documents.fetch_thread(backend, store, vault, backend.reservations[0])
    assert asked.stored == 1 and state(store).status == "stored"


def test_states_are_said_in_plain_words(backend, store, vault) -> None:
    backend.threads["1"] = [
        message("m1", Attachment(backend="fake", message_id="m1", inline_data=PNG)),
        message("m2", link("m2")),
    ]
    run_sync(backend, store, vault)
    assert documents.describe(state(store, "m1")) == "stored as document 1"
    assert documents.describe(state(store, "m2")) == "could not be downloaded: expired"
    store.dismiss_attachments("HMSYNTH001")
    assert "marked it as dealt with" in documents.describe(state(store, "m2"))
    store.delete_document(1)
    assert documents.describe(state(store, "m1")) == "deleted with the documents of this stay"


@pytest.mark.filterwarnings("ignore::UserWarning")  # the imaging library on broken data
def test_a_picture_browsers_do_not_draw_becomes_a_jpeg_for_viewing() -> None:
    image = pytest.importorskip("PIL.Image")
    import io

    buffer = io.BytesIO()
    image.new("RGBA", (40, 30), (200, 30, 30, 255)).save(buffer, format="TIFF")
    tiff = buffer.getvalue()
    assert detect_type(tiff) == ("tif", "image/tiff")
    converted = documents.as_jpeg(tiff, "tif")
    assert converted is not None and detect_type(converted) == ("jpg", "image/jpeg")
    with image.open(io.BytesIO(converted)) as shown:
        assert shown.size == (40, 30)
    assert documents.as_jpeg(b"II*\x00 not really a picture", "tif") is None


def test_a_phone_picture_in_heic_format_is_recognised_and_converted() -> None:
    image = pytest.importorskip("PIL.Image")
    pillow_heif = pytest.importorskip("pillow_heif")
    import io

    pillow_heif.register_heif_opener()
    buffer = io.BytesIO()
    image.new("RGB", (64, 48), (10, 120, 200)).save(buffer, format="HEIF")
    heic = buffer.getvalue()
    assert detect_type(heic) == ("heic", "image/heic")
    assert documents.not_a_file(heic) is None and documents.can_convert()
    converted = documents.as_jpeg(heic, "heic")
    assert converted is not None and detect_type(converted) == ("jpg", "image/jpeg")


def test_a_video_is_listed_and_never_downloaded(backend, store, vault) -> None:
    video = Attachment(backend="fake", message_id="m1", mime_type="video/mp4",
                       url="https://files.example.invalid/clip")
    backend.threads["1"] = [message("m1", video,
                                    Attachment(backend="fake", message_id="m1", index=1,
                                               inline_data=PNG))]
    backend.fetch_attachment = lambda a, real=backend.fetch_attachment: (
        pytest.fail("a video was asked for") if a.index == 0 else real(a))
    result = run_sync(backend, store, vault)
    assert (result.stored, result.missed, result.failed) == (1, [], [])
    clip, picture = sorted(store.thread_attachments("HMSYNTH001"), key=lambda r: r.idx)
    assert (clip.status, picture.status) == ("ignored", "stored")
    assert documents.describe(clip) == (
        "not downloaded: it is a video; only pictures and PDF files are kept here (watch it "
        "on the booking platform)")
    # Asking for the conversation again, or for everything that was missed, changes nothing.
    asked = documents.fetch_thread(backend, store, vault, backend.reservations[0])
    again = run_sync(backend, store, vault, retry_missed=True, past=True)
    assert (asked.stored, again.stored, again.missed) == (0, 0, [])
    assert state_of(store, 0).status == "ignored"


def test_a_picture_queued_before_it_was_known_to_be_a_video_is_put_aside(
        backend, store, vault) -> None:
    """Rows of an earlier version carry no kind: the next reading names it."""
    backend.threads["1"] = [message("m1", link("m1"))]
    run_sync(backend, store, vault)
    assert state_of(store, 0).status == "missed"
    backend.threads["1"] = [message("m1", Attachment(
        backend="fake", message_id="m1", mime_type="Video/MP4",
        url="https://files.example.invalid/new"))]
    result = run_sync(backend, store, vault)
    row = state_of(store, 0)
    assert (row.status, result.missed) == ("ignored", [])
    assert row.mime_type == "Video/MP4" and "video" in (row.error or "")

    # A fresh reading handed to the download says so even where the stored row does not.
    store.set_attachment_status(row, "pending")
    fresh = {("m1", 0): Attachment(backend="fake", message_id="m1", mime_type="video/quicktime",
                                   url="https://files.example.invalid/new")}
    backend.fetch_attachment = lambda a: pytest.fail("a video was asked for")
    documents.sync_documents(backend, store, vault, fresh=fresh)
    assert state_of(store, 0).status == "ignored"


def state_of(store, idx: int):
    (row,) = [r for r in store.thread_attachments("HMSYNTH001") if r.idx == idx]
    return row
