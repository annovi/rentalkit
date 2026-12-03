"""`rentalkit docs check` and what is printed about a stored document that has something
wrong: the document is named by its id, the owner is told what can be done, and neither
a path (it holds a last name) nor a piece of a link that may be a token is shown."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import load_config
from rentalkit.models import Attachment, Message, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import diagnose, documents, idscan
from rentalkit.services import guests as guest_service
from rentalkit.services.diagnose import describe_link
from rentalkit.services.documents import Vault
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import JPG, PNG, FakeBackend, make_reservation

runner = CliRunner()
PASSWORD = "correct horse battery"
# The start of an MP4 file: a kind the first published version could not tell.
VIDEO = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"synthetic-video-bytes" * 8
TOKEN = "SECRETTOKEN123"


def run(*args: str):
    return runner.invoke(cli.app, list(args))


@pytest.fixture
def env(tmp_path, monkeypatch):
    """The command line with a fake platform: one coming stay, whose guest (last name
    Private) has sent two pictures."""
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "200")
    arrival = load_config().today() + timedelta(days=10)
    backend = FakeBackend()
    backend.reservations = [make_reservation("1", "HMSYNTH001", arrival=arrival,
                                             departure=arrival + timedelta(days=4),
                                             name="Zed Private")]
    backend.threads["1"] = [Message(
        backend="fake", id="m1", reservation_id="1", sender=Sender.guest,
        sent_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC), body="our passports",
        attachments=[Attachment(backend="fake", message_id="m1", index=0, inline_data=PNG),
                     Attachment(backend="fake", message_id="m1", index=1, inline_data=JPG)])]
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    return backend, secrets, tmp_path


def files(tmp_path: Path) -> dict[int, Path]:
    """The encrypted file of every stored document, by document id."""
    store = Store(load_config().db_path)
    try:
        return {doc.id: tmp_path / "docs" / doc.path for doc in store.documents()}
    finally:
        store.close()


def nothing_private(text: str) -> None:
    for private in ("Private", "Zed", ".enc", "our passports", TOKEN):
        assert private not in text, f"{private!r} must not be printed"


def line(output: str, start: str) -> str:
    """The one line of a command's output that begins like this."""
    (found,) = [text for text in output.splitlines() if text.startswith(start)]
    return found


# ------------------------------------------------------------------ links


def test_only_what_stands_before_an_equals_sign_is_shown_of_a_link() -> None:
    bare = describe_link(f"https://cdn.example.invalid/f/abc.jpg?{TOKEN}")
    assert bare == "https://cdn.example.invalid/....jpg ?1 value(s) without a name (52 characters)"
    mixed = describe_link(f"https://cdn.example.invalid/f/abc.jpg?exp=1&{TOKEN}&sig=2&other")
    assert " ?exp,sig,2 value(s) without a name (" in mixed and TOKEN not in mixed
    assert "other" not in mixed, "a piece without a value is not taken for a name"
    named = describe_link("https://cdn.example.invalid/f/abc.jpg?sig=2&exp=1&empty=")
    assert " ?exp,sig,1 value(s) without a name (" in named, \
        "names are listed as before; one without a value could be a token (see " \
        "test_link_description.py)"
    assert describe_link("https://cdn.example.invalid/f/abc.jpg") == (
        "https://cdn.example.invalid/....jpg (37 characters)")


def test_the_check_does_not_print_a_link_whose_query_is_one_bare_value(env) -> None:
    backend, _, _ = env
    backend.threads["1"] = [Message(
        backend="fake", id="m9", reservation_id="1", sender=Sender.guest,
        sent_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC), body="our passports",
        attachments=[Attachment(backend="fake", message_id="m9",
                                url=f"https://cdn.example.invalid/f/abc.jpg?{TOKEN}")])]
    assert run("messages", "sync").exit_code == 0  # the fake has no file for it: missed
    result = run("docs", "check")
    assert result.exit_code == 0, result.output
    missed = line(result.output, "- HMSYNTH001 ")
    assert "message m9 #0: missed" in missed
    assert "https://cdn.example.invalid/....jpg ?1 value(s) without a name" in missed
    nothing_private(result.output)


