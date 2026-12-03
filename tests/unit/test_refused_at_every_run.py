"""A conversation the platform refuses at every run does not make every run an error.

A stay inside the synced days whose conversation answers HTTP 404 for good would
otherwise end every scheduled run with exit status 1 and "The last sync had an error",
with a line that promises "the next run reads them again". The first refusal is an error
that says the conversation is asked for again. From the second in a row on it is a note:
the run is a good one, the conversation is named with the platform's answer, and nothing
is promised. A conversation that got no answer keeps its own error line next to it.
"""

from __future__ import annotations

import dataclasses
import html
import logging
import re
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.errors import AuthError, BackendError
from rentalkit.models import Attachment, Message, Reservation, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan
from rentalkit.services.documents import Vault
from rentalkit.services.sync import LAST_ERROR_KEY, LAST_SYNC_KEY, sync_all
from rentalkit.store import MAX_REFUSALS, Store
from rentalkit.web import WebState, create_app, set_password
from rentalkit.web import app as web_app
from tests.fakes import FakeBackend, make_reservation

# What a platform may put into its answer: it must never reach a log or a report.
PLATFORM_WORDS = "No conversation for Example Muller"
FIRST = ("messages: 1 conversation(s) were refused by fake. The next run asks for them "
         "again. HTTP 404 (reservation HMSYNTH002)")
NOTE = ("1 conversation(s) cannot be read: fake refuses it at every run (HMSYNTH002: HTTP "
        "404). It is still asked for at each run. `rentalkit docs sync --reservation <code>` "
        "shows the answer for one.")


def booked(count: int, today: date) -> list[Reservation]:
    """Bookings 1 to `count`, arriving one after the other from tomorrow on."""
    return [make_reservation(str(n), f"HMSYNTH{n:03}", arrival=today + timedelta(days=n),
                             departure=today + timedelta(days=n + 2))
            for n in range(1, count + 1)]


def hello(reservation_id: str) -> list[Message]:
    return [Message(backend="fake", id=f"m{reservation_id}", reservation_id=reservation_id,
                    sender=Sender.guest, sent_at=datetime(2027, 3, 1, 9, 0, tzinfo=UTC),
                    body="Hello")]


def answer(reservation_id: str, status: int) -> BackendError:
    return BackendError(f"fake API error: HTTP {status} on GET /reservations/{reservation_id}"
                        f"/messages ({PLATFORM_WORDS})")


def answering(backend: FakeBackend, errors: dict[str, Exception]) -> list[str]:
    """Make the reading of these conversations fail; returns the list of those asked for."""
    asked: list[str] = []
    listing = backend.list_messages

    def reading(reservation_id: str) -> list[Message]:
        asked.append(reservation_id)
        if reservation_id in errors:
            raise errors[reservation_id]
        return listing(reservation_id)

    backend.list_messages = reading  # type: ignore[method-assign]
    return asked


def nothing_to_read(data: bytes, ext: str) -> list:
    return []


@pytest.fixture
def vault(config, secrets) -> Vault:
    return Vault(config.docs_dir, secrets)


@pytest.fixture
def backend(config) -> FakeBackend:
    fake = FakeBackend()
    fake.reservations = booked(3, config.today())
    for reservation in fake.reservations:
        fake.threads[reservation.backend_id] = hello(reservation.backend_id)
    return fake


# ------------------------------------------------------------------- the service


def test_a_conversation_refused_at_every_run_is_a_note_and_the_run_is_a_good_one(
        store, vault, config, backend) -> None:
    assert MAX_REFUSALS == 2
    refused = {"2": answer("2", 404)}
    asked = answering(backend, refused)

    first = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert first.errors == [FIRST] and first.notes == [], "once is not yet for good"
    assert " error reservations=3 threads=2 " in store.get_meta(LAST_SYNC_KEY, "fake")

    for _ in range(3):
        asked.clear()
        run = sync_all(backend, store, vault, config, reader=nothing_to_read)
        assert run.ok and run.errors == [] and run.notes == [NOTE]
        assert asked == ["1", "2", "3"], "it is still asked for"
        assert " ok reservations=3 threads=2 " in store.get_meta(LAST_SYNC_KEY, "fake")
        assert store.get_meta(LAST_ERROR_KEY, "fake") == ""
    assert PLATFORM_WORDS not in FIRST + NOTE

    refused.clear()  # the platform hands the conversation out again
    mended = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert mended.ok and mended.notes == [] and mended.threads == 3

    refused["2"] = answer("2", 404)
    again = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert again.errors == [FIRST], "a reading in between starts the count again"


