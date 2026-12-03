"""Web pages: the pictures of earlier stays, the pictures a former channel manager left
waiting, and what a page must never show."""

from __future__ import annotations

import os
import re
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from rentalkit.config import Config
from rentalkit.models import Attachment, Guest, Message, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import documents, idscan
from rentalkit.services import guests as guest_service
from rentalkit.services.idscan import Identity
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import JPG, PNG, FakeBackend, make_reservation

PASSWORD = "correct horse battery"
ADA = Guest(surname="EXAMPLE", given_names="ADA", sex="F", birth_date=date(1985, 5, 5),
            nationality="DEU", document_type="passport", document_number="C01X00T47",
            document_country="DEU")


def code(n: int) -> str:
    return f"HMSYNTH00{n}"


def picture(n: int) -> bytes:
    return JPG + f"-of-stay-{n}".encode()


class Platform(FakeBackend):
    """Counts the conversations it is asked for."""

    def __init__(self) -> None:
        super().__init__()
        self.readings: list[str] = []

    def list_messages(self, reservation_id: str) -> list[Message]:
        self.readings.append(reservation_id)
        return super().list_messages(reservation_id)

    def stay(self, n: int, arrival: date, content: bytes) -> None:
        """A stay with one picture in its conversation."""
        self.reservations.append(make_reservation(
            str(n), code(n), arrival=arrival, departure=arrival + timedelta(days=4)))
        self.threads[str(n)] = [Message(
            backend="fake", id=f"m{n}", reservation_id=str(n), sender=Sender.guest,
            sent_at=datetime(2026, 12, 1, 10, n, tzinfo=UTC), body="Here is my ID",
            attachments=[Attachment(backend="fake", message_id=f"m{n}",
                                    url=f"https://files.example.invalid/m{n}?signature=abc")])]
        self.blobs[(f"m{n}", 0)] = content


@pytest.fixture
def site(tmp_path, monkeypatch):
    """One coming stay and three that ended months ago, a picture in each conversation.
    The scheduled sync reads the coming one only."""
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = Platform()
    today = config.today()
    backend.stay(1, today + timedelta(days=10), PNG)
    for n, ago in ((2, 100), (3, 200), (4, 300)):
        backend.stay(n, today - timedelta(days=ago), picture(n))
    state = WebState(config, secrets, backend)
    client = TestClient(create_app(state), follow_redirects=False)
    return client, state, backend


def token(client: TestClient, page: str = "/login") -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', client.get(page).text)
    assert match, f"no CSRF field on {page}"
    return match.group(1)


def login(client: TestClient) -> str:
    response = client.post("/login", data={"csrf": token(client), "password": PASSWORD})
    assert response.status_code == 303 and response.headers["location"] == "/"
    return token(client, "/")


def earlier(state: WebState, backend: Platform, *ids: str) -> None:
    """Store these conversations the way an earlier version left the older ones: the
    text, with nothing on record about what they announce or about the reading."""
    store = state.open_store()
    store.upsert_reservations(backend.reservations)
    for reservation in backend.reservations:
        if reservation.backend_id in ids:
            store.upsert_messages(reservation, backend.threads[reservation.backend_id],
                                  attachments=False)
            store._db.execute("DELETE FROM attachments WHERE res_key = ?", (reservation.key,))
            store._db.execute("DELETE FROM thread_readings WHERE res_key = ?",
                              (reservation.key,))
    store._db.commit()
    store.close()


def stored(state: WebState) -> dict[str, bytes]:
    """Every stored document, decrypted, by the reservation it is filed under."""
    store = state.open_store()
    try:
        return {doc.res_key: state.vault.read(doc.path) for doc in store.documents()}
    finally:
        store.close()


