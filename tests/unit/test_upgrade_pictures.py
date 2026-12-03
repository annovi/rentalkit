"""After an update: the pictures of conversations an earlier version kept as text.

The first published version stored the conversations of older stays as text and put
nothing on record for what they announce, so no later command knew of their pictures.
These tests start from a database as that version left one and go through the real
command line, against a fake platform.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import load_config
from rentalkit.models import Attachment, Message, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan
from rentalkit.services.documents import Vault
from rentalkit.store import Store
from tests.fakes import JPG, PNG, FakeBackend, make_reservation

# The tables of the first published version, as its store created them.
PUBLISHED_SCHEMA = """
CREATE TABLE IF NOT EXISTS reservations (
    backend TEXT NOT NULL,
    backend_id TEXT NOT NULL,
    airbnb_code TEXT,
    res_key TEXT NOT NULL,
    status TEXT NOT NULL,
    arrival TEXT NOT NULL,
    departure TEXT NOT NULL,
    adults INTEGER NOT NULL,
    children INTEGER NOT NULL,
    infants INTEGER,
    guest_name TEXT NOT NULL DEFAULT '',
    guest_first_name TEXT,
    guest_last_name TEXT,
    guest_country TEXT,
    channel TEXT NOT NULL DEFAULT '',
    total_price TEXT,
    currency TEXT NOT NULL,
    created_at TEXT,
    modified_at TEXT,
    raw TEXT NOT NULL,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (backend, backend_id)
);
CREATE INDEX IF NOT EXISTS reservations_key ON reservations (res_key);
CREATE INDEX IF NOT EXISTS reservations_arrival ON reservations (arrival);

CREATE TABLE IF NOT EXISTS messages (
    backend TEXT NOT NULL,
    id TEXT NOT NULL,
    reservation_id TEXT NOT NULL,
    res_key TEXT NOT NULL,
    sent_at TEXT,
    sender TEXT NOT NULL,
    body TEXT NOT NULL,
    remote_read INTEGER,
    local_read INTEGER NOT NULL DEFAULT 0,
    raw TEXT NOT NULL,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (backend, id)
);
CREATE INDEX IF NOT EXISTS messages_key ON messages (res_key);

CREATE TABLE IF NOT EXISTS attachments (
    backend TEXT NOT NULL,
    message_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    res_key TEXT NOT NULL,
    name TEXT,
    mime_type TEXT,
    url TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    document_id INTEGER,
    error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (backend, message_id, idx)
);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    ext TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    path TEXT NOT NULL,
    backend TEXT NOT NULL,
    message_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    res_key TEXT NOT NULL,
    downloaded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS guests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    res_key TEXT NOT NULL,
    position INTEGER NOT NULL,
    source TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0,
    person TEXT,
    document_sha TEXT,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS guests_key ON guests (res_key);