def test_a_conversation_that_alone_answers_403_is_a_note_from_the_second_run_on(
        store, vault, config, backend) -> None:
    """The platform lets the token read every conversation but this one: that is its
    answer about the conversation, not about the token."""
    answering(backend, {"2": AuthError(
        "fake accepts the credentials but does not let them do this (HTTP 403 on GET "
        f"/reservations/2/messages ({PLATFORM_WORDS})). Create credentials that may read "
        "this and store them with `rentalkit auth setup`.")})
    first = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert first.errors == [FIRST.replace("404", "403")] and first.threads == 2
    second = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert second.ok and second.notes == [NOTE.replace("404", "403")]


def test_a_refused_conversation_does_not_cover_one_that_got_no_answer(
        store, vault, config, backend) -> None:
    """Only the refusal is settled. A conversation the platform did not answer for is
    still an error, with the sentence that is true for it."""
    errors = {"2": answer("2", 404)}
    answering(backend, errors)
    sync_all(backend, store, vault, config, reader=nothing_to_read)
    errors["3"] = answer("3", 502)
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.errors == [
        "messages: 1 conversation(s) could not be read. Nothing is lost: the next run reads "
        "them again. HTTP 502 (reservation HMSYNTH003)"]
    assert report.notes == [NOTE]
    assert store.get_meta(LAST_ERROR_KEY, "fake") == report.errors[0]


def test_nothing_is_promised_for_a_conversation_the_platform_refused(
        store, vault, config, backend) -> None:
    """"Nothing is lost: the next run reads them again" was said of a conversation that
    answers 404 at every run. It is said only of the ones that got no answer."""
    answering(backend, {"1": answer("1", 404), "3": answer("3", 503)})
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.errors == [
        "messages: 1 conversation(s) could not be read. Nothing is lost: the next run reads "
        "them again. HTTP 503 (reservation HMSYNTH003)",
        "messages: 1 conversation(s) were refused by fake. The next run asks for them again. "
        "HTTP 404 (reservation HMSYNTH001)"]


def test_many_refused_conversations_are_one_note_that_names_a_few(store, vault, config) -> None:
    backend = FakeBackend()
    backend.reservations = booked(13, config.today())  # the thirteenth is handed out
    answering(backend, {str(n): answer(str(n), 410) for n in range(1, 13)})
    sync_all(backend, store, vault, config, reader=nothing_to_read)
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    named = ", ".join(f"HMSYNTH{n:03}: HTTP 410" for n in range(1, 11))
    assert report.ok and report.threads == 1 and report.notes == [
        f"12 conversation(s) cannot be read: fake refuses each of them at every run ({named} "
        "and 2 more). They are still asked for at each run. `rentalkit docs sync "
        "--reservation <code>` shows the answer for one."]


def test_a_run_that_is_handed_no_conversation_is_never_a_good_one(
        store, vault, config, backend) -> None:
    """The note stands for a conversation refused by itself, and only a conversation the
    same run was handed shows that. When every one is refused, the place that hands them
    out may be down or changed: that must stay an error for as long as it lasts, or the
    exit status and the Overview stop saying that no guest message is read."""
    refused = {str(n): answer(str(n), 404) for n in (1, 2, 3)}
    answering(backend, refused)
    line = ("messages: 3 conversation(s) were refused by fake. The next run asks for them "
            "again. HTTP 404 (reservations HMSYNTH001, HMSYNTH002, HMSYNTH003)")
    for _ in range(4):
        report = sync_all(backend, store, vault, config, reader=nothing_to_read)
        assert not report.ok and report.errors == [line] and report.threads == 0
        assert report.notes == [] and report.refused == ""
        assert " error reservations=3 threads=0 " in store.get_meta(LAST_SYNC_KEY, "fake")
        assert store.get_meta(LAST_ERROR_KEY, "fake") == line

    del refused["1"]  # one is handed out again: the other two are refused by themselves
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.ok and report.threads == 1
    assert report.notes == [
        "2 conversation(s) cannot be read: fake refuses each of them at every run "
        "(HMSYNTH002: HTTP 404, HMSYNTH003: HTTP 404). They are still asked for at each run. "
        "`rentalkit docs sync --reservation <code>` shows the answer for one."]


def test_the_note_names_no_command_where_the_backend_hands_out_no_pictures(
        store, vault, config) -> None:
    backend = FakeBackend(attachments=False)
    backend.reservations = booked(2, config.today())
    answering(backend, {"2": answer("2", 404)})
    sync_all(backend, store, vault, config, reader=nothing_to_read)
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    (note,) = [note for note in report.notes if "cannot be read" in note]
    assert note.endswith("It is still asked for at each run.") and "docs sync" not in note


