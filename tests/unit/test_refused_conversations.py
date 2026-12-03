"""A conversation the platform refuses again and again is put aside and named.

Reading the earlier conversations again must come to an end: one that the platform
answers with a refusal each time is not announced as "still to be read" for ever. After
`MAX_REFUSALS` such answers it is put aside, the commands and the Documents page name it
with the platform's answer, and asking for that one conversation still works. A platform
that does not answer at all, or that asks to wait, is never taken for a refusal.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.errors import AttachmentTooLargeError, BackendError
from rentalkit.models import Attachment, Message, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import documents, idscan, messages
from rentalkit.services.documents import Vault
from rentalkit.store import MAX_REFUSALS, Store
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import PNG, FakeBackend, make_reservation

PASSWORD = "correct horse battery"
runner = CliRunner()


def code(n: int) -> str:
    return f"HMSYNTH00{n}"


def picture(n: int) -> bytes:
    return PNG + f"-of-stay-{n}".encode()


class Platform(FakeBackend):
    """Stays 1 to `stays` that ended long ago, the later the number the later the
    arrival, each with one picture in its conversation. Some conversations can be made
    to be refused (HTTP 404), to get no answer (HTTP 500) or to ask to wait (HTTP 429)."""

    def __init__(self, stays: int, today: date) -> None:
        super().__init__()
        self.readings: list[str] = []
        self.gone: set[str] = set()
        self.down: set[str] = set()
        self.too_soon: set[str] = set()
        for n in range(1, stays + 1):
            arrival = today - timedelta(days=400 - 30 * n)
            self.reservations.append(make_reservation(
                str(n), code(n), arrival=arrival, departure=arrival + timedelta(days=4)))
            self.threads[str(n)] = [Message(
                backend="fake", id=f"m{n}", reservation_id=str(n), sender=Sender.guest,
                sent_at=datetime.combine(arrival, datetime.min.time(), tzinfo=UTC),
                body="my ID",
                attachments=[Attachment(backend="fake", message_id=f"m{n}",
                                        url=f"https://files.example.invalid/m{n}")])]
            self.blobs[(f"m{n}", 0)] = picture(n)

    def list_messages(self, reservation_id: str) -> list[Message]:
        self.readings.append(reservation_id)
        what = f"GET /reservations/{reservation_id}/messages"
        if reservation_id in self.gone:
            raise BackendError(f"fake API error: HTTP 404 on {what} (Ada Example not found)")
        if reservation_id in self.down:
            raise BackendError(f"fake API error: HTTP 500 on {what}")
        if reservation_id in self.too_soon:
            raise BackendError("fake takes no more requests of this kind for the moment "
                               f"(HTTP 429 on {what}): try again in a minute")
        return super().list_messages(reservation_id)


def earlier(store: Store, backend: Platform, *, text: bool = True) -> None:
    """Store every conversation the way an earlier version left the older ones: the text,
    with nothing on record about what it announces or about the reading. With `text`
    off only the reservations are known: conversations never read."""
    store.upsert_reservations(backend.reservations)
    for reservation in backend.reservations if text else []:
        store.upsert_messages(reservation, backend.threads[reservation.backend_id],
                              attachments=False)
    store._db.execute("DELETE FROM attachments")
    store._db.execute("DELETE FROM thread_readings")
    store._db.commit()


TODAY = date(2027, 3, 1)


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


def past(backend: Platform, store: Store, vault: Vault) -> documents.DocSync:
    backend.readings.clear()
    return documents.sync_documents(backend, store, vault, past=True)


# ------------------------------------------------------------------- the service


def test_a_conversation_refused_twice_is_put_aside_and_not_asked_for_again(
    store, vault
) -> None:
    assert MAX_REFUSALS == 2
    backend = Platform(4, TODAY)
    earlier(store, backend)
    backend.gone = {"3"}

    first = past(backend, store, vault)
    assert backend.readings == ["4", "3", "2", "1"]
    assert (first.earlier_read, first.earlier_left, first.stored) == (3, 1, 3)
    assert first.earlier_failed == [code(3)] and first.earlier_refused == {}, \
        "once is not yet for good: it is tried again"

    second = past(backend, store, vault)
    assert backend.readings == ["3"]
    assert second.earlier_refused == {code(3): "HTTP 404"}
    assert (second.earlier_read, second.earlier_left, second.earlier_failed) == (0, 0, []), \
        "it is no longer among the ones still to be read"
    assert store.unchecked_threads("fake") == []
    assert store.refused_threads("fake") == {code(3): "HTTP 404"}

    third = past(backend, store, vault)
    assert backend.readings == [], "what is put aside costs no request"
    assert (third.earlier_left, third.earlier_failed, third.earlier_refused) == (0, [], {})
    assert store.refused_threads("fake") == {code(3): "HTTP 404"}, "it stays named"


def test_the_platforms_own_words_are_not_kept_with_the_answer(store, vault) -> None:
    backend = Platform(1, TODAY)
    earlier(store, backend)
    backend.gone = {"1"}
    past(backend, store, vault)
    past(backend, store, vault)
    kept = store._db.execute("SELECT refused_with FROM thread_readings").fetchall()
    assert [row["refused_with"] for row in kept] == ["HTTP 404"]


def test_refusals_do_not_end_a_run_the_way_a_platform_that_is_down_does(store, vault) -> None:
    backend = Platform(6, TODAY)
    earlier(store, backend)
    backend.gone = {"6", "5", "4", "3", "2"}
    result = past(backend, store, vault)
    assert backend.readings == ["6", "5", "4", "3", "2", "1"], \
        "each refusal is an answer about that one conversation: the reading goes on"
    assert (result.earlier_read, result.stored) == (1, 1)

    result = past(backend, store, vault)
    assert sorted(backend.readings) == ["2", "3", "4", "5", "6"]
    assert sorted(result.earlier_refused) == [code(n) for n in (2, 3, 4, 5, 6)]
    assert result.earlier_left == 0, "two runs, and the reading has come to an end"


def test_a_platform_that_does_not_answer_is_never_taken_for_a_refusal(store, vault) -> None:
    backend = Platform(2, TODAY)
    earlier(store, backend)
    backend.down = {"2"}
    for _ in range(5):
        result = past(backend, store, vault)
        assert result.earlier_refused == {} and code(2) in result.earlier_failed
    assert store.unchecked_threads("fake") == [code(2)], "it is still to be read"
    assert store.refused_threads("fake") == {}

    backend.down.clear()
    result = past(backend, store, vault)
    assert (result.earlier_read, result.earlier_left, result.stored) == (1, 0, 1)


def test_the_limit_of_readings_a_minute_is_no_refusal_and_does_not_end_the_run(
    store, vault
) -> None:
    backend = Platform(6, TODAY)
    earlier(store, backend)
    backend.too_soon = {"6", "5", "4"}
    first = past(backend, store, vault)
    assert backend.readings == ["6", "5", "4", "3", "2", "1"], \
        "three in a row that ask to wait do not end the run"
    assert (first.earlier_read, first.earlier_refused) == (3, {})
    for _ in range(2):
        result = past(backend, store, vault)
        assert result.earlier_refused == {}
    assert sorted(backend.readings) == ["4", "5", "6"], "the first run read the other three"
    assert store.refused_threads("fake") == {}
    assert sorted(store.unchecked_threads("fake")) == [code(4), code(5), code(6)]


def test_one_refusal_followed_by_an_answer_starts_the_count_again(store, vault) -> None:
    backend = Platform(1, TODAY)
    earlier(store, backend)
    backend.gone = {"1"}
    past(backend, store, vault)
    backend.gone.clear()
    assert past(backend, store, vault).earlier_read == 1
    counted = store._db.execute("SELECT refusals, refused_with FROM thread_readings").fetchone()
    assert (counted["refusals"], counted["refused_with"]) == (0, None)


def test_asking_for_one_that_is_put_aside_lifts_it_when_the_platform_answers(
    store, vault
) -> None:
    backend = Platform(2, TODAY)
    earlier(store, backend)
    backend.gone = {"1"}
    past(backend, store, vault)
    past(backend, store, vault)
    assert store.refused_threads("fake") == {code(1): "HTTP 404"}
    reservation = store.find_reservation(code(1), "fake")

    with pytest.raises(BackendError, match="HTTP 404"):
        documents.fetch_thread(backend, store, vault, reservation)
    assert store.refused_threads("fake") == {code(1): "HTTP 404"}, "refused again: as it was"

    backend.gone.clear()
    result = documents.fetch_thread(backend, store, vault, reservation)
    assert result.stored == 1
    assert store.refused_threads("fake") == {} and store.unchecked_threads("fake") == []


def test_a_stay_never_read_that_the_platform_refuses_leaves_the_hint_after_two_syncs(
    store, vault
) -> None:
    backend = Platform(2, TODAY)
    earlier(store, backend, text=False)
    backend.gone = {"1"}
    never = [r.key for r in documents.never_read(store, "fake", TODAY)]
    assert never == [code(1), code(2)]

    for expected in ([code(1)], []):
        read = messages.sync_messages(backend, store, today=TODAY, days=500)
        assert read.threads == 1 and read.failed == ["1"]
        assert [r.key for r in documents.never_read(store, "fake", TODAY)] == expected
    assert store.refused_threads("fake") == {code(1): "HTTP 404"}

    # A sync that reaches it and gets an answer lifts it.
    backend.gone.clear()
    messages.sync_messages(backend, store, today=TODAY, days=500)
    assert store.refused_threads("fake") == {}
    assert documents.never_read(store, "fake", TODAY) == []


def test_a_database_made_before_the_count_existed_gets_it(tmp_path) -> None:
    path = tmp_path / "r.db"
    first = Store(path)
    first._db.execute("ALTER TABLE thread_readings DROP COLUMN refusals")
    first._db.execute("ALTER TABLE thread_readings DROP COLUMN refused_with")
    first._db.execute("INSERT INTO thread_readings (backend, res_key, failed_at) "
                      "VALUES ('fake', 'HMSYNTH001', '2027-01-01T00:00:00+00:00')")
    first._db.commit()
    first.close()
    again = Store(path)
    again.note_reading_failed("fake", "HMSYNTH001", refused="HTTP 404")
    row = again._db.execute("SELECT refusals, refused_with FROM thread_readings").fetchone()
    assert (row["refusals"], row["refused_with"]) == (1, "HTTP 404")
    again.close()


# -------------------------------------------------------------- the command line


def run(*args: str):
    return runner.invoke(cli.app, list(args))


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """A data folder with four earlier conversations kept as text; the platform refuses
    the conversation of stay 3."""
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "400")
    platform = Platform(4, load_config().today())
    platform.gone = {"3"}
    store = Store(load_config().db_path)
    earlier(store, platform)
    store.close()
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: platform)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    return platform


def flat(text: str) -> str:
    return " ".join(text.split())


ASIDE = ("1 conversation(s) are put aside: the platform refused it 2 times (HMSYNTH003: "
         "HTTP 404), so whatever pictures they hold cannot be fetched from it. They are no "
         "longer counted among the ones still to be read. `rentalkit docs sync --reservation "
         "<code>` asks for one again; a picture saved from the booking platform is filed "
         "with `rentalkit docs add <code> <files>`.")


def test_the_command_for_earlier_stays_comes_to_an_end_and_names_what_it_put_aside(
    folder,
) -> None:
    first = run("docs", "sync", "--past")
    assert first.exit_code == 0, first.output
    said = flat(first.output)
    assert "Read 3 earlier conversation(s) again to find their attachments." in said
    assert ("1 earlier conversation(s) could not be read this time: HMSYNTH003. They are "
            "tried again after the others have been read; `rentalkit docs sync --reservation "
            "<code>` reads one of them and says what the platform answers.") in said
    assert "next run" not in said, "they come last, which need not be at the next run"
    assert "put aside" not in said

    second = run("docs", "sync", "--past")
    assert second.exit_code == 0, second.output
    said = flat(second.output)
    assert ASIDE in said
    assert "run `rentalkit docs sync --past` again" not in said, "the reading has ended"
    assert "could not be read this time" not in said
    assert "Ada" not in said and "not found" not in said, "never the platform's own words"

    folder.readings.clear()
    third = run("docs", "sync", "--past")
    assert third.exit_code == 0 and folder.readings == []
    assert ASIDE in flat(third.output), "named at every run, not only by the one that put it aside"
    assert "docs sync --past` again" not in third.output

    check = flat(run("docs", "check").output)
    assert ASIDE in check
    assert "have no reading on record" not in check
    one = flat(run("docs", "check", "--reservation", "HMSYNTH003").output)
    assert ("The conversation of HMSYNTH003 is put aside: the platform refused it 2 times "
            "(HTTP 404). `rentalkit docs sync --reservation HMSYNTH003` asks for it again; a "
            "picture saved from the booking platform is filed with `rentalkit docs add "
            "HMSYNTH003 <files>`.") in one


def test_the_command_for_earlier_stays_names_a_conversation_another_command_put_aside(
    folder,
) -> None:
    """A stay whose conversation was never read is not read by `docs sync --past` at all:
    `messages sync --days N` is, and that is where it is refused twice. The command for
    the pictures of earlier stays must still say that one of them is out of reach."""
    store = Store(load_config().db_path)
    store._db.execute("DELETE FROM messages WHERE res_key = 'HMSYNTH003'")
    store._db.commit()
    store.close()
    first = flat(run("messages", "sync", "--days", "400").output)
    assert "put aside" not in first
    assert ("1 conversation(s) could not be read: HTTP 404 (reservation HMSYNTH003). Nothing "
            "is lost: run the command again. `rentalkit docs check` names the stays whose "
            "conversation was never read.") in first
    assert "next scheduled sync" not in first, "the scheduled sync does not reach these days"

    second = flat(run("messages", "sync", "--days", "400").output)
    assert ASIDE in second, "said by the run that put it aside"
    assert "could not be read" not in second and "run the command again" not in second

    said = flat(run("docs", "sync", "--past").output)
    assert ASIDE in said
    assert "their conversations were never read" not in said


def test_asking_for_that_one_says_what_the_platform_answers_and_works_once_it_does(
    folder,
) -> None:
    run("docs", "sync", "--past")
    run("docs", "sync", "--past")
    refused = run("docs", "sync", "--reservation", "HMSYNTH003")
    assert refused.exit_code == 1 and "HTTP 404" in refused.output

    folder.gone.clear()
    fetched = run("docs", "sync", "--reservation", "HMSYNTH003")
    assert fetched.exit_code == 0, fetched.output
    assert "Documents: 1 stored" in fetched.output
    assert "put aside" not in run("docs", "check").output


# ------------------------------------------------------------------ the web pages


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = Platform(3, config.today())
    backend.gone = {"2"}
    state = WebState(config, secrets, backend)
    store = state.open_store()
    earlier(store, backend)
    store.close()
    client = TestClient(create_app(state), follow_redirects=False)

    def csrf(page: str) -> str:
        return re.search(r'name="csrf" value="([^"]+)"', client.get(page).text).group(1)

    client.post("/login", data={"csrf": csrf("/login"), "password": PASSWORD})
    return client, backend, csrf("/")


def page(client: TestClient, path: str) -> str:
    return flat(re.sub(r"<[^>]+>", " ", client.get(path).text))


def test_the_documents_page_stops_offering_what_the_platform_refuses_and_names_it(
    site,
) -> None:
    client, backend, csrf = site
    assert "3 stored conversation(s) have no reading on record" in page(client, "/documents")

    assert client.post("/documents/past", data={"csrf": csrf}).status_code == 303
    listing = page(client, "/documents")
    assert "Read 2 earlier conversation(s) again to find their attachments." in listing
    assert "1 could not be read this time (HMSYNTH002)" in listing
    assert "1 stored conversation(s) have no reading on record" in listing

    assert client.post("/documents/past", data={"csrf": csrf}).status_code == 303
    listing = page(client, "/documents")
    assert ("1 conversation(s) are put aside, because fake refused them again (HMSYNTH002): "
            "this page names them.") in listing
    assert "have no reading on record" not in listing, "the note and its button are gone"
    assert ("1 conversation(s) are put aside: fake refused it 2 times, so whatever pictures "
            "they hold cannot be fetched from it: HMSYNTH002 (HTTP 404).") in listing
    assert 'href="/messages/HMSYNTH002"' in client.get("/documents").text
    assert "Ada" not in listing and "not found" not in listing


def test_the_button_of_a_conversation_that_is_refused_answers_with_a_notice_not_an_error_page(
    site,
) -> None:
    client, backend, csrf = site
    pressed = client.post("/messages/HMSYNTH002/attachments", data={"csrf": csrf})
    assert pressed.status_code == 303 and pressed.headers["location"] == "/messages/HMSYNTH002"
    said = page(client, "/messages/HMSYNTH002")
    assert ("The conversation could not be read from fake (HTTP 404). Nothing was changed. "
            "Press the button again later; if the booking platform shows pictures there, "
            "save them from it and add them on the guest page.") in said
    assert "not found" not in said, "the status, never the platform's words"

    backend.gone.clear()
    backend.too_soon = {"2"}
    client.post("/messages/HMSYNTH002/attachments", data={"csrf": csrf})
    assert ("fake allows two readings of a conversation a minute, and this one was read just "
            "before: press the button again in a minute.") in page(client, "/messages/HMSYNTH002")

    backend.too_soon.clear()
    client.post("/messages/HMSYNTH002/attachments", data={"csrf": csrf})
    assert "1 attachment(s) stored" in page(client, "/messages/HMSYNTH002")


def test_a_file_left_out_for_its_size_is_listed_on_the_documents_page_and_a_video_is_not(
    site, monkeypatch
) -> None:
    client, backend, csrf = site
    backend.gone.clear()
    video = backend.threads["1"][0].attachments[0]
    backend.threads["1"][0].attachments[0] = video.model_copy(update={"mime_type": "video/mp4"})
    fetch = backend.fetch_attachment

    def too_large_for_stay_3(attachment: Attachment) -> bytes:
        if attachment.message_id == "m3":
            raise AttachmentTooLargeError("the file is larger than the 50 MB that are "
                                          "downloaded")
        return fetch(attachment)

    monkeypatch.setattr(backend, "fetch_attachment", too_large_for_stay_3)
    assert "left out for their size" not in page(client, "/documents")
    assert client.post("/documents/past", data={"csrf": csrf}).status_code == 303
    listing = page(client, "/documents")
    assert ("1 attachment(s) were left out for their size: HMSYNTH003 (the file is larger "
            "than the 50 MB that are downloaded). If one of them is a document you need, save "
            "it from the booking platform and add it on the guest page of the stay.") in listing
    assert "HMSYNTH001 (" not in listing, "a video is left out for its kind, and not listed"


def test_the_documents_page_says_how_large_a_file_added_by_hand_may_be(
    site, monkeypatch
) -> None:
    """A file left out for being over 50 MB is sent to the upload, which takes 25 MB:
    the page must say so before the owner saves the file and is refused."""
    client, backend, csrf = site
    backend.gone.clear()

    def too_large(attachment: Attachment) -> bytes:
        raise AttachmentTooLargeError("the file is larger than the 50 MB that are downloaded")

    monkeypatch.setattr(backend, "fetch_attachment", too_large)
    assert client.post("/documents/past", data={"csrf": csrf}).status_code == 303
    assert documents.MAX_UPLOAD_BYTES == 25_000_000
    assert ("add it on the guest page of the stay. A file added by hand can be up to 25 MB: "
            "make a larger one smaller first.") in page(client, "/documents")
