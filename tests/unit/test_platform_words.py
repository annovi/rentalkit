"""The platform's own words stay out of what the scheduled job writes.

An error of the shared client quotes what the platform wrote into its answer. That tells
the owner why a login or a price was refused, and a command run by hand prints it. Nobody
knows what a platform writes there, so the lines of a sync (the log, `rentalkit sync
--all`, the Overview, the notice of *Sync now*) and the reason kept with a picture leave
the quote out and keep the rest: the status, the request and the advice.
"""

from __future__ import annotations

import html
import re
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.backends.http import ApiClient
from rentalkit.config import Config, load_config
from rentalkit.errors import AuthError, BackendError, own_words, quoting
from rentalkit.models import Attachment, Message, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan
from rentalkit.services.documents import Vault
from rentalkit.services.sync import LAST_ERROR_KEY, sync_all
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from rentalkit.web import app as web_app
from tests.fakes import FakeBackend, make_reservation

BASE = "https://api.example.invalid"
# What a platform may put into its answer: it must never reach a log or a report.
WORDS = "Cannot list the stay of Example Muller <muller@example.invalid>"
MAY_NOT_READ = ("fake accepts the credentials but does not let them do this (HTTP 403 on GET "
                "/reservations). Create credentials that may read this and store them with "
                "`rentalkit auth setup`.")
SERVER_ERROR = "fake API error: HTTP 500 on GET /reservations"


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture
def client() -> ApiClient:
    return ApiClient(backend="fake", base_url=BASE, sleep=lambda _: None)


@pytest.fixture
def vault(config, secrets) -> Vault:
    return Vault(config.docs_dir, secrets)


def nothing_to_read(data: bytes, ext: str) -> list:
    return []


# ---------------------------------------------------------------------- the client


@pytest.mark.parametrize(("status", "kind", "without"), [
    (401, AuthError, "fake rejected the credentials (HTTP 401) on GET /reservations. Store "
                     "new ones with `rentalkit auth setup`."),
    (403, AuthError, MAY_NOT_READ),
    (404, BackendError, "fake API error: HTTP 404 on GET /reservations"),
    (429, BackendError, "fake takes no more requests of this kind for the moment (HTTP 429 "
                        "on GET /reservations): try again in a minute"),
    (500, BackendError, SERVER_ERROR),
])
def test_an_error_of_the_client_can_be_read_without_the_words_it_quotes(
        router, client, status, kind, without) -> None:
    router.get(f"{BASE}/reservations").mock(
        return_value=httpx.Response(status, json={"message": WORDS}))
    with pytest.raises(kind) as failed:
        client.decode(client.request("GET", "/reservations", patient=False),
                      "GET /reservations")
    assert WORDS in str(failed.value), "a command run by hand prints what the platform says"
    assert own_words(failed.value) == without


def test_an_error_that_quotes_nothing_is_read_as_it_is() -> None:
    assert own_words(BackendError("network error talking to fake (ConnectError)")) == (
        "network error talking to fake (ConnectError)")
    assert own_words(KeyError("x")) == "'x'"
    marked = quoting(BackendError, "beds24 API error on GET /bookings", f": {WORDS}")
    assert str(marked) == f"beds24 API error on GET /bookings: {WORDS}"
    assert own_words(marked) == "beds24 API error on GET /bookings"


# -------------------------------------------------------------- the lines of a sync


def answering(backend: FakeBackend, client: ApiClient, monkeypatch) -> None:
    """The list of reservations comes from the shared client, as with a real backend."""

    def listing(start: date, end: date, *, modified_since: datetime | None = None) -> list:
        client.call("GET", "/reservations")
        return []

    monkeypatch.setattr(backend, "list_reservations", listing)


def test_a_step_that_fails_is_reported_without_the_platforms_words(
        router, client, store, vault, config, monkeypatch) -> None:
    router.get(f"{BASE}/reservations").mock(
        return_value=httpx.Response(500, json={"message": WORDS}))
    backend = FakeBackend()
    answering(backend, client, monkeypatch)
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.errors == [
        f"reservations: {SERVER_ERROR}. Nothing is lost: the next run retries.",
        f"messages: {SERVER_ERROR}. Nothing is lost: the next run retries."]
    assert store.get_meta(LAST_ERROR_KEY, "fake") == report.errors[0]


