"""Reading a stored document for guest data takes seconds. Inside a sync the reading gets
a limited time and goes on at the next run; asked for by hand it reads them all and says
how far it is.

No test waits: the clock is a made-up one that moves only when a document is read.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.secrets import MemorySecrets
from rentalkit.services import documents, idscan
from rentalkit.services import guests as guest_service
from rentalkit.services import sync as sync_service
from rentalkit.services.documents import Vault
from rentalkit.services.idscan import Identity
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import PNG, FakeBackend, make_reservation

runner = CliRunner()
PASSWORD = "correct horse battery"


class Reading:
    """A reader that finds nobody, and a clock that moves only while it reads."""

    def __init__(self, seconds_a_document: float) -> None:
        self.now = 5000.0
        self.cost = seconds_a_document
        self.read: list[bytes] = []

    def clock(self) -> float:
        return self.now

    def reader(self, data: bytes, ext: str) -> list[Identity]:
        self.now += self.cost
        self.read.append(data)
        return []


def picture(n: int) -> bytes:
    return PNG + f"-{n}".encode()


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


def file_pictures(store: Store, vault: Vault, stays: dict[str, date], order: list[str]) -> None:
    """One picture for each entry of `order` (a reservation code), stored in that order."""
    reservations = {code: make_reservation(code[-1], code, arrival=arrival,
                                           departure=arrival + timedelta(days=4))
                    for code, arrival in stays.items()}
    store.upsert_reservations(list(reservations.values()))
    for n, code in enumerate(order):
        documents.add_document(store, vault, reservations[code], picture(n))


STAYS = {"HMSYNTH001": date(2027, 1, 10), "HMSYNTH002": date(2027, 3, 10),
         "HMSYNTH003": date(2027, 2, 10)}
# Pictures 0 and 1 belong to the first stay, 2 to the second, 3 and 4 to the third.
ORDER = ["HMSYNTH001", "HMSYNTH001", "HMSYNTH002", "HMSYNTH003", "HMSYNTH003"]


def test_a_run_with_limited_time_reads_the_newest_stays_first_and_stops(store, vault) -> None:
    file_pictures(store, vault, STAYS, ORDER)
    reading = Reading(seconds_a_document=40)

    first = guest_service.scan_documents(store, vault, reading.reader, budget=100,
                                         clock=reading.clock)
    assert (first.documents, first.left, first.nothing_found) == (3, 2, 3)
    assert reading.read == [picture(2), picture(3), picture(4)], \
        "the stay that begins last first; within a stay, in the order the pictures came"
    assert guest_service.unread(store) == 2

    reading.read.clear()
    second = guest_service.scan_documents(store, vault, reading.reader, budget=100,
                                          clock=reading.clock)
    assert (second.documents, second.left) == (2, 0), "the next run goes on where it stopped"
    assert reading.read == [picture(0), picture(1)]
    assert guest_service.unread(store) == 0
    assert guest_service.scan_documents(store, vault, reading.reader, budget=100,
                                        clock=reading.clock).documents == 0


def test_every_run_reads_at_least_one_document(store, vault) -> None:
    """A reader slower than the whole time a run is given still gets through them all."""
    file_pictures(store, vault, STAYS, ORDER)
    reading = Reading(seconds_a_document=500)
    left = []
    for _ in range(5):
        result = guest_service.scan_documents(store, vault, reading.reader, budget=120,
                                              clock=reading.clock)
        assert result.documents == 1
        left.append(result.left)
    assert left == [4, 3, 2, 1, 0]


def test_asked_for_by_hand_everything_is_read_and_the_progress_is_told(store, vault) -> None:
    file_pictures(store, vault, STAYS, ORDER)
    reading = Reading(seconds_a_document=500)
    told: list[tuple[int, int]] = []

    result = guest_service.scan_documents(store, vault, reading.reader, clock=reading.clock,
                                          progress=lambda done, total: told.append((done, total)))
    assert (result.documents, result.left) == (5, 0), "no limit unless one is given"
    assert told == [(1, 5), (2, 5), (3, 5), (4, 5), (5, 5)]


def test_a_stay_that_is_asked_for_is_read_whole(store, vault) -> None:
    file_pictures(store, vault, STAYS, ORDER)
    reading = Reading(seconds_a_document=500)
    result = guest_service.scan_documents(store, vault, reading.reader, res_key="HMSYNTH001",
                                          clock=reading.clock)
    assert (result.documents, result.left) == (2, 0)
    assert reading.read == [picture(0), picture(1)]


def test_a_sync_that_brought_a_year_of_pictures_reads_them_over_several_runs(
    store, vault, config, monkeypatch
) -> None:
    """127 new pictures at 3.4 seconds each are over seven minutes of reading. One run
    spends two minutes on it, says how many are left, and the next run goes on."""
    arrival = config.today() + timedelta(days=20)
    stays = {f"HMSYNTH00{n}": arrival + timedelta(days=7 * n) for n in range(1, 6)}
    file_pictures(store, vault, stays, [f"HMSYNTH00{n % 5 + 1}" for n in range(127)])
    backend = FakeBackend()
    backend.reservations = [store.find_reservation(code) for code in stays]
    reading = Reading(seconds_a_document=3.4)
    monkeypatch.setattr(guest_service, "_clock", reading.clock)

    report = sync_service.sync_all(backend, store, vault, config, reader=reading.reader)
    assert report.ok and (report.documents_read, report.documents_unread) == (36, 91)
    assert reading.now - 5000.0 == pytest.approx(36 * 3.4), "two minutes, and the one it was at"
    assert report.notes == [
        "91 document(s) are still to be read for guest data: the next run goes on; "
        "`rentalkit guests scan` reads them all now"]
    assert "documents_read=36" in report.summary()

    runs = [sync_service.sync_all(backend, store, vault, config, reader=reading.reader)
            for _ in range(3)]
    assert [(run.documents_read, run.documents_unread) for run in runs] == [
        (36, 55), (36, 19), (19, 0)]
    assert runs[-1].notes == [] and all(run.ok for run in runs)
    assert len(reading.read) == 127 and len(set(reading.read)) == 127, "each one read once"

    quiet = sync_service.sync_all(backend, store, vault, config, reader=reading.reader)
    assert (quiet.documents_read, quiet.documents_unread, quiet.notes) == (0, 0, [])


def test_the_time_a_run_may_spend_is_two_minutes() -> None:
    assert guest_service.READ_BUDGET_SECONDS == 120.0


@pytest.fixture
def env(tmp_path, monkeypatch):
    """The command line with a fake platform, one coming stay and 25 stored pictures of
    it that were not read yet."""
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "200")
    arrival = load_config().today() + timedelta(days=10)
    backend = FakeBackend()
    backend.reservations = [make_reservation("1", "HMSYNTH001", arrival=arrival,
                                             departure=arrival + timedelta(days=4))]
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    reading = Reading(seconds_a_document=3.4)
    monkeypatch.setattr(idscan, "availability", lambda: None)
    monkeypatch.setattr(idscan, "mrz_model", lambda data_dir: "ocrb")
    monkeypatch.setattr(guest_service, "default_reader", lambda config: reading.reader)
    monkeypatch.setattr(guest_service, "_clock", reading.clock)

    store = Store(load_config().db_path)
    file_pictures(store, Vault(tmp_path / "docs", secrets), {"HMSYNTH001": arrival},
                  ["HMSYNTH001"] * 25)
    store.close()
    return reading


def run(*args: str):
    return runner.invoke(cli.app, list(args))


def test_the_scheduled_job_says_how_many_are_left_and_the_command_reads_them_all(
    env, monkeypatch
) -> None:
    monkeypatch.setattr(guest_service, "READ_BUDGET_SECONDS", 30.0)

    synced = run("sync", "--all")
    assert synced.exit_code == 0, synced.output
    assert "documents_read=9 " in synced.output, "30 seconds at 3.4 seconds each"
    assert ("note: 16 document(s) are still to be read for guest data: the next run goes on; "
            "`rentalkit guests scan` reads them all now") in synced.output

    by_hand = run("guests", "scan")
    assert by_hand.exit_code == 0, by_hand.output
    assert "10 of 16 document(s) read ..." in by_hand.output, "a line now and then"
    assert "16 of 16" not in by_hand.output, "the last line is the result"
    assert "Read 16 document(s): 0 with a person in it, 16 with nothing readable, 0 failed." \
        in by_hand.output
    assert len(env.read) == 25 and len(set(env.read)) == 25

    after = run("sync", "--all")
    assert "documents_read=0 " in after.output and "still to be read" not in after.output


def test_the_command_reads_a_long_list_in_one_go(env) -> None:
    """By hand there is no limit: the owner asked for it and watches it."""
    env.cost = 30.0
    result = run("guests", "scan")
    assert result.exit_code == 0, result.output
    assert [line for line in result.output.splitlines() if " document(s) read ..." in line] == [
        "10 of 25 document(s) read ...", "20 of 25 document(s) read ..."]
    assert "Read 25 document(s)" in result.output
    assert env.now - 5000.0 == pytest.approx(25 * 30.0), "six times what a sync is given"
    assert env.now - 5000.0 > 6 * guest_service.READ_BUDGET_SECONDS


# ------------------------------------------------------------------ the web page


def test_the_guests_page_reads_for_a_limited_time_at_a_press(tmp_path, monkeypatch) -> None:
    """The page waits for the answer, so a press gets the time a sync gets. It says how
    many documents are left, and the next press goes on."""
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    arrival = config.today() + timedelta(days=10)
    backend = FakeBackend()
    backend.reservations = [make_reservation("1", "HMSYNTH001", arrival=arrival,
                                             departure=arrival + timedelta(days=4))]
    state = WebState(config, secrets, backend)
    reading = Reading(seconds_a_document=3.4)
    state.reader = reading.reader
    monkeypatch.setattr(guest_service, "_clock", reading.clock)
    store = state.open_store()
    file_pictures(store, state.vault, {"HMSYNTH001": arrival}, ["HMSYNTH001"] * 50)
    store.close()

    client = TestClient(create_app(state), follow_redirects=False)
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)
    assert client.post("/login", data={"csrf": csrf, "password": PASSWORD}).status_code == 303
    page = client.get("/guests").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert "Read 50 new document(s)" in page

    assert client.post("/guests/scan", data={"csrf": csrf}).status_code == 303
    page = client.get("/guests").text
    assert "Read 36 document(s): 0 guest(s) added" in page, "two minutes at 3.4 seconds each"
    assert ("14 more document(s) are still to be read: press the button again, or leave them "
            "to the next sync.") in page
    assert "Read 14 new document(s)" in page, "the button says what is left"

    assert client.post("/guests/scan", data={"csrf": csrf}).status_code == 303
    page = client.get("/guests").text
    assert "Read 14 document(s): 0 guest(s) added" in page
    assert "still to be read" not in page and "new document(s)" not in page
    assert len(set(reading.read)) == 50 and len(reading.read) == 50
