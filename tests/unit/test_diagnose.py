"""The attachments check: what it finds out, and that it gives nothing personal away."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from rentalkit.errors import AttachmentUnavailableError, BackendError
from rentalkit.models import Attachment, Message, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import diagnose, documents, messages
from rentalkit.services.documents import Vault
from tests.fakes import JPG, PNG, FakeBackend, make_reservation

TODAY = date(2027, 3, 1)
OLD = "https://files.example.invalid/secret-path/old.jpg?signature=abc"
NEW = "https://files.example.invalid/secret-path/new.jpg?signature=def"


def message(id_: str, *attachments: Attachment, body: str = "our passports") -> Message:
    return Message(backend="fake", id=id_, reservation_id="1", sender=Sender.guest,
                   sent_at=datetime(2027, 3, 1, 10, 0, tzinfo=UTC), body=body,
                   attachments=list(attachments))


def link(message_id: str, url: str) -> Attachment:
    return Attachment(backend="fake", message_id=message_id, url=url)


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


@pytest.fixture
def backend() -> FakeBackend:
    fake = FakeBackend()
    fake.reservations = [make_reservation("1", "HMSYNTH001", name="Zed Private")]
    return fake


def rows(store) -> dict[str, object]:
    return {row.message_id: row for row in store.thread_attachments("HMSYNTH001")}


def test_a_try_reads_the_conversation_again_first(backend, store, monkeypatch) -> None:
    backend.threads["1"] = [message("m1", link("m1", OLD)), message("m2", link("m2", OLD + "2"))]
    messages.sync_messages(backend, store, today=TODAY)
    backend.threads["1"] = [message("m1", link("m1", NEW)),
                            message("m3", link("m3", NEW)).model_copy(
                                update={"previous_ids": ["m2"]})]
    readings: list[str] = []
    listed = backend.list_messages
    monkeypatch.setattr(backend, "list_messages",
                        lambda rid: readings.append(rid) or listed(rid))
    seen: list[str | None] = []

    def fetch(attachment: Attachment) -> bytes:
        seen.append(attachment.url)
        return JPG

    monkeypatch.setattr(backend, "fetch_attachment", fetch)
    prober = diagnose.Prober(backend, store)
    said = prober.probe(rows(store)["m1"])
    assert said == "asking the platform for the file gave a jpg file of 1 kB"
    assert "a jpg file" in prober.probe(rows(store)["m2"]), "found under its earlier id"
    assert seen == [NEW, NEW], "the link handed out now is the one that is tried"
    assert readings == ["1"], "one reading serves every attachment of a conversation"
    assert {row.status for row in rows(store).values()} == {"pending"}, "nothing is stored"


@dataclass
class Answer:
    status_code: int
    content: bytes
    content_type: str = "image/jpeg"
    host: str = "files.example.invalid"


class Downloads:
    def __init__(self, answers: dict[str, Answer]) -> None:
        self.answers = answers

    def download(self, url: str) -> Answer:
        try:
            return self.answers[url]
        except KeyError:
            raise BackendError("network error downloading an attachment (ConnectError)") \
                from None


def test_a_try_says_which_link_answered_what(backend, store) -> None:
    backend.threads["1"] = [message("m1", link("m1", OLD)), message("m2", link("m2", OLD))]
    messages.sync_messages(backend, store, today=TODAY)
    backend.threads["1"] = [message("m1", link("m1", NEW)), message("m2", link("m2", OLD))]
    backend.client = Downloads({
        NEW: Answer(200, JPG),
        OLD: Answer(403, b"<?xml version='1.0'?><Error><Code>AccessDenied</Code></Error>",
                    "application/xml"),
    })
    prober = diagnose.Prober(backend, store)
    fresh = prober.probe(rows(store)["m1"])
    assert fresh == ("a new link answered HTTP 200 (image/jpeg) from files.example.invalid: "
                     "a jpg file of 1 kB")
    stale = prober.probe(rows(store)["m2"])
    assert stale.startswith("the same link as on file answered HTTP 403 (application/xml)")
    assert "what came back is a web page" in stale
    for said in (fresh, stale):
        assert "secret-path" not in said and "signature" not in said and "abc" not in said


def test_a_try_says_when_the_conversation_gives_nothing(backend, store, monkeypatch) -> None:
    backend.threads["1"] = [
        message("m1", link("m1", OLD)),
        message("m2", Attachment(backend="fake", message_id="m2", inline_data=PNG))]
    messages.sync_messages(backend, store, today=TODAY)
    prober = diagnose.Prober(backend, store)
    assert prober.probe(rows(store)["m2"]) == (
        "the platform sent the content itself: a png file of 1 kB")

    backend.threads["1"] = []
    gone = diagnose.Prober(backend, store).probe(rows(store)["m1"])
    assert gone.startswith("the conversation, read again just now, no longer lists this "
                           "attachment; asking the platform for the file gave: expired")

    def down(reservation_id: str) -> list[Message]:
        raise BackendError("GET /messages failed: HTTP 502")

    monkeypatch.setattr(backend, "list_messages", down)
    unread = diagnose.Prober(backend, store).probe(rows(store)["m1"])
    assert unread.startswith("reading the conversation again gave: HTTP 502; ")

    def gone_for_good(attachment: Attachment) -> bytes:
        raise AttachmentUnavailableError("the link of message m1 answered HTTP 404")

    monkeypatch.setattr(backend, "fetch_attachment", gone_for_good)
    assert "HTTP 404" in diagnose.Prober(backend, store).probe(rows(store)["m1"])


def test_a_try_gives_the_status_of_an_answer_and_never_the_platforms_words(
        backend, store, monkeypatch) -> None:
    """The report is passed on when asking for help, and nobody knows what a platform
    writes into an error answer: the status is given, as in the log of the sync."""
    words = "No conversation for the guest Zed Private"
    backend.threads["1"] = [message("m1", link("m1", OLD))]
    messages.sync_messages(backend, store, today=TODAY)

    def refused(reservation_id: str) -> list[Message]:
        raise BackendError(f"fake API error: HTTP 404 on GET /reservations/1/messages ({words})")

    def no_file(attachment: Attachment) -> bytes:
        raise BackendError(f"fake API error: HTTP 500 on GET /files ({words})")

    monkeypatch.setattr(backend, "list_messages", refused)
    monkeypatch.setattr(backend, "fetch_attachment", no_file)
    said = diagnose.Prober(backend, store).probe(rows(store)["m1"])
    assert said == ("reading the conversation again gave: HTTP 404; asking the platform for "
                    "the file gave: HTTP 500")

    def unreachable(reservation_id: str) -> list[Message]:
        raise BackendError("network error (ConnectError)") from ConnectionError(words)

    monkeypatch.setattr(backend, "list_messages", unreachable)
    said = diagnose.Prober(backend, store).probe(rows(store)["m1"])
    assert said.startswith("reading the conversation again gave: no usable answer "
                           "(ConnectionError); ")
    assert words not in said


def test_stored_documents_are_opened_and_problems_named_without_paths(
    backend, store, vault, tmp_path
) -> None:
    backend.threads["1"] = [
        message("m1", Attachment(backend="fake", message_id="m1", inline_data=PNG)),
        message("m2", Attachment(backend="fake", message_id="m2", inline_data=JPG)),
        message("m3", Attachment(backend="fake", message_id="m3", inline_data=b"%PDF-1.7 x")),
    ]
    synced = messages.sync_messages(backend, store, today=TODAY)
    documents.sync_documents(backend, store, vault, fresh=synced.fresh_attachments)
    fine = diagnose.stored(store, vault)
    assert (fine.total, fine.kinds, fine.problems) == (3, {"jpg": 1, "pdf": 1, "png": 1}, {})

    by_message = {doc.message_id: doc for doc in store.documents()}
    (vault.root / by_message["m1"].path).unlink()
    vault.write(Path(by_message["m2"].path), b"<html>Please sign in</html>")
    vault.write(Path(by_message["m3"].path), JPG)
    found = diagnose.stored(store, vault, res_key="HMSYNTH001")
    assert found.problems == {
        "the file is not in the documents folder": 1,
        "is not a picture or a PDF (a web page or an error text)": 1,
        "its content is of another kind than recorded": 1,
    }
    locked = diagnose.stored(store, Vault(vault.root, MemorySecrets()))
    assert locked.problems["cannot be decrypted (the key is missing or is another one)"] == 2
    assert "Private" not in str(found) + str(locked), "paths hold a name and are never shown"
    assert diagnose.stored(store, vault, res_key="HMNOPE").total == 0


def test_pictures_inside_message_html_and_other_backends_are_counted(backend, store) -> None:
    backend.threads["1"] = [
        message("m1", link("m1", OLD)).model_copy(update={
            "raw": {"messageHtml": "<p>our ids</p><IMG src='https://files.example.invalid/x'>"}}),
        message("m2"),
    ]
    messages.sync_messages(backend, store, today=TODAY)
    earlier = make_reservation("b-1", "HMSYNTH001", backend="elsewhere")
    store.upsert_messages(earlier, [Message(
        backend="elsewhere", id="e1", reservation_id="b-1", sender=Sender.guest, body="x",
        attachments=[Attachment(backend="elsewhere", message_id="e1", url=OLD)])])
    found = diagnose.report(store, "fake")
    assert found.embedded == 1 and found.elsewhere == {"elsewhere": 1}
    assert found.counts == {"pending": 1}
