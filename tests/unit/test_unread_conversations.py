"""Conversations that could not be read, in the places the other tests leave open: which
error line of a run is the one kept for the Overview when something else stopped that
run, and what `rentalkit kb build --history` says and does when the platform does not
answer."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import load_config
from rentalkit.errors import AuthError, BackendError
from rentalkit.models import Attachment, Message, Reservation, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan
from rentalkit.services.documents import Vault
from rentalkit.services.sync import LAST_ERROR_KEY, sync_all
from tests.fakes import PNG, FakeBackend, make_reservation

# What a platform may put into its answer: it must never reach what a command prints.
PLATFORM_WORDS = "Example Muller wrote: the code is 4711"
REJECTED = ("fake rejected the credentials (HTTP 401) on GET /reservations/3/messages. "
            "Check `rentalkit auth status`.")
MENDS_ITSELF = "Nothing is lost: the next run"


def booked(count: int, today: date) -> list[Reservation]:
    """Bookings 1 to `count`, arriving one after the other from tomorrow on."""
    return [make_reservation(str(n), f"HMSYNTH{n:03}", arrival=today + timedelta(days=n),
                             departure=today + timedelta(days=n + 2))
            for n in range(1, count + 1)]


def with_a_picture(reservation_id: str) -> list[Message]:
    name = f"m{reservation_id}"
    return [Message(backend="fake", id=name, reservation_id=reservation_id, sender=Sender.guest,
                    sent_at=datetime(2027, 3, 1, 9, 0, tzinfo=UTC), body="Hello",
                    attachments=[Attachment(backend="fake", message_id=name, inline_data=PNG)])]


def server_error(reservation_id: str, status: int = 500) -> BackendError:
    return BackendError(f"fake API error: HTTP {status} on GET /reservations/{reservation_id}"
                        f"/messages ({PLATFORM_WORDS})")


def failing(backend: FakeBackend, errors: dict[str, Exception]) -> list[str]:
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


# ------------------------------------------------- the line kept for the Overview


@pytest.fixture
def vault(config, secrets) -> Vault:
    return Vault(config.docs_dir, secrets)


def test_of_several_error_lines_the_one_kept_is_what_stopped_the_run(
        store, vault, config) -> None:
    """A conversation failed, then the token was rejected: the Overview has room for one
    line, and it must be the one the owner has to act on, which the report puts first."""
    backend = FakeBackend()
    backend.reservations = booked(4, config.today())
    failing(backend, {"2": server_error("2"), "3": AuthError(REJECTED)})
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert len(report.errors) == 2 and "could not be read" in report.errors[1]
    assert store.get_meta(LAST_ERROR_KEY, "fake") == REJECTED


def test_an_unexpected_error_is_kept_before_a_conversation_that_failed(
        store, vault, config) -> None:
    """Run after run a conversation answers 500 and the next one cannot be handled at
    all. The line kept must not be the one that says the next run mends it."""
    backend = FakeBackend()
    backend.reservations = booked(4, config.today())
    failing(backend, {"2": server_error("2"), "3": KeyError(PLATFORM_WORDS)})
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.errors[0].startswith("unexpected error (KeyError); run the step by itself")
    assert "HTTP 500 (reservation HMSYNTH002)" in report.errors[1] and len(report.errors) == 2
    kept = store.get_meta(LAST_ERROR_KEY, "fake")
    assert kept == report.errors[0] and MENDS_ITSELF not in kept
    assert PLATFORM_WORDS not in " ".join(report.errors)


def test_a_rejected_token_is_kept_before_a_list_that_failed_earlier_in_the_run(
        store, vault, config) -> None:
    """The list of reservations fails on the platform's side, the list the conversations
    are chosen from is refused the token: only the second one has to be acted on."""
    backend = FakeBackend()
    backend.reservations = booked(2, config.today())
    answers = iter([BackendError("fake API error: HTTP 500 on GET /reservations"),
                    AuthError(REJECTED)])

    def unlisted(start: date, end: date, **options: object) -> list[Reservation]:
        raise next(answers)

    backend.list_reservations = unlisted  # type: ignore[method-assign]
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.errors == [REJECTED, "reservations: fake API error: HTTP 500 on GET "
                                       "/reservations. Nothing is lost: the next run retries."]
    assert store.get_meta(LAST_ERROR_KEY, "fake") == REJECTED


# ---------------------------------------------------------- rentalkit kb build


@pytest.fixture
def commands(tmp_path, monkeypatch):
    """A config file in a temp folder and a fake backend behind the commands."""
    path = tmp_path / "config.toml"
    path.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(path))
    monkeypatch.setenv("COLUMNS", "200")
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


def test_kb_build_says_which_conversations_it_could_not_read_and_why(commands) -> None:
    backend, run = commands
    failing(backend, {"2": server_error("2", 503)})
    code, text = run("kb", "build", "--history", "365")
    assert code == 0 and "Fetched 2 thread(s)" in text
    assert "1 conversation(s) could not be read: HTTP 503 (reservation HMSYNTH002)." in text
    assert "run the command again" in text
    assert PLATFORM_WORDS not in text


def test_kb_build_does_not_ask_a_platform_again_that_does_not_answer(commands) -> None:
    """The reading of the history has just given up: the download step that follows it
    must not ask for the conversation of a waiting picture, minutes of waiting each."""
    backend, run = commands
    backend.threads["3"] = with_a_picture("3")
    fetch = backend.fetch_attachment

    def broken(attachment: Attachment) -> bytes:
        raise BackendError("fake API error: HTTP 500 on GET /files")

    backend.fetch_attachment = broken  # type: ignore[method-assign]
    code, text = run("kb", "build", "--history", "365")
    assert code == 0 and "1 failed (will retry)" in text  # the picture waits
    backend.fetch_attachment = fetch  # type: ignore[method-assign]

    down = {str(n): server_error(str(n), 503) for n in range(1, 4)}
    asked = failing(backend, down)
    code, text = run("kb", "build", "--history", "365")
    assert asked == ["1", "2", "3"], "the conversation of the picture is not asked for again"
    assert ("3 conversation(s) could not be read: HTTP 503 (reservations HMSYNTH001, "
            "HMSYNTH002, HMSYNTH003).") in text
    assert "1 attachment(s) wait for the next run" in text

    down.clear()
    assert "Documents: 1 stored" in run("kb", "build", "--history", "365")[1]