def test_a_conversation_that_was_never_read_has_the_button_and_a_press_stores_its_pictures(
    site,
) -> None:
    client, state, backend = site
    csrf = login(client)
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    assert backend.readings == ["1"], "the sync reads the coming stay only"

    page = client.get("/messages/HMSYNTH002").text
    assert "No messages cached for this reservation." in page
    assert "Read this conversation and download its attachments" in page
    assert 'action="/messages/HMSYNTH002/attachments"' in page
    listing = client.get("/documents").text
    assert "3 ended stay(s) have no message stored here" in listing
    assert 'href="/messages/HMSYNTH002"' in listing, "the page leads to the button"

    pressed = client.post("/messages/HMSYNTH002/attachments", data={"csrf": csrf})
    assert pressed.status_code == 303 and pressed.headers["location"] == "/messages/HMSYNTH002"
    page = client.get("/messages/HMSYNTH002").text
    assert "1 attachment(s) stored, 0 already there, 0 could not be downloaded." in page
    assert "Look for attachments again" in page and "stored as document 2" in page
    assert client.get("/documents/2/view").content == picture(2)
    assert stored(state) == {code(1): PNG, code(2): picture(2)}
    assert "2 ended stay(s) have no message stored here" in client.get("/documents").text


def test_the_documents_page_fetches_the_pictures_of_earlier_stays_a_batch_at_a_press(
    site, monkeypatch
) -> None:
    client, state, backend = site
    monkeypatch.setattr(documents, "MAX_RELISTS", 2)
    csrf = login(client)
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    earlier(state, backend, "2", "3", "4")
    backend.readings.clear()

    listing = client.get("/documents").text
    assert "3 stored conversation(s) have no reading on record" in listing
    assert "Fetch the pictures of earlier stays" in listing
    assert 'action="/documents/past"' in listing
    assert "Reads up to 2 of these conversations again" in listing
    assert "ended stay(s) have no message stored here" not in listing

    first = client.post("/documents/past", data={"csrf": csrf})
    assert first.status_code == 303 and first.headers["location"] == "/documents"
    assert backend.readings == ["2", "3"], "a limited number, the stays that began last first"
    listing = client.get("/documents").text
    assert "Read 2 earlier conversation(s) again to find their attachments. 1 more earlier " \
           "conversation(s) are still to be read: press the button again." in listing
    assert "2 attachment(s) stored, 0 already there, 0 could not be downloaded." in listing
    assert "1 stored conversation(s) have no reading on record" in listing

    assert client.post("/documents/past", data={"csrf": csrf}).status_code == 303
    assert backend.readings == ["2", "3", "4"]
    listing = client.get("/documents").text
    assert "Read 1 earlier conversation(s) again to find their attachments." in listing
    assert "still to be read" not in listing
    assert "no reading on record" not in listing
    assert "Fetch the pictures of earlier stays" not in listing, "nothing is left to fetch"
    assert stored(state) == {code(1): PNG, **{code(n): picture(n) for n in (2, 3, 4)}}
    for private in ("signature", "abc", "Here is my ID"):
        assert private not in listing


def test_a_conversation_that_cannot_be_read_is_named_by_its_code_only(site) -> None:
    client, state, backend = site
    csrf = login(client)
    earlier(state, backend, "2", "3")
    read = backend.list_messages

    def down(reservation_id: str) -> list[Message]:
        if reservation_id == "3":
            from rentalkit.errors import BackendError

            raise BackendError("GET /reservations/3/messages failed: HTTP 500")
        return read(reservation_id)

    backend.list_messages = down  # type: ignore[method-assign]
    assert client.post("/documents/past", data={"csrf": csrf}).status_code == 303
    listing = client.get("/documents").text
    assert "Read 1 earlier conversation(s) again to find their attachments. 1 could not be " \
           "read this time (HMSYNTH003): they are tried again after the others have been " \
           "read." in listing
    assert "still to be read: press" not in listing
    assert "1 stored conversation(s) have no reading on record" in listing