def test_after_rejected_credentials_no_line_says_that_the_next_run_reads_them(
        store, vault, config) -> None:
    """The next run reads nothing until there are new credentials: the line for the
    conversations that failed before the stop must not say otherwise."""
    rejected = ("fake rejected the credentials (HTTP 401) on GET /reservations/4/messages. "
                "Check `rentalkit auth status`.")
    backend = FakeBackend()
    backend.reservations = booked(5, config.today())
    answering(backend, {"2": answer("2", 502), "3": answer("3", 404),
                        "4": AuthError(rejected)})
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.errors == [
        rejected,
        "messages: 1 conversation(s) could not be read. HTTP 502 (reservation HMSYNTH002)",
        "messages: 1 conversation(s) were refused by fake. HTTP 404 (reservation HMSYNTH003)"]


# -------------------------------------------------------------- the command line


@pytest.fixture
def commands(tmp_path, monkeypatch):
    """A config file in a temp folder and a fake backend behind the commands."""
    path = tmp_path / "config.toml"
    path.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(path))
    monkeypatch.setenv("COLUMNS", "400")
    backend = FakeBackend()
    backend.reservations = booked(3, load_config().today())
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    runner = CliRunner()

    def run(*args: str) -> tuple[int, str]:
        result = runner.invoke(cli.app, list(args))
        return result.exit_code, " ".join(result.output.split())

    return backend, run


def test_the_scheduled_job_ends_well_once_a_conversation_is_refused_at_every_run(
        commands) -> None:
    backend, run = commands
    answering(backend, {"2": answer("2", 404)})
    code, text = run("sync", "--all")
    assert code == 1 and f"error: {FIRST}" in text
    for _ in range(2):
        code, text = run("sync", "--all")
        assert code == 0, text
        assert f"note: {NOTE}" in text and "error:" not in text
        assert "next run reads" not in text and PLATFORM_WORDS not in text
    code, text = run("docs", "check")
    assert code == 0 and "Last sync: " in text and " ok reservations=3 " in text


def test_the_scheduled_job_keeps_failing_while_every_conversation_is_refused(
        commands) -> None:
    backend, run = commands
    answering(backend, {str(n): answer(str(n), 404) for n in (1, 2, 3)})
    for _ in range(3):
        code, text = run("sync", "--all")
        assert code == 1, text
        assert "error: messages: 3 conversation(s) were refused by fake." in text
        assert "note: 3 conversation(s) cannot be read" not in text
    code, text = run("docs", "check")
    assert code == 0 and " error reservations=3 threads=0 " in text


@pytest.mark.parametrize("command", [("messages", "sync"), ("kb", "build", "--history", "90")])
def test_a_command_that_reads_and_then_downloads_counts_one_refusal_once(
        commands, command) -> None:
    """The conversation is stored with a picture that waits and has no reading on record
    (as a version before the readings were recorded left it). The command is refused it,
    and asks again for the picture's sake: one refusal, so it is not put aside yet."""
    backend, run = commands
    picture = Attachment(backend="fake", message_id="m2", url="https://files.example.invalid/m2")
    for reservation in backend.reservations:
        backend.threads[reservation.backend_id] = hello(reservation.backend_id)
    backend.threads["2"][0].attachments.append(picture)
    store = Store(load_config().db_path)
    store.upsert_reservations(backend.reservations)
    store.upsert_messages(backend.reservations[1], backend.threads["2"], attachments=True)
    store._db.execute("DELETE FROM thread_readings")
    store._db.commit()
    asked = answering(backend, {"2": answer("2", 404)})
    code, text = run(*command)
    assert code == 0, text
    assert asked == ["1", "2", "3", "2"], "the second request is for the picture"
    assert store.refusals("fake") == {"HMSYNTH002": (1, "HTTP 404")}
    assert store.refused_threads("fake") == {}
    code, text = run("docs", "check")
    assert code == 0 and "put aside" not in text
    assert "1 stored conversation(s) have no reading on record" in text
    store.close()


def test_messages_sync_says_of_a_conversation_refused_again_that_asking_changes_nothing(
        commands) -> None:
    """Read before, so not put aside: the advice to run the command again would be wrong
    for it, and it is no longer given."""
    backend, run = commands
    assert run("messages", "sync")[0] == 0  # every conversation is read once
    answering(backend, {"2": answer("2", 404), "3": answer("3", 503)})
    code, text = run("messages", "sync")
    assert code == 0
    assert ("2 conversation(s) could not be read: HTTP 404 (reservation HMSYNTH002); HTTP 503 "
            "(reservation HMSYNTH003). Nothing is lost: run the command again. `rentalkit "
            "docs check` names the stays whose conversation was never read.") in text
    assert "next scheduled sync" not in text

    code, text = run("messages", "sync")
    assert code == 0
    assert ("1 conversation(s) could not be read: HTTP 503 (reservation HMSYNTH003). Nothing "
            "is lost: run the command again.") in text
    assert f"warning: {NOTE}" in text
    assert "put aside" not in text, "it was read before: its pictures are known"
    assert PLATFORM_WORDS not in text