# ------------------------------------------------- what is wrong, and with which


def an_earlier_version_stored_a_video(tmp_path: Path, secrets: MemorySecrets) -> int:
    """File a video the way the first published version did: it could not tell the kind
    and kept the file as `.bin`. Returns the id of the document."""
    store = Store(load_config().db_path)
    reservation = store.find_reservation("HMSYNTH001")
    store.upsert_messages(reservation, [Message(
        backend="fake", id="v1", reservation_id="1", sender=Sender.guest,
        sent_at=datetime(2026, 12, 2, 10, 0, tzinfo=UTC), body="the way to the door",
        attachments=[Attachment(backend="fake", message_id="v1",
                                url="https://files.example.invalid/v1?signature=abc")])],
        attachments=True)
    (row,) = [row for row in store.thread_attachments("HMSYNTH001") if row.message_id == "v1"]
    path = Path(files(tmp_path)[1]).parent.relative_to(tmp_path / "docs") / "v1_0.bin.enc"
    Vault(tmp_path / "docs", secrets).write(path, VIDEO)
    doc_id = store.add_document(sha256=hashlib.sha256(VIDEO).hexdigest(), size=len(VIDEO),
                                ext="bin", mime_type="application/octet-stream",
                                path=str(path), attachment=row)
    store.set_attachment_status(row, "stored", document_id=doc_id)
    store.close()
    return doc_id


def test_a_video_an_earlier_version_stored_is_named_with_what_becomes_of_it(env) -> None:
    backend, secrets, tmp_path = env
    assert run("sync", "--all").exit_code == 0
    assert "- every one of them can be opened" in run("docs", "check").output
    video = an_earlier_version_stored_a_video(tmp_path, secrets)
    assert video == 3

    result = run("docs", "check")
    assert result.exit_code == 0, result.output
    assert "Documents on disk: 3 (bin 1, jpg 1, png 1)" in result.output
    assert line(result.output, "- 1 document(s)") == (
        "- 1 document(s): its content is of another kind than recorded (document 3). "
        "An earlier version stored it before it could tell that kind (a video, say). "
        "Nothing is lost: the Documents page hands the file out as it is, and it is "
        "deleted with the documents of its stay.")
    assert "every one of them can be opened" not in result.output
    nothing_private(result.output)

    # What the line says is so. The page hands the file out as it is ...
    set_password(secrets, PASSWORD)
    client = TestClient(create_app(WebState(load_config(), secrets, backend)),
                        follow_redirects=False)
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)
    assert client.post("/login", data={"csrf": csrf, "password": PASSWORD}).status_code == 303
    assert f'href="/documents/{video}/view"' in client.get("/documents").text
    handed_out = client.get(f"/documents/{video}/view")
    assert handed_out.status_code == 200 and handed_out.content == VIDEO
    assert handed_out.headers["content-disposition"] == 'attachment; filename="document-3.bin"'

    # ... and it goes when the documents of its stay are deleted.
    store = Store(load_config().db_path)
    gone = documents.purge(store, Vault(tmp_path / "docs", secrets), older_than_days=30,
                           apply=True, now=datetime.now(UTC) + timedelta(days=60))
    store.close()
    assert sorted(doc.id for doc in gone) == [1, 2, 3]
    assert "Documents on disk: 0" in run("docs", "check").output


