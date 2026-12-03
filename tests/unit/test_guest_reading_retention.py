"""Reading documents for guest data, and the retention.

With `retention_days` set, the guests of a stay that ended longer ago are erased down to
the nationality. When a picture of such a stay arrives only now (`docs sync --past` after
an update brings them by the dozen), reading it would add its guest a second time, with
all the personal data: the person in the picture cannot be told from an erased guest any
more. The purge of the same run would then erase the new guest too and leave one too
many in the head count. So a reading of all documents leaves such stays out; a stay that
is asked for by its code is still read.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.models import Attachment, Guest, Message, Reservation, Sender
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
RETENTION = 90

ADA = Guest(surname="EXAMPLE", given_names="ADA", sex="F", birth_date=date(1985, 5, 5),
            nationality="DEU", document_type="passport", document_number="C01X00T47",
            document_country="DEU")
BOB = Guest(surname="EXAMPLE", given_names="BOB", sex="M", birth_date=date(1979, 2, 3),
            nationality="DEU")


def reader(data: bytes, ext: str) -> list[Identity]:
    """Every picture shows the same passport."""
    return [Identity(guest=ADA, kind="mrz", verified=True, person_key="1985-05-05")]


def picture(n: int) -> bytes:
    return PNG + f"-{n}".encode()


def settings(tmp_path, retention_days: int = RETENTION) -> Config:
    return Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                  templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                  assistant={"house_info": tmp_path / "house_info.md"},
                  retention_days=retention_days)


def stay_that_ended(days_ago: int, today: date, n: int = 1) -> Reservation:
    return make_reservation(str(n), f"HMSYNTH00{n}", arrival=today - timedelta(days=days_ago + 4),
                            departure=today - timedelta(days=days_ago), adults=1)


def platform(*stays: Reservation) -> FakeBackend:
    """Each stay with one picture in its conversation."""
    backend = FakeBackend()
    backend.reservations = list(stays)
    for stay in stays:
        n = stay.backend_id
        backend.threads[n] = [Message(
            backend="fake", id=f"m{n}", reservation_id=n, sender=Sender.guest,
            sent_at=datetime.combine(stay.arrival, datetime.min.time(), tzinfo=UTC),
            body="my ID", attachments=[Attachment(
                backend="fake", message_id=f"m{n}",
                url=f"https://files.example.invalid/m{n}")])]
        backend.blobs[(f"m{n}", 0)] = picture(int(n))
    return backend


def earlier(store: Store, backend: FakeBackend) -> None:
    """Store every conversation the way an earlier version left the older ones: the
    text, with nothing on record about what it announces or about the reading."""
    store.upsert_reservations(backend.reservations)
    for reservation in backend.reservations:
        store.upsert_messages(reservation, backend.threads[reservation.backend_id],
                              attachments=False)
    store._db.execute("DELETE FROM attachments")
    store._db.execute("DELETE FROM thread_readings")
    store._db.commit()


def head_count(store: Store, vault: Vault, reservation: Reservation) -> list[tuple[str, int]]:
    found = guest_service.stay(store, vault, reservation)
    return [(group.country, group.persons) for group in found.origins]


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


# ------------------------------------------------------------------- the sync


def test_pictures_of_an_earlier_stay_do_not_bring_its_erased_guest_back(
    store, vault, tmp_path
) -> None:
    """The way an update goes: the guest was typed in at the time, because the picture
    was not there, and has been erased since; `docs sync --past` now fetches the picture
    and the scheduled sync runs."""
    config = settings(tmp_path)
    today = config.today()
    old = stay_that_ended(200, today)
    backend = platform(old)
    earlier(store, backend)
    guest_service.save_guest(store, vault, old.key, ADA)
    assert len(guest_service.purge(store, vault, older_than_days=RETENTION, apply=True,
                                   today=today)) == 1
    assert head_count(store, vault, old) == [("DEU", 1)]

    fetched = documents.sync_documents(backend, store, vault, past=True)
    assert (fetched.earlier_read, fetched.stored) == (1, 1)

    report = sync_service.sync_all(backend, store, vault, config, reader=reader)
    assert report.ok, report.errors
    assert (report.documents_read, report.guests_added, report.guests_purged) == (0, 0, 0)
    assert not any("still to be read" in note for note in report.notes), \
        "what no run will read is not announced at every run"
    assert head_count(store, vault, old) == [("DEU", 1)], "one guest booked, one counted"
    (entry,) = guest_service.entries(store, vault, old.key)
    assert entry.guest.anonymous and entry.source == "manual"
    (doc,) = store.documents()
    assert store.document_scan(doc.sha256, old.key) is None, "kept, and not read"
    assert vault.read(doc.path) == picture(1)


def test_without_a_retention_the_picture_of_an_earlier_stay_is_read(
    store, vault, tmp_path
) -> None:
    config = settings(tmp_path, retention_days=0)
    old = stay_that_ended(200, config.today())
    backend = platform(old)
    earlier(store, backend)
    documents.sync_documents(backend, store, vault, past=True)
    assert guest_service.retention_cutoff(config) is None

    report = sync_service.sync_all(backend, store, vault, config, reader=reader)
    assert (report.documents_read, report.guests_added) == (1, 1)
    (entry,) = guest_service.entries(store, vault, old.key)
    assert entry.guest.given_names == "ADA" and not entry.confirmed


def test_a_file_that_also_belongs_to_a_coming_stay_is_read_for_that_one_only(
    store, vault, tmp_path
) -> None:
    """A guest who comes back sends the same file again: the coming stay gets its guest
    from it, the one long over is left as it is."""
    config = settings(tmp_path)
    today = config.today()
    old = stay_that_ended(200, today, n=1)
    coming = stay_that_ended(-14, today, n=2)
    store.upsert_reservations([old, coming])
    guest_service.save_guest(store, vault, old.key, ADA)
    guest_service.purge(store, vault, older_than_days=RETENTION, apply=True, today=today)
    documents.add_document(store, vault, old, picture(1))
    documents.add_document(store, vault, coming, picture(1))
    (doc,) = store.documents()
    assert sorted(store.document_keys(doc.id)) == [old.key, coming.key]
    backend = FakeBackend()
    backend.reservations = [old, coming]

    report = sync_service.sync_all(backend, store, vault, config, reader=reader)
    assert (report.documents_read, report.guests_added, report.guests_purged) == (1, 1, 0)
    assert [entry.guest.given_names
            for entry in guest_service.entries(store, vault, coming.key)] == ["ADA"]
    assert head_count(store, vault, old) == [("DEU", 1)]
    assert store.document_scan(doc.sha256, old.key) is None
    assert guest_service.unread(store, guest_service.retention_cutoff(config)) == 0


# ------------------------------------------------------------ the day that counts


@pytest.mark.parametrize(("ended_days_ago", "read"), [(RETENTION, True), (RETENTION + 1, False)])
def test_a_stay_is_left_out_from_the_day_the_purge_erases_its_guests(
    store, vault, tmp_path, ended_days_ago, read
) -> None:
    """Whatever a reading adds, the purge of that day does not erase; whatever the
    purge erases, a reading does not add to."""
    config = settings(tmp_path)
    today = config.today()
    stay = stay_that_ended(ended_days_ago, today)
    store.upsert_reservations([stay])
    guest_service.save_guest(store, vault, stay.key, BOB)
    documents.add_document(store, vault, stay, picture(1))
    kept_from = guest_service.retention_cutoff(config)
    assert kept_from == today - timedelta(days=RETENTION)

    assert guest_service.unread(store, kept_from) == int(read)
    result = guest_service.scan_documents(store, vault, reader, kept_from=kept_from)
    assert (result.documents, result.guests_added, result.beyond_retention) == (
        (1, 1, 0) if read else (0, 0, 1))
    erased = guest_service.purge(store, vault, older_than_days=RETENTION, apply=False,
                                 today=today)
    assert [entry.guest.given_names for entry in erased] == ([] if read else ["BOB"])


def test_a_stay_that_is_asked_for_is_read_however_long_it_is_over(
    store, vault, tmp_path
) -> None:
    config = settings(tmp_path)
    old = stay_that_ended(200, config.today())
    store.upsert_reservations([old])
    documents.add_document(store, vault, old, picture(1))
    kept_from = guest_service.retention_cutoff(config)
    assert guest_service.unread(store, kept_from) == 0
    assert guest_service.unread(store) == 1, "asked without the retention, it is counted"

    result = guest_service.scan_documents(store, vault, reader, res_key=old.key,
                                          kept_from=kept_from)
    assert (result.documents, result.guests_added, result.beyond_retention) == (1, 1, 0)
    again = guest_service.scan_documents(store, vault, reader, rescan=True,
                                         kept_from=kept_from)
    assert (again.documents, again.beyond_retention) == (0, 1), \
        "reading everything again leaves it out as well"


def test_a_document_of_a_stay_that_is_not_known_is_read(store, vault, tmp_path) -> None:
    """Its guests are not erased by the day the stay ended (nobody knows it), so there
    is nothing a reading could double."""
    config = settings(tmp_path)
    gone = stay_that_ended(200, config.today())
    documents.add_document(store, vault, gone, picture(1))  # the reservation is not stored
    kept_from = guest_service.retention_cutoff(config)
    assert store.find_reservation(gone.key) is None
    assert guest_service.unread(store, kept_from) == 1
    result = guest_service.scan_documents(store, vault, reader, kept_from=kept_from)
    assert (result.documents, result.guests_added, result.beyond_retention) == (1, 1, 0)


# ------------------------------------------------------------- the command line


@pytest.fixture
def env(tmp_path, monkeypatch) -> tuple[Reservation, Reservation]:
    """The command line with a retention of 90 days: a stay long over with two stored
    pictures, a coming one with one, nothing read yet."""
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\nretention_days = {RETENTION}\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "200")
    today = load_config().today()
    old, coming = stay_that_ended(200, today, n=1), stay_that_ended(-14, today, n=2)
    backend = FakeBackend()
    backend.reservations = [old, coming]
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    monkeypatch.setattr(idscan, "availability", lambda: None)
    monkeypatch.setattr(idscan, "mrz_model", lambda data_dir: "ocrb")
    monkeypatch.setattr(guest_service, "default_reader", lambda config: reader)
    store = Store(load_config().db_path)
    store.upsert_reservations([old, coming])
    vault = Vault(tmp_path / "docs", secrets)
    for n, stay in enumerate((old, old, coming)):
        documents.add_document(store, vault, stay, picture(n))
    store.close()
    return old, coming


def run(*args: str) -> tuple[int, str]:
    result = runner.invoke(cli.app, list(args))
    return result.exit_code, " ".join(result.output.split())


def guests_of(code: str) -> int:
    store = Store(load_config().db_path)
    try:
        return len(store.guests(code))
    finally:
        store.close()


def test_the_scheduled_job_and_the_command_leave_the_stay_out_and_the_command_says_so(
    env,
) -> None:
    old, coming = env
    exit_code, synced = run("sync", "--all")
    assert exit_code == 0, synced
    assert "documents_read=1 guests_added=1 " in synced and "guests_purged=0" in synced
    assert "still to be read" not in synced
    assert (guests_of(old.key), guests_of(coming.key)) == (0, 1)

    exit_code, by_hand = run("guests", "scan")
    assert exit_code == 0, by_hand
    assert "Read 0 document(s)" in by_hand
    assert ("2 document(s) were not read: they belong to stays that ended more than 90 day(s) "
            "ago, whose guest data is erased (`retention_days = 90`). `rentalkit guests scan "
            "--reservation <code>` reads the documents of one such stay.") in by_hand
    assert guests_of(old.key) == 0

    exit_code, named = run("guests", "scan", "--reservation", old.key)
    assert exit_code == 0, named
    assert "Read 2 document(s): 2 with a person in it" in named and "1 guest(s) added" in named
    assert "were not read" not in named
    assert guests_of(old.key) == 1, "asked for by its code, the stay is read"


def test_the_command_says_nothing_of_it_without_a_retention(env, tmp_path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(config.read_text().replace(f"retention_days = {RETENTION}",
                                                 "retention_days = 0"))
    exit_code, by_hand = run("guests", "scan")
    assert exit_code == 0, by_hand
    assert "Read 3 document(s)" in by_hand and "were not read" not in by_hand


# ------------------------------------------------------------------ the web page


def test_the_guests_page_counts_and_reads_what_the_sync_would(tmp_path) -> None:
    config = settings(tmp_path)
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    today = config.today()
    old, coming = stay_that_ended(200, today, n=1), stay_that_ended(-14, today, n=2)
    backend = FakeBackend()
    backend.reservations = [old, coming]
    state = WebState(config, secrets, backend)
    state.reader = reader
    store = state.open_store()
    store.upsert_reservations([old, coming])
    for n, stay in enumerate((old, old, coming)):
        documents.add_document(store, state.vault, stay, picture(n))
    store.close()

    client = TestClient(create_app(state), follow_redirects=False)
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)
    assert client.post("/login", data={"csrf": csrf, "password": PASSWORD}).status_code == 303
    page = client.get("/guests").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert "Read 1 new document(s)" in page, "the two of the stay long over are not counted"

    assert client.post("/guests/scan", data={"csrf": csrf}).status_code == 303
    page = client.get("/guests").text
    assert "Read 1 document(s): 1 guest(s) added" in page
    assert "new document(s)" not in page, "nothing is left that a press would read"

    # On the page of the stay itself the owner can still have its documents read.
    assert client.post(f"/guests/{old.key}/scan", data={"csrf": csrf}).status_code == 303
    page = client.get(f"/guests/{old.key}").text
    assert "Read 2 document(s) again: 1 guest(s) added" in page


def test_the_download_button_of_a_stay_long_over_brings_its_pictures_and_no_guest(
    tmp_path,
) -> None:
    """The button on the conversation page is pressed for the pictures. For a coming
    stay they are read at once; for one whose guest was erased they are only stored."""
    config = settings(tmp_path)
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    today = config.today()
    old, coming = stay_that_ended(200, today, n=1), stay_that_ended(-14, today, n=2)
    state = WebState(config, secrets, platform(old, coming))
    state.reader = reader
    store = state.open_store()
    store.upsert_reservations([old, coming])
    guest_service.save_guest(store, state.vault, old.key, ADA)
    guest_service.purge(store, state.vault, older_than_days=RETENTION, apply=True, today=today)
    store.close()

    client = TestClient(create_app(state), follow_redirects=False)
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)
    assert client.post("/login", data={"csrf": csrf, "password": PASSWORD}).status_code == 303
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/guests").text).group(1)

    assert client.post(f"/messages/{old.key}/attachments",
                       data={"csrf": csrf}).status_code == 303
    page = client.get(f"/messages/{old.key}").text
    assert "1 attachment(s) stored" in page and "guest(s) proposed" not in page
    assert client.post(f"/messages/{coming.key}/attachments",
                       data={"csrf": csrf}).status_code == 303
    page = client.get(f"/messages/{coming.key}").text
    assert "Read 1 document(s): 1 guest(s) proposed on the guest page." in page

    store = state.open_store()
    try:
        assert len(store.documents(old.key)) == 1, "the picture is here"
        assert head_count(store, state.vault, old) == [("DEU", 1)], "and nobody is counted twice"
        assert len(store.guests(coming.key)) == 1
    finally:
        store.close()