def test_what_stops_a_run_keeps_its_advice_and_loses_the_platforms_words(
        router, client, store, vault, config, monkeypatch) -> None:
    router.get(f"{BASE}/reservations").mock(
        return_value=httpx.Response(403, json={"message": WORDS}))
    backend = FakeBackend()
    answering(backend, client, monkeypatch)
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.errors == [MAY_NOT_READ]
    assert store.get_meta(LAST_ERROR_KEY, "fake") == MAY_NOT_READ


def test_the_reason_kept_with_a_picture_holds_no_words_of_the_platform(
        store, vault, config) -> None:
    """`rentalkit docs check` prints that reason in a report that is passed on."""
    backend = FakeBackend()
    backend.reservations = [make_reservation(
        "1", "HMSYNTH001", arrival=config.today() + timedelta(days=1),
        departure=config.today() + timedelta(days=3))]
    backend.threads["1"] = [Message(
        backend="fake", id="m1", reservation_id="1", sender=Sender.guest, body="my ID",
        sent_at=datetime(2027, 3, 1, 9, 0, tzinfo=UTC),
        attachments=[Attachment(backend="fake", message_id="m1")])]

    def refused(attachment: Attachment) -> bytes:
        raise quoting(BackendError, "fake API error on GET /bookings/messages", f": {WORDS}")

    backend.fetch_attachment = refused  # type: ignore[method-assign]
    sync_all(backend, store, vault, config, reader=nothing_to_read)
    (row,) = store.thread_attachments("HMSYNTH001")
    assert row.error == "fake API error on GET /bookings/messages"


# -------------------------------------------- the job, the Overview and a command by hand


@pytest.fixture
def commands(tmp_path, monkeypatch, client):
    path = tmp_path / "config.toml"
    path.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(path))
    monkeypatch.setenv("COLUMNS", "400")
    assert load_config().db_path
    backend = FakeBackend()
    answering(backend, client, monkeypatch)
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    runner = CliRunner()

    def run(*args: str) -> tuple[int, str]:
        result = runner.invoke(cli.app, list(args))
        return result.exit_code, " ".join(result.output.split())

    return run


def test_the_log_of_the_scheduled_job_holds_no_words_of_the_platform(router, commands) -> None:
    """The help of `rentalkit sync` says that its log holds no guest data."""
    router.get(f"{BASE}/reservations").mock(
        return_value=httpx.Response(500, json={"message": WORDS}))
    code, text = commands("sync", "--all")
    assert code == 1
    assert f"error: reservations: {SERVER_ERROR}. Nothing is lost: the next run retries." in text
    assert "Muller" not in text

    code, text = commands("reservations", "sync")
    assert code == 1 and f"error: {SERVER_ERROR} ({WORDS})" in text, (
        "run by hand, the command says what the platform answered")


PASSWORD = "correct horse battery"


def test_the_overview_and_the_log_of_the_web_scheduler_hold_no_words_of_the_platform(
        router, client, tmp_path, monkeypatch, caplog) -> None:
    router.get(f"{BASE}/reservations").mock(
        return_value=httpx.Response(403, json={"message": WORDS}))
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = FakeBackend()
    state = WebState(config, secrets, backend)
    pages = TestClient(create_app(state), follow_redirects=False)

    def csrf(page: str) -> str:
        return re.search(r'name="csrf" value="([^"]+)"', pages.get(page).text).group(1)

    pages.post("/login", data={"csrf": csrf("/login"), "password": PASSWORD})
    answering(backend, client, monkeypatch)
    with caplog.at_level("INFO", logger="rentalkit.web"):
        web_app.log_report(state.run_sync())
    assert f"sync error: {MAY_NOT_READ}" in caplog.text and "Muller" not in caplog.text
    page = html.unescape(" ".join(pages.get("/").text.split()))
    assert f"The last sync had an error: {MAY_NOT_READ}" in page and "Muller" not in page

    assert pages.post("/sync", data={"csrf": csrf("/")}).status_code == 303
    page = html.unescape(" ".join(pages.get("/").text.split()))
    assert MAY_NOT_READ in page and "Muller" not in page


# ------------------------------ reasons an earlier version kept with a picture