def test_messages_sync_says_put_aside_only_where_the_backend_hands_out_pictures(
        commands) -> None:
    """A conversation never read here and refused twice. Where pictures are downloaded
    it is put aside, and the sentence names the commands for its pictures. Where the
    backend hands out none (Smoobu), that sentence would name a command that fails
    there and speak of pictures: the conversation is still asked for at every run, and
    the sentence that says so is the true one."""
    backend, run = commands
    for reservation in backend.reservations:
        backend.threads[reservation.backend_id] = hello(reservation.backend_id)
    answering(backend, {"2": answer("2", 404)})
    again = ("1 conversation(s) could not be read: HTTP 404 (reservation HMSYNTH002). "
             "Nothing is lost: run the command again.")
    code, text = run("messages", "sync")
    assert code == 0 and again in text

    code, text = run("messages", "sync")
    assert code == 0 and again not in text
    assert ("warning: 1 conversation(s) are put aside: the platform refused it 2 times "
            "(HMSYNTH002: HTTP 404), so whatever pictures they hold cannot be fetched from "
            "it. They are no longer counted among the ones still to be read. `rentalkit "
            "docs sync --reservation <code>` asks for one again;") in text

    backend._caps = dataclasses.replace(backend.capabilities(), attachments=False)
    code, text = run("messages", "sync")
    assert code == 0 and again not in text
    assert ("warning: 1 conversation(s) cannot be read: fake refuses it at every run "
            "(HMSYNTH002: HTTP 404). It is still asked for at each run. Documents skipped") \
        in text
    assert "put aside" not in text and "docs sync" not in text and "docs add" not in text
    code, text = run("docs", "sync", "--reservation", "HMSYNTH002")
    assert code == 1 and "not supported by fake" in text, "the command it must not name"


# ------------------------------------------------------------------ the web pages

PASSWORD = "correct horse battery"


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = FakeBackend()
    backend.reservations = booked(3, config.today())
    state = WebState(config, secrets, backend)
    client = TestClient(create_app(state), follow_redirects=False)

    def csrf(page: str) -> str:
        return re.search(r'name="csrf" value="([^"]+)"', client.get(page).text).group(1)

    client.post("/login", data={"csrf": csrf("/login"), "password": PASSWORD})
    return client, state, backend, csrf("/")


def overview(client: TestClient) -> str:
    return html.unescape(" ".join(client.get("/").text.split()))


def test_the_overview_says_ok_when_the_only_trouble_is_a_conversation_refused_at_every_run(
        web) -> None:
    client, state, backend, csrf = web
    answering(backend, {"2": answer("2", 404)})
    assert not state.run_sync().ok  # as the scheduler runs it
    assert f"The last sync had an error: {FIRST}" in overview(client)

    assert state.run_sync().ok
    page = overview(client)
    assert " ok reservations=3 " in page and "The last sync had an error" not in page

    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    page = overview(client)
    assert NOTE in page and "Sync had errors" not in page
    assert PLATFORM_WORDS not in page


def test_the_overview_keeps_the_error_while_every_conversation_is_refused(
        web, caplog) -> None:
    client, state, backend, _ = web
    assert state.run_sync().ok  # every conversation is handed out once
    answering(backend, {str(n): answer(str(n), 404) for n in (1, 2, 3)})
    line = ("messages: 3 conversation(s) were refused by fake. The next run asks for them "
            "again. HTTP 404 (reservations HMSYNTH001, HMSYNTH002, HMSYNTH003)")
    for _ in range(3):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="rentalkit.web"):
            report = state.run_sync()
            web_app.log_report(report)
        assert not report.ok
        page = overview(client)
        assert " error reservations=3 threads=0 " in page
        assert f"The last sync had an error: {line}" in page
        said = [(record.levelname, record.getMessage()) for record in caplog.records
                if record.name == "rentalkit.web"]
        assert said[0][0] == "ERROR" and said[0][1].startswith("scheduled sync FAILED ")
        assert PLATFORM_WORDS not in caplog.text + page


def test_the_log_of_the_web_scheduler_goes_on_naming_a_conversation_refused_at_every_run(
        web, caplog) -> None:
    """The run is a good one now, and that log holds no other note: without this line a
    conversation that left the error lines would be named nowhere in it."""
    _, state, backend, _ = web
    answering(backend, {"2": answer("2", 404)})
    state.run_sync()
    with caplog.at_level(logging.INFO, logger="rentalkit.web"):
        web_app.log_report(state.run_sync())
    said = [(record.levelname, record.getMessage()) for record in caplog.records
            if record.name == "rentalkit.web"]
    assert said[0][0] == "INFO" and said[0][1].startswith("scheduled sync ok reservations=3 ")
    assert said[1:] == [("WARNING", NOTE)]
    assert PLATFORM_WORDS not in caplog.text