def test_fetching_earlier_pictures_needs_a_login_the_token_and_no_sync_under_way(site) -> None:
    client, state, backend = site
    anonymous = client.post("/documents/past", data={"csrf": token(client)})
    assert anonymous.status_code == 303 and anonymous.headers["location"] == "/login"
    csrf = login(client)
    assert client.post("/documents/past").status_code == 403, "CSRF"
    assert client.post("/documents/past", data={"csrf": "forged"}).status_code == 403
    earlier(state, backend, "2")
    backend.readings.clear()
    state.sync_lock.acquire()
    try:
        held = client.post("/documents/past", data={"csrf": csrf})
    finally:
        state.sync_lock.release()
    assert held.status_code == 303 and backend.readings == [], "nothing is read meanwhile"
    assert "A sync is running" in client.get("/documents").text
    assert stored(state) == {}


def test_a_channel_manager_that_passes_no_pictures_on_gets_no_such_notes(tmp_path) -> None:
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports")
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = FakeBackend(attachments=False)
    ended = config.today() - timedelta(days=100)
    backend.reservations = [make_reservation("1", code(1), arrival=ended,
                                             departure=ended + timedelta(days=2))]
    state = WebState(config, secrets, backend)
    client = TestClient(create_app(state), follow_redirects=False)
    csrf = login(client)
    client.post("/sync", data={"csrf": csrf})
    listing = client.get("/documents").text
    assert "ended stay(s) have no message stored here" not in listing
    assert "Fetch the pictures of earlier stays" not in listing
    assert client.post("/documents/past", data={"csrf": csrf}).status_code == 501


def test_a_picture_a_former_channel_manager_left_waiting_is_reported_not_promised(
    site,
) -> None:
    client, state, backend = site
    csrf = login(client)
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    store = state.open_store()
    store._db.execute(
        "INSERT INTO attachments (backend, message_id, idx, res_key, url, status, error, "
        "attempts, updated_at) VALUES ('first','f1',0,'HMSYNTH001',"
        "'https://files.example.invalid/f1','pending',"
        "'network error downloading an attachment (ConnectTimeout)',1,"
        "'2026-11-01T10:00:00+00:00')")
    store._db.commit()
    store.close()

    page = client.get("/messages/HMSYNTH001").text
    assert "Look for attachments again" in page, "the button promises only what it can fetch"
    assert "attachment(s) not stored yet" not in page

    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    listing = client.get("/documents").text
    assert "Attachments that could not be downloaded" in listing
    assert "recorded while first was the channel manager, which is no longer asked" in listing
    aside = client.post("/documents/dismiss",
                        data={"csrf": csrf, "key": "HMSYNTH001", "message": "f1"})
    assert aside.status_code == 303
    listing = client.get("/documents").text
    assert "1 attachment(s) marked as dealt with" in listing
    assert "Attachments that could not be downloaded" not in listing


def test_a_document_whose_file_is_gone_is_reported_without_its_path(site) -> None:
    client, state, backend = site
    csrf = login(client)
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    store = state.open_store()
    (doc,) = store.documents()
    store.close()
    assert "HMSYNTH001_Example" in doc.path, "the path of a stored file holds a last name"
    (state.config.docs_dir / doc.path).unlink()

    answer = client.get(f"/documents/{doc.id}/view")
    assert answer.status_code == 400
    assert "the file of a stored document is not in the documents folder" in answer.text
    state.reader = lambda data, ext: []
    assert client.post("/guests/HMSYNTH001/scan", data={"csrf": csrf}).status_code == 303
    flashed = client.get("/guests/HMSYNTH001").text
    assert "Read 1 document(s) again" in flashed and "1 failed" in flashed
    assert "the file of a stored document is not in the documents folder" in flashed
    for text in (answer.text, flashed):
        assert "HMSYNTH001_Example" not in text and ".enc" not in text