# The earlier version kept the whole text of an error as the reason, with the words of
# the platform's answer that the text quoted, cut at 200 characters.
OLD_WORDS = "Zed Marker-Guest wrote: my passport number is X1234567"
QUOTED = {  # message id: (the reason as it was kept, what is left of it)
    "9001": (f"beds24 API error: HTTP 500 on GET /bookings/messages ({OLD_WORDS})",
             "beds24 API error: HTTP 500 on GET /bookings/messages"),
    "9002": (f"beds24 API error on GET /bookings/messages: {OLD_WORDS}",
             "beds24 API error on GET /bookings/messages"),
    "9003": ((f"beds24 API error: HTTP 404 on GET /bookings/messages ({OLD_WORDS}; "
              f"{OLD_WORDS}; {OLD_WORDS}; {OLD_WORDS}")[:200],
             "beds24 API error: HTTP 404 on GET /bookings/messages"),
}
# This package's own sentences, and reasons that quote nothing: left as they are.
OWN = [
    "attachment download failed with HTTP 500 (message 9003)",
    "the link of message 9003 answered HTTP 403: it has expired or was withdrawn",
    "what came back is a web page, not a picture or a PDF: the link has probably expired or "
    "needs a login",
    "network error talking to beds24 (ReadTimeout)",
    "the conversation could not be read again (BackendError)",
    "beds24 returned a non-JSON response on GET /bookings/messages",
    "beds24 API error: HTTP 500 on GET /bookings/messages",
    "beds24 API error on GET /bookings/messages",
    "recorded while beds24 was the channel manager, which is no longer asked",
    None,
]


def kept_by_an_earlier_version(store: Store, today: date) -> None:
    """One stay whose conversation announces a picture for each reason above, missed
    with that reason on record, as the earlier version left it."""
    stay = make_reservation("1", "HMSYNTH001", arrival=today - timedelta(days=40),
                            departure=today - timedelta(days=36), name="Zed Marker-Guest")
    store.upsert_reservations([stay])
    reasons = [(key, old) for key, (old, _) in QUOTED.items()]
    reasons += [(f"own{n}", text) for n, text in enumerate(OWN)]
    store.upsert_messages(stay, [
        Message(backend="fake", id=key, reservation_id="1", sender=Sender.guest, body="my ID",
                sent_at=datetime(2027, 1, 20, 9, 0, tzinfo=UTC),
                attachments=[Attachment(backend="fake", message_id=key)])
        for key, _ in reasons])
    for key, text in reasons:
        store._db.execute(
            "UPDATE attachments SET status = ?, attempts = 8, error = ? WHERE message_id = ?",
            ("dismissed" if key == "9002" else "missed", text, key))
    store._db.commit()


def reasons_on_record(store: Store) -> dict[str, str | None]:
    return {row.message_id: row.error for row in store.thread_attachments("HMSYNTH001")}


def test_a_reason_an_earlier_version_kept_loses_the_platforms_words_at_the_next_start(
        tmp_path) -> None:
    """A missed picture is not tried again, so nothing else would ever rewrite its
    reason, and `docs check` prints it in a report that is passed on."""
    path = tmp_path / "rentalkit.db"
    store = Store(path)
    kept_by_an_earlier_version(store, date(2027, 3, 1))
    assert OLD_WORDS in reasons_on_record(store)["9001"]
    store.close()

    store = Store(path)  # the first start after the update
    after = reasons_on_record(store)
    assert {key: after[key] for key in QUOTED} == {key: left for key, (_, left) in QUOTED.items()}
    assert [after[f"own{n}"] for n in range(len(OWN))] == OWN, "nothing else is touched"
    assert {(row.status, row.attempts) for row in store.thread_attachments("HMSYNTH001")} == {
        ("missed", 8), ("dismissed", 8)}, "state and tries are as they were"
    (record,) = store.audit_actions("documents.reasons")
    assert record["detail"] == {"count": 3}, "a count: the old text is written nowhere"
    assert "Marker" not in str(store.audit_log(50))
    store.close()

    store = Store(path)
    assert reasons_on_record(store) == after
    assert len(store.audit_actions("documents.reasons")) == 1, "done once, then nothing to do"
    store.close()


def test_docs_check_prints_no_words_an_earlier_version_kept_with_a_picture(commands) -> None:
    """The README calls that report safe to pass on: where the platform answered with an
    error, it gives the HTTP status and not the platform's own words."""
    config = load_config()
    store = Store(config.db_path)
    kept_by_an_earlier_version(store, config.today())
    store.close()
    for command in (("docs", "check"), ("docs", "check", "--reservation", "HMSYNTH001"),
                    ("messages", "show", "HMSYNTH001")):
        code, text = commands(*command)
        assert code == 0, text
        assert "X1234567" not in text and "wrote:" not in text, command
    code, text = commands("docs", "check")
    assert ("message 9001 #0: missed, 8 tries, no link; reason: beds24 API error: HTTP 500 on "
            "GET /bookings/messages -") in text
    assert ("message 9002 #0: dismissed, 8 tries, no link; reason: beds24 API error on GET "
            "/bookings/messages Fields in ") in text
    assert "reason: attachment download failed with HTTP 500 (message 9003)" in text


