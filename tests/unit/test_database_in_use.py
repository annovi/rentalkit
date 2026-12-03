"""A database that another process is writing to ends a command with one line.

The scheduled sync and a command run by hand share one database file. A command that
found it locked for longer than SQLite waits ended with a traceback, and a page with a
server error. The wait is longer now, and when it still runs out one sentence says what
happened. Any other error of the database stays loud.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit import store as store_module
from rentalkit.config import Config, load_config
from rentalkit.models import Message, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import documents, idscan
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import FakeBackend, make_reservation

IN_USE = "the database is in use by another process. Try again in a moment."
PASSWORD = "correct horse battery"
runner = CliRunner()


def one_stay(today) -> FakeBackend:
    backend = FakeBackend()
    arrival = today + timedelta(days=10)
    backend.reservations = [make_reservation("1", "HMSYNTH001", arrival=arrival,
                                             departure=arrival + timedelta(days=4))]
    backend.threads["1"] = [Message(backend="fake", id="m1", reservation_id="1",
                                    sender=Sender.guest, body="hello",
                                    sent_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC))]
    return backend


@pytest.fixture
def held(monkeypatch):
    """Lets another connection hold the write lock of a database file, and makes the
    wait for it short."""
    monkeypatch.setattr(store_module, "LOCK_WAIT_SECONDS", 0.2)
    others: list[sqlite3.Connection] = []

    def hold(path) -> sqlite3.Connection:
        other = sqlite3.connect(str(path))
        other.execute("BEGIN IMMEDIATE")
        others.append(other)
        return other

    yield hold
    for other in others:
        other.rollback()
        other.close()


@pytest.fixture
def folder(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(path))
    monkeypatch.setenv("COLUMNS", "300")
    backend = one_stay(load_config().today())
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    Store(load_config().db_path).close()
    return load_config().db_path


def test_a_command_that_finds_the_database_in_use_says_so_in_one_line(folder, held) -> None:
    other = held(folder)
    result = runner.invoke(cli.app, ["messages", "sync"])
    assert result.exit_code == 1
    assert not isinstance(result.exception, sqlite3.OperationalError), "no traceback"
    assert " ".join(result.output.split()) == f"error: {IN_USE}"

    other.rollback()  # the other process is done
    result = runner.invoke(cli.app, ["messages", "sync"])
    assert result.exit_code == 0 and "Synced 1 thread(s)" in result.output


def test_any_other_error_of_the_database_is_not_taken_for_one_in_use(
        folder, monkeypatch) -> None:
    def broken(*args: object, **kwargs: object) -> documents.DocSync:
        raise sqlite3.OperationalError("no such table: attachments")

    monkeypatch.setattr(documents, "sync_documents", broken)
    result = runner.invoke(cli.app, ["docs", "sync"])
    assert isinstance(result.exception, sqlite3.OperationalError)
    assert "in use" not in result.output


def test_the_database_is_waited_for_longer_than_sqlite_does_by_itself(
        tmp_path, monkeypatch) -> None:
    """SQLite gives up after five seconds; one sync may hold the file for longer."""
    assert store_module.LOCK_WAIT_SECONDS >= 30
    asked: list[float] = []
    connect = sqlite3.connect

    def noted(*args: object, **kwargs: object) -> sqlite3.Connection:
        asked.append(kwargs.get("timeout"))  # type: ignore[arg-type]
        return connect(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(store_module.sqlite3, "connect", noted)
    Store(tmp_path / "r.db").close()
    assert asked == [store_module.LOCK_WAIT_SECONDS]


def test_a_page_that_finds_the_database_in_use_says_so_and_is_no_server_error(
        tmp_path, monkeypatch, held) -> None:
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    state = WebState(config, secrets, one_stay(config.today()))
    client = TestClient(create_app(state), follow_redirects=False)

    def csrf(page: str) -> str:
        return re.search(r'name="csrf" value="([^"]+)"', client.get(page).text).group(1)

    client.post("/login", data={"csrf": csrf("/login"), "password": PASSWORD})
    assert state.run_sync().ok
    token = csrf("/")
    held(config.db_path)
    answer = client.post("/messages/HMSYNTH001/read", data={"csrf": token})
    assert answer.status_code == 503
    assert "The database is in use by another process. Try again in a moment." in answer.text
    assert "Traceback" not in answer.text
    assert client.get("/").status_code == 200, "reading still works"