def test_every_document_with_the_same_problem_is_named(env) -> None:
    _, _, tmp_path = env
    assert run("sync", "--all").exit_code == 0
    for path in files(tmp_path).values():
        path.unlink()
    result = run("docs", "check")
    assert result.exit_code == 0, result.output
    problem = line(result.output, "- 2 document(s)")
    assert problem.startswith(
        "- 2 document(s): the file is not in the documents folder (documents 1, 2). "
        "Restore the documents folder from a backup. Failing that, save the picture from "
        "the booking platform and add it (`rentalkit docs add <code> <file>`)")
    nothing_private(result.output)

    one_stay = run("docs", "check", "--reservation", "HMSYNTH001")
    assert "(documents 1, 2)" in one_stay.output
    nothing_private(one_stay.output)


def test_a_long_list_of_documents_is_cut_short() -> None:
    assert cli._doc_ids([7]) == "document 7"
    assert cli._doc_ids([3, 5]) == "documents 3, 5"
    many = cli._doc_ids(list(range(1, 26)))
    assert many.startswith("documents 1, 2, 3, ") and many.endswith("19, 20 and 5 more")


def test_each_problem_has_its_advice() -> None:
    assert set(diagnose.ADVICE) == {diagnose.NO_FILE, diagnose.NO_KEY, diagnose.NO_DOCUMENT,
                                    diagnose.OTHER_KIND}
    for advice in diagnose.ADVICE.values():
        assert advice.endswith("."), "a sentence the owner can act on"


def test_handing_in_the_very_same_file_puts_a_missing_one_back(env) -> None:
    """What the line about a missing file advises, done."""
    _, _, tmp_path = env
    assert run("sync", "--all").exit_code == 0
    files(tmp_path)[1].unlink()
    assert "the file is not in the documents folder (document 1)" in run("docs", "check").output

    other = tmp_path / "another.png"
    other.write_bytes(PNG + b"-another-picture")
    added = run("docs", "add", "HMSYNTH001", str(other))
    assert "another.png: stored as document 3 of HMSYNTH001" in added.output
    assert "the file is not in the documents folder (document 1)" in run("docs", "check").output, \
        "another file is a new document: the one without its file stays listed"

    same = tmp_path / "saved-from-the-platform.png"
    same.write_bytes(PNG)
    again = run("docs", "add", "HMSYNTH001", str(same))
    assert again.exit_code == 0
    assert "saved-from-the-platform.png: already stored as document 1 of HMSYNTH001" in \
        again.output
    after = run("docs", "check")
    assert "- every one of them can be opened" in after.output
    assert "not in the documents folder" not in after.output


# ----------------------------------------------------- a file that is gone


def test_a_missing_file_is_reported_without_its_path_by_every_command(env, monkeypatch) -> None:
    """The path of a stored document holds the guest's last name. The scheduled job
    prints into a log, so what it says about a missing file must not hold the path."""
    _, _, tmp_path = env
    monkeypatch.setattr(idscan, "availability", lambda: None)
    monkeypatch.setattr(idscan, "mrz_model", lambda data_dir: "ocrb")
    monkeypatch.setattr(guest_service, "default_reader", lambda config: lambda data, ext: [])
    assert run("messages", "sync").exit_code == 0  # stores both pictures, reads neither
    stored = files(tmp_path)
    assert "Private" in str(stored[1]), "the folder of a stay is named after the guest"
    stored[1].unlink()
    said = "the file of a stored document is not in the documents folder"

    job = run("sync", "--all")
    assert job.exit_code == 0, job.output
    assert f"note: guest reading: {said} (`rentalkit docs check` says which)" in job.output
    assert "documents_read=2 " in job.output, "the other document is read all the same"
    nothing_private(job.output)

    by_hand = run("guests", "scan", "--rescan")
    assert by_hand.exit_code == 0 and said in by_hand.output and "1 failed" in by_hand.output
    nothing_private(by_hand.output)

    opened = run("docs", "open", "1")
    assert opened.exit_code == 1 and said in opened.output
    nothing_private(opened.output)

    check = run("docs", "check")
    assert "the file is not in the documents folder (document 1)" in check.output, \
        "which one it is, the check says by its id"
    nothing_private(check.output)