CREATE TABLE IF NOT EXISTS document_scans (
    sha256 TEXT PRIMARY KEY,
    res_key TEXT NOT NULL,
    status TEXT NOT NULL,
    scanned_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_vectors (
    text_sha TEXT NOT NULL,
    model TEXT NOT NULL,
    vector BLOB NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (text_sha, model)
);

CREATE TABLE IF NOT EXISTS invoice_lines (
    backend TEXT NOT NULL,
    backend_id TEXT NOT NULL,
    res_key TEXT NOT NULL,
    idx INTEGER NOT NULL,
    kind TEXT NOT NULL,
    description TEXT NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (backend, backend_id, idx)
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    backend TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    backend TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (backend, key)
);
"""

# When the published version last ran.
STAMP = "2026-11-20T08:00:00+00:00"
FIRST, SECOND, NEVER_READ = PNG + b"-first", JPG + b"-second", JPG + b"-never-read"
runner = CliRunner()


def run(*args: str):
    return runner.invoke(cli.app, list(args))


def link(message_id: str, n: int = 0, signature: int = 1) -> str:
    return f"https://files.example.invalid/{message_id}-{n}?signature={signature}"


class Platform(FakeBackend):
    """A platform that counts what it is asked for."""

    def __init__(self) -> None:
        super().__init__()
        self.readings: list[str] = []
        self.downloads: list[tuple[str, int]] = []

    def list_messages(self, reservation_id: str) -> list[Message]:
        self.readings.append(reservation_id)
        return super().list_messages(reservation_id)

    def fetch_attachment(self, attachment: Attachment) -> bytes:
        self.downloads.append((attachment.message_id, attachment.index))
        return super().fetch_attachment(attachment)

    def say(self, reservation_id: str, message_id: str, sent: datetime, *contents: bytes,
            sender: Sender = Sender.guest, body: str = "Here is my ID") -> None:
        """One message of a conversation, with a picture for each of `contents`. The
        links are not the ones handed out when the earlier version read it."""
        attachments = [Attachment(backend="fake", message_id=message_id, index=n,
                                  url=link(message_id, n, signature=2))
                       for n in range(len(contents))]
        for n, content in enumerate(contents):
            self.blobs[(message_id, n)] = content
        self.threads.setdefault(reservation_id, []).append(Message(
            backend="fake", id=message_id, reservation_id=reservation_id, sender=sender,
            sent_at=sent, body=body, attachments=attachments))


def old_reservation(db: sqlite3.Connection, backend_id: str, code: str, arrival: date) -> None:
    db.execute(
        "INSERT INTO reservations (backend, backend_id, airbnb_code, res_key, status, arrival, "
        "departure, adults, children, guest_name, guest_country, channel, total_price, "
        "currency, raw, synced_at) VALUES ('fake',?,?,?,'confirmed',?,?,2,0,'Ada Example',"
        "'DE','airbnb','620.00','EUR','{}',?)",
        (backend_id, code, code, arrival.isoformat(),
         (arrival + timedelta(days=4)).isoformat(), STAMP))


def old_message(db: sqlite3.Connection, backend_id: str, code: str, message_id: str,
                sent: datetime, *, pictures: int = 0, sender: str = "guest",
                body: str = "Here is my ID") -> None:
    """A message as the earlier version stored it: the platform's own data is kept with
    it, and that data announces the pictures."""
    raw: dict = {}
    if pictures:
        raw = {"id": message_id, "attachments": [
            {"type": "image", "url": link(message_id, n)} for n in range(pictures)]}
    db.execute(
        "INSERT INTO messages (backend, id, reservation_id, res_key, sent_at, sender, body, "
        "remote_read, local_read, raw, synced_at) VALUES ('fake',?,?,?,?,?,?,NULL,0,?,?)",
        (message_id, backend_id, code, sent.isoformat(), sender, body, json.dumps(raw), STAMP))


@pytest.fixture
def updated(tmp_path, monkeypatch):
    """The data folder of an owner who used the published version and has just updated:
    one coming stay whose picture it stored, three earlier stays whose conversations it
    kept as text (three pictures among them, none on record) and one earlier stay whose
    conversation it never read. The platform still hands all the pictures out."""
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "200")
    today = load_config().today()
    arrivals = {"1": today + timedelta(days=10), "2": today - timedelta(days=90),
                "3": today - timedelta(days=200), "4": today - timedelta(days=300),
                "5": today - timedelta(days=400)}
    now = datetime.now(UTC).replace(microsecond=0)
    sent = {key: datetime.combine(day, datetime.min.time(), tzinfo=UTC) - timedelta(days=5)
            for key, day in arrivals.items()}
    sent["1"] = now - timedelta(days=1)

    secrets = MemorySecrets()
    vault = Vault(tmp_path / "docs", secrets)
    stored = f"{arrivals['1']:%Y-%m}/HMSYNTH001_Example/m1_0.png.enc"
    vault.write(Path(stored), PNG)

    (tmp_path / "db").mkdir()
    db = sqlite3.connect(tmp_path / "db" / "r.db")
    db.executescript(PUBLISHED_SCHEMA)
    for backend_id, arrival in arrivals.items():
        old_reservation(db, backend_id, f"HMSYNTH00{backend_id}", arrival)
    old_message(db, "1", "HMSYNTH001", "m1", sent["1"], pictures=1)
    db.execute("INSERT INTO attachments VALUES ('fake','m1',0,'HMSYNTH001',NULL,NULL,?,"
               "'stored',1,NULL,?)", (link("m1"), STAMP))
    digest = hashlib.sha256(PNG).hexdigest()
    db.execute("INSERT INTO documents VALUES (1,?,?,'png','image/png',?,'fake','m1',0,"
               "'HMSYNTH001',?)", (digest, len(PNG), stored, STAMP))
    db.execute("INSERT INTO document_scans VALUES (?,'HMSYNTH001','none',?)", (digest, STAMP))
    old_message(db, "2", "HMSYNTH002", "a1", sent["2"], pictures=1)
    old_message(db, "2", "HMSYNTH002", "a2", sent["2"] + timedelta(hours=1), sender="host",
                body="Thank you, received.")
    old_message(db, "3", "HMSYNTH003", "b1", sent["3"], pictures=2, body="Both passports")
    old_message(db, "4", "HMSYNTH004", "c1", sent["4"], body="Is there parking?")
    old_message(db, "4", "HMSYNTH004", "c2", sent["4"] + timedelta(hours=1), sender="host",
                body="Yes, in the courtyard.")
    db.execute("INSERT INTO meta VALUES ('fake','last_sync',?)",
               (f"{STAMP} ok reservations=5 threads=1 new_messages=0 documents_stored=1",))
    db.commit()
    db.close()

    platform = Platform()
    platform.reservations = [
        make_reservation(backend_id, f"HMSYNTH00{backend_id}", arrival=arrival,
                         departure=arrival + timedelta(days=4))
        for backend_id, arrival in arrivals.items()]
    platform.say("1", "m1", sent["1"], PNG)
    platform.say("2", "a1", sent["2"], JPG)
    platform.say("2", "a2", sent["2"] + timedelta(hours=1), sender=Sender.host,
                 body="Thank you, received.")
    platform.say("3", "b1", sent["3"], FIRST, SECOND, body="Both passports")
    platform.say("4", "c1", sent["4"], body="Is there parking?")
    platform.say("4", "c2", sent["4"] + timedelta(hours=1), sender=Sender.host,
                 body="Yes, in the courtyard.")
    platform.say("5", "e1", sent["5"], NEVER_READ)
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: platform)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    return platform, vault, tmp_path


def contents(vault: Vault) -> dict[tuple[str, int], bytes]:
    """Every stored document, decrypted, by the message and position it came from."""
    store = Store(load_config().db_path)
    try:
        return {(doc.message_id, doc.idx): vault.read(doc.path) for doc in store.documents()}
    finally:
        store.close()


def no_guest_data(text: str) -> None:
    for private in ("Ada", "Example", "signature", "passports", "parking", "Here is my ID"):
        assert private not in text, f"{private!r} must not be in what a command prints"


def test_the_pictures_of_earlier_conversations_arrive_with_one_command(updated) -> None:
    platform, vault, _ = updated
    assert contents(vault) == {("m1", 0): PNG}, "what the earlier version left"

    first = run("docs", "sync", "--past")
    assert first.exit_code == 0, first.output
    assert "Read 4 earlier conversation(s) again to find their attachments." in first.output
    assert "Documents: 3 stored, 0 duplicate(s), 0 failed (will retry)." in first.output
    assert "still to be read" not in first.output, "none is left"
    assert sorted(platform.readings) == ["1", "2", "3", "4"], "each stored conversation, once"
    assert sorted(platform.downloads) == [("a1", 0), ("b1", 0), ("b1", 1)], \
        "the picture that was stored already is not downloaded again"
    assert contents(vault) == {("m1", 0): PNG, ("a1", 0): JPG, ("b1", 0): FIRST,
                               ("b1", 1): SECOND}
    no_guest_data(first.output)

    platform.readings.clear()
    platform.downloads.clear()
    second = run("docs", "sync", "--past")
    assert second.exit_code == 0, second.output
    assert platform.readings == [] and platform.downloads == [], "nothing is read again"
    assert "earlier conversation" not in second.output
    assert "Documents: 0 stored, 0 duplicate(s), 0 failed (will retry)." in second.output
    assert len(contents(vault)) == 4


def test_a_picture_the_earlier_version_gave_up_on_is_tried_again_with_them(updated) -> None:
    """The earlier version marked a picture as missed when its link had expired and
    never asked for it again. Reading its conversation again gives a link that works."""
    _, vault, tmp_path = updated
    db = sqlite3.connect(tmp_path / "db" / "r.db")
    db.execute("INSERT INTO attachments VALUES ('fake','a1',0,'HMSYNTH002',NULL,NULL,?,"
               "'missed',NULL,'link expired or content gone',?)", (link("a1"), STAMP))
    db.commit()
    db.close()

    result = run("docs", "sync", "--past")
    assert result.exit_code == 0, result.output
    assert "Documents: 3 stored, 0 duplicate(s), 0 failed (will retry)." in result.output
    assert "could not be downloaded" not in result.output
    assert contents(vault)[("a1", 0)] == JPG
    store = Store(load_config().db_path)
    (row,) = store.thread_attachments("HMSYNTH002")
    assert (row.status, row.attempts, row.error) == ("stored", 1, None)
    assert row.url == link("a1", signature=2), "asked for with the link of this reading"


def test_the_update_keeps_what_was_stored_and_what_was_read(updated) -> None:
    """Opening the database upgrades it in place: no step of its own."""
    _, vault, tmp_path = updated
    assert run("docs", "sync", "--past").exit_code == 0
    store = Store(load_config().db_path)
    first = store.document(1)
    assert (first.message_id, first.res_key) == ("m1", "HMSYNTH001")
    assert vault.read(first.path) == PNG
    assert store.document_scan(first.sha256, "HMSYNTH001") == "none", \
        "a document the earlier version read is not read again for the same stay"
    states = {(row.message_id, row.idx): (row.status, row.attempts)
              for key in store.thread_keys() for row in store.thread_attachments(key)}
    assert states == {("m1", 0): ("stored", 0), ("a1", 0): ("stored", 1),
                      ("b1", 0): ("stored", 1), ("b1", 1): ("stored", 1)}
    assert store.unchecked_threads("fake") == []
    assert store.read_threads("fake") == {"HMSYNTH001", "HMSYNTH002", "HMSYNTH003",
                                          "HMSYNTH004"}


def test_a_stay_whose_conversation_was_never_read_is_named_with_the_command_for_it(
    updated,
) -> None:
    platform, vault, _ = updated
    result = run("docs", "sync", "--past")
    said = " ".join(result.output.split())
    assert "1 ended stay(s) have no message stored here: their conversations were never " \
           "read (HMSYNTH005)." in said
    assert "`rentalkit docs sync --reservation <code>` does it for one stay" in said
    days = re.search(r"`rentalkit messages sync --days (\d+)` reads the conversation of every "
                     r"stay of the last \1 days and downloads its pictures", said)
    assert days, said
    assert ("e1", 0) not in contents(vault)

    synced = run("messages", "sync", "--days", days.group(1))
    assert synced.exit_code == 0, synced.output
    assert contents(vault)[("e1", 0)] == NEVER_READ, "the command that was named does it"
    after = run("docs", "sync", "--past")
    assert "ended stay(s)" not in after.output and "earlier conversation" not in after.output
    assert len(contents(vault)) == 5, "every picture the platform shows is on file, once"


def test_the_check_says_what_it_cannot_count_before_and_nothing_of_it_after(updated) -> None:
    before = " ".join(run("docs", "check").output.split())
    assert "Attachments the messages announce: 1 (stored 1," in before
    assert "4 stored conversation(s) have no reading on record" in before
    assert "`rentalkit docs sync --past` reads them again and downloads the pictures" in before
    assert "1 ended stay(s) have no message stored here" in before
    assert "No stored message announces an attachment" not in before
    no_guest_data(before)

    assert run("docs", "sync", "--past").exit_code == 0
    after = " ".join(run("docs", "check").output.split())
    assert "Attachments the messages announce: 4 (stored 4," in after
    assert "no reading on record" not in after
    assert "Documents on disk: 4" in after and "every one of them can be opened" in after


def test_the_check_of_one_stay_tells_never_read_from_nothing_announced(updated) -> None:
    never = " ".join(run("docs", "check", "--reservation", "HMSYNTH005").output.split())
    assert "The conversation of HMSYNTH005 was never read here: `rentalkit docs sync " \
           "--reservation HMSYNTH005` reads it and downloads its pictures." in never
    assert "No stored message announces an attachment" not in never, \
        "that sentence points at the channel manager, which was not even asked"

    text_only = " ".join(run("docs", "check", "--reservation", "HMSYNTH003").output.split())
    assert "The conversation of HMSYNTH003 has no reading on record" in text_only
    assert "`rentalkit docs sync --reservation HMSYNTH003` reads it again" in text_only

    assert run("docs", "sync", "--reservation", "HMSYNTH004").exit_code == 0
    read = " ".join(run("docs", "check", "--reservation", "HMSYNTH004").output.split())
    assert "No stored message announces an attachment" in read, "read, and it holds none"
    assert "never read" not in read and "no reading on record" not in read


def test_a_long_history_is_read_in_runs_that_say_how_much_is_left(updated, monkeypatch) -> None:
    platform, vault, _ = updated
    monkeypatch.setattr(cli, "MANUAL_RELISTS", 3)
    first = run("docs", "sync", "--past")
    assert "Read 3 earlier conversation(s) again to find their attachments." in first.output
    assert "1 more is still to be read: run `rentalkit docs sync --past` again." in " ".join(
        first.output.split())
    assert platform.readings == ["1", "2", "3"], "the stays that began last come first"

    second = run("docs", "sync", "--past")
    assert "Read 1 earlier conversation(s) again to find their attachments." in second.output
    assert "still to be read" not in second.output
    assert platform.readings == ["1", "2", "3", "4"]
    assert len(contents(vault)) == 4