def test_an_upload_into_a_folder_that_cannot_be_written_ends_in_a_plain_error(site) -> None:
    client, state, backend = site
    csrf = login(client)
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    root = state.config.docs_dir
    for folder in (root, *(path for path in root.rglob("*") if path.is_dir())):
        os.chmod(folder, 0o500)
    try:
        if os.access(root, os.W_OK):
            pytest.skip("this user can write into any folder")
        refused = client.post("/guests/HMSYNTH002/upload", data={"csrf": csrf},
                              files={"files": ("id.jpg", picture(2), "image/jpeg")})
    finally:
        for folder in (root, *(path for path in root.rglob("*") if path.is_dir())):
            os.chmod(folder, 0o700)
    assert refused.status_code == 400
    assert "cannot write into the documents folder" in refused.text
    assert "HMSYNTH002_Example" not in refused.text, "the folder is named, never the file"


def test_the_guest_page_shows_as_a_picture_what_the_conversation_page_shows(
    site, monkeypatch
) -> None:
    """A phone's HEIC picture, and the kinds a browser draws by itself."""
    client, state, backend = site
    monkeypatch.setattr(documents, "can_convert", lambda: True)
    client = TestClient(create_app(state), follow_redirects=False)
    csrf = login(client)
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heicmif1" + b"synthetic-heic-bytes" * 4
    bitmap = b"BM" + b"synthetic-bmp-bytes" * 4
    for name, content in (("phone.heic", heic), ("scan.bmp", bitmap)):
        sent = client.post("/guests/HMSYNTH001/upload", data={"csrf": csrf},
                           files={"files": (name, content, "application/octet-stream")})
        assert sent.status_code == 303
    store = state.open_store()
    kinds = {doc.ext: doc.id for doc in store.documents()}
    store.close()
    assert set(kinds) == {"png", "heic", "bmp"}
    page = client.get("/guests/HMSYNTH001").text
    for ext, doc_id in kinds.items():
        assert f'<img src="/documents/{doc_id}/view" alt="document {doc_id}">' in page, ext


def test_a_guest_who_comes_back_with_the_same_picture_is_proposed_for_both_stays(
    site,
) -> None:
    client, state, backend = site
    today = state.config.today()
    backend.stay(5, today + timedelta(days=40), PNG)  # the same file as for stay 1
    state.reader = lambda data, ext: [Identity(
        guest=ADA, kind="mrz", verified=True, person_key=ADA.birth_date.isoformat())]
    csrf = login(client)
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    store = state.open_store()
    assert [doc.res_key for doc in store.documents()] == [code(1)], "stored once"
    names = {key: [entry.guest.given_names
                   for entry in guest_service.entries(store, state.vault, key)]
             for key in (code(1), code(5))}
    assert names == {code(1): ["ADA"], code(5): ["ADA"]}, "the sync proposes her for both"

    page = client.get("/guests/HMSYNTH005").text
    assert "read: passport or ID card" in page
    assert client.post("/guests/HMSYNTH005/scan", data={"csrf": csrf}).status_code == 303
    assert "Read 1 document(s) again: 0 guest(s) added" in client.get("/guests/HMSYNTH005").text
    assert [len(store.guests(key)) for key in (code(1), code(5))] == [1, 1]
    store.close()


def test_the_page_of_a_conversation_kept_as_text_says_that_its_pictures_are_not_known_yet(
    site,
) -> None:
    """Where an owner looks first: the conversation of the earlier stay itself."""
    client, state, backend = site
    csrf = login(client)
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    earlier(state, backend, "3")

    page = " ".join(client.get("/messages/HMSYNTH003").text.split())
    assert ("An earlier version stored this conversation as text only: the pictures in it "
            "are not known here yet. The button below reads it again and downloads them.") in page
    assert "Read this conversation again and download its attachments" in page
    coming = client.get("/messages/HMSYNTH001").text
    assert "An earlier version stored" not in coming, "a conversation read by this version"

    pressed = client.post("/messages/HMSYNTH003/attachments", data={"csrf": csrf})
    assert pressed.status_code == 303
    page = client.get("/messages/HMSYNTH003").text
    assert "1 attachment(s) stored" in page and "stored as document" in page
    assert "An earlier version stored" not in page and "Look for attachments again" in page
    assert stored(state)[code(3)] == picture(3)