def test_the_pages_show_no_words_an_earlier_version_kept_with_a_picture(
        tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    store = Store(config.db_path)
    kept_by_an_earlier_version(store, config.today())
    store.close()
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    pages = TestClient(create_app(WebState(config, secrets, FakeBackend())),
                       follow_redirects=False)
    token = re.search(r'name="csrf" value="([^"]+)"', pages.get("/login").text).group(1)
    pages.post("/login", data={"csrf": token, "password": PASSWORD})
    for address in ("/documents", "/messages/HMSYNTH001"):
        page = html.unescape(" ".join(pages.get(address).text.split()))
        assert "beds24 API error: HTTP 500 on GET /bookings/messages" in page, address
        assert "X1234567" not in page and "wrote:" not in page, address


# ------------------------------------------------------ the buttons for the pictures


def pictures_site(tmp_path, monkeypatch):
    """One coming stay whose conversation holds a picture that is not handed out, so
    that each of the three buttons has a conversation to read again."""
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = FakeBackend()
    today = config.today()
    backend.reservations = [make_reservation(
        "1", "HMSYNTH001", arrival=today + timedelta(days=1), departure=today + timedelta(days=3))]
    backend.threads["1"] = [Message(
        backend="fake", id="m1", reservation_id="1", sender=Sender.guest, body="my ID",
        sent_at=datetime(2027, 3, 1, 9, 0, tzinfo=UTC),
        attachments=[Attachment(backend="fake", message_id="m1")])]
    pages = TestClient(create_app(WebState(config, secrets, backend)), follow_redirects=False)

    def csrf(page: str) -> str:
        return re.search(r'name="csrf" value="([^"]+)"', pages.get(page).text).group(1)

    pages.post("/login", data={"csrf": csrf("/login"), "password": PASSWORD})
    assert pages.post("/sync", data={"csrf": csrf("/")}).status_code == 303
    return pages, backend, csrf


@pytest.mark.parametrize(("status", "without"), [
    (401, "fake rejected the credentials (HTTP 401) on GET /reservations/1/messages. Store "
          "new ones with `rentalkit auth setup`."),
    (403, "fake accepts the credentials but does not let them do this (HTTP 403 on GET "
          "/reservations/1/messages). Create credentials that may read this and store them "
          "with `rentalkit auth setup`."),
])
def test_the_error_page_of_a_picture_button_holds_no_words_of_the_platform(
        router, client, tmp_path, monkeypatch, status, without) -> None:
    """A reading that ends the run is said as a sync says it: the status, the request and
    the advice. What the platform wrote about a conversation is not put on a page."""
    router.get(f"{BASE}/reservations/1/messages").mock(
        return_value=httpx.Response(status, json={"message": WORDS}))
    pages, backend, csrf = pictures_site(tmp_path, monkeypatch)
    monkeypatch.setattr(backend, "list_messages", lambda reservation_id: client.call(
        "GET", f"/reservations/{reservation_id}/messages"))
    for button in ("/documents/retry", "/documents/past", "/messages/HMSYNTH001/attachments"):
        answer = pages.post(button, data={"csrf": csrf("/documents")})
        page = html.unescape(" ".join(answer.text.split()))
        assert answer.status_code == 502, button
        assert without in page and "Muller" not in page, button
        again = pages.post("/sync", data={"csrf": csrf("/documents")})
        assert again.status_code == 303, f"{button} must give the sync lock back"
        assert "A sync is already running" not in html.unescape(pages.get("/").text), button


def test_the_error_page_of_a_refused_reply_still_says_why(
        router, client, tmp_path, monkeypatch) -> None:
    """Only the platform knows why it refused a write: that stays on the page."""
    why = "The body may not be greater than 2000 characters."
    router.post(f"{BASE}/reservations/1/messages").mock(
        return_value=httpx.Response(422, json={"errors": {"body": [why]}}))
    pages, backend, csrf = pictures_site(tmp_path, monkeypatch)
    monkeypatch.setattr(backend, "send_message", lambda reservation_id, body: client.call(
        "POST", f"/reservations/{reservation_id}/messages", json={"body": body}))
    answer = pages.post("/messages/HMSYNTH001/send",
                        data={"csrf": csrf("/documents"), "body": "x" * 2100})
    assert answer.status_code == 502
    assert f"HTTP 422 on POST /reservations/1/messages ({why})" in html.unescape(answer.text)
