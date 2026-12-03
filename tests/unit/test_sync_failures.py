"""What a sync does and says when something cannot be read: it leaves a platform that
does not answer alone, keeps the reason of each failure, counts what it stored before it
was stopped, and leaves its first error where the Overview shows it."""

from __future__ import annotations

import html
import logging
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
from rentalkit.errors import AuthError, BackendError, RateLimitError
from rentalkit.models import Attachment, Message, Reservation, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan, messages
from rentalkit.services.documents import Vault
from rentalkit.services.sync import LAST_ERROR_KEY, LAST_SYNC_KEY, sync_all
from rentalkit.web import WebState, create_app, set_password
from rentalkit.web import app as web_app
from tests.fakes import PNG, FakeBackend, make_reservation

TODAY = date(2027, 3, 1)
# What a platform may put into its answer: it must never reach a log or a report.
PLATFORM_WORDS = "Example Muller wrote: the code is 4711"
REJECTED = ("fake rejected the credentials (HTTP 401) on GET /reservations/3/messages. "
            "Check `rentalkit auth status`.")


def booked(count: int, today: date = TODAY) -> list[Reservation]:
    """Bookings 1 to `count`, arriving one after the other from tomorrow on."""
    return [make_reservation(str(n), f"HMSYNTH{n:03}", arrival=today + timedelta(days=n),
                             departure=today + timedelta(days=n + 2))
            for n in range(1, count + 1)]


def hello(reservation_id: str, *, picture: bool = False) -> list[Message]:
    name = f"m{reservation_id}"
    attachments = [Attachment(backend="fake", message_id=name, inline_data=PNG)] if picture else []
    return [Message(backend="fake", id=name, reservation_id=reservation_id, sender=Sender.guest,
                    sent_at=datetime(2027, 3, 1, 9, 0, tzinfo=UTC), body="Hello",
                    attachments=attachments)]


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


@pytest.fixture
def vault(config, secrets) -> Vault:
    return Vault(config.docs_dir, secrets)


# ------------------------------------------------- a platform that does not answer


def test_after_three_failures_in_a_row_the_other_conversations_are_left_for_the_next_run(
        store, caplog) -> None:
    backend = FakeBackend()
    backend.reservations = booked(11)
    asked = failing(backend, {str(n): server_error(str(n)) for n in range(1, 12)})
    with caplog.at_level(logging.WARNING, logger="rentalkit.messages"):
        result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert asked == ["1", "2", "3", "11"], (
        "three in a row, then one from the other end: each try costs minutes when the "
        "platform is down")
    assert result.threads == 0 and result.gave_up
    assert result.failed == ["1", "2", "3", "11", *(str(n) for n in range(4, 11))]
    assert [result.reasons[n] for n in ("1", "2", "3", "11")] == ["HTTP 500"] * 4
    assert {result.reasons[str(n)] for n in range(4, 11)} == {
        "not tried: the platform does not answer; the next run retries"}
    assert "HTTP 500" in caplog.text and "7 conversation(s) not tried" in caplog.text
    assert result.failures() == (
        "HTTP 500 (reservations HMSYNTH001, HMSYNTH002, HMSYNTH003, HMSYNTH011); not tried: "
        "the platform does not answer; the next run retries (7 conversations)")
    assert PLATFORM_WORDS not in caplog.text and "Muller" not in str(result.reasons)


def test_failures_that_are_not_in_a_row_stop_nothing(store) -> None:
    backend = FakeBackend()
    backend.reservations = booked(8)
    asked = failing(backend, {n: server_error(n) for n in ("1", "2", "4", "5", "7")})
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert asked == [str(n) for n in range(1, 9)]
    assert result.threads == 3 and result.failed == ["1", "2", "4", "5", "7"]
    assert set(result.reasons.values()) == {"HTTP 500"}


def refused(reservation_id: str) -> BackendError:
    """What the client raises when a conversation is read again too soon."""
    return BackendError(
        "fake takes no more requests of this kind for the moment (HTTP 429 on GET "
        f"/reservations/{reservation_id}/messages ({PLATFORM_WORDS})): try again in a minute")


def test_conversations_the_platform_refuses_by_themselves_do_not_stop_the_others(store) -> None:
    """Three bookings in a row whose conversation answers 404 at every run must not keep
    every conversation after them from being read, run after run."""
    backend = FakeBackend()
    backend.reservations = booked(8)
    asked = failing(backend, {n: server_error(n, 404) for n in ("1", "2", "3", "4")})
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert asked == [str(n) for n in range(1, 9)]
    assert result.threads == 4 and result.failed == ["1", "2", "3", "4"]
    assert set(result.reasons.values()) == {"HTTP 404"} and not result.gave_up


def test_read_again_too_soon_is_said_for_each_and_stops_nothing(store) -> None:
    """A sync started seconds after two other readings: every conversation is refused at
    once, which costs no waiting and says nothing about the platform being down."""
    backend = FakeBackend()
    backend.reservations = booked(8)
    asked = failing(backend, {str(n): refused(str(n)) for n in range(1, 8)})
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert asked == [str(n) for n in range(1, 9)] and result.threads == 1
    assert result.failures() == (
        "HTTP 429, read again too soon (reservations "
        + ", ".join(f"HMSYNTH00{n}" for n in range(1, 8)) + ")")


def test_only_failures_without_an_answer_count_towards_the_three(store) -> None:
    backend = FakeBackend()
    backend.reservations = booked(9)
    down = BackendError("network error talking to fake (ConnectTimeout)")
    asked = failing(backend, {"1": server_error("1"), "2": down, "3": server_error("3", 404),
                              "4": down, "5": server_error("5", 503), "6": down,
                              "7": down, "8": down, "9": down})
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert asked == ["1", "2", "3", "4", "5", "6", "9"], (
        "the 404 between them starts the count again; after three more, one from the other end")
    assert result.gave_up and [result.reasons[n] for n in ("7", "8")] == [
        "not tried: the platform does not answer; the next run retries"] * 2


def test_three_next_to_each_other_that_fail_for_good_do_not_stop_the_others(store) -> None:
    """Three bookings in a row whose conversations get no answer at every run (removed
    on the platform, say) must not keep the guests after them from being read: the one
    asked for from the other end of the list answers, so the reading goes on."""
    backend = FakeBackend()
    backend.reservations = booked(9)
    asked = failing(backend, {n: server_error(n, 503) for n in ("2", "3", "4")})
    for run in range(3):
        del asked[:]
        result = messages.sync_messages(backend, store, today=TODAY, days=30)
        assert asked == ["1", "2", "3", "4", "9", "5", "6", "7", "8"], f"run {run}"
        assert result.threads == 6 and not result.gave_up
        assert result.failed == ["2", "3", "4"]
    assert sorted(store.read_threads("fake")) == [
        f"HMSYNTH{n:03}" for n in (1, 5, 6, 7, 8, 9)]


def test_a_refusal_from_the_other_end_is_an_answer_too(store) -> None:
    """The conversation asked for from the other end is refused (a 404): the platform is
    there, so the reading goes on."""
    backend = FakeBackend()
    backend.reservations = booked(6)
    asked = failing(backend, {"1": server_error("1"), "2": server_error("2"),
                              "3": server_error("3"), "6": server_error("6", 404)})
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert asked == ["1", "2", "3", "6", "4", "5"]
    assert result.threads == 2 and not result.gave_up


def test_a_long_list_of_failures_names_a_few_and_counts_the_rest(store) -> None:
    """The line goes into a notice of the web interface and onto the Overview: every
    booking of two years by its id would not fit there."""
    backend = FakeBackend()
    backend.reservations = booked(40)
    failing(backend, {str(n): server_error(str(n), 404) for n in range(1, 31)})
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert result.threads == 10 and len(result.failed) == 30
    assert result.failures() == (
        "HTTP 404 (reservations "
        + ", ".join(f"HMSYNTH{n:03d}" for n in range(1, 11)) + " and 20 more)")


def test_the_run_goes_on_with_what_was_read(store, vault, config) -> None:
    today = config.today()
    backend = FakeBackend()
    backend.reservations = booked(9, today)
    backend.threads["1"] = hello("1", picture=True)
    backend.threads["2"] = hello("2")
    asked = failing(backend, {str(n): server_error(str(n), 502) for n in range(3, 10)})
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert asked == ["1", "2", "3", "4", "5", "9"]
    assert (report.threads, report.new_messages, report.documents_stored) == (2, 2, 1)
    assert report.errors == [
        "messages: 7 conversation(s) could not be read. Nothing is lost: the next run reads "
        "them again. HTTP 502 (reservations HMSYNTH003, HMSYNTH004, HMSYNTH005, HMSYNTH009); "
        "not tried: the platform does not answer; the next run retries (3 conversations)"]
    assert PLATFORM_WORDS not in str(report.errors)


def test_a_platform_that_stopped_answering_is_not_asked_again_for_a_waiting_picture(
        store, vault, config) -> None:
    """The documents step reads again the conversation of a picture that waits. Not in a
    run that has just given up on the conversations: each try costs minutes."""
    today = config.today()
    backend = FakeBackend()
    backend.reservations = booked(6, today)
    backend.threads["6"] = hello("6", picture=True)
    messages.sync_messages(backend, store, today=today, days=30)  # the picture is known
    down = {str(n): server_error(str(n), 503) for n in range(1, 7)}
    asked = failing(backend, down)
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert asked == ["1", "2", "3", "6"], (
        "three in a row and one from the other end, by the reading of the conversations: "
        "the download step asks for none")
    assert (report.documents_later, report.documents_failed) == (1, [])
    (row,) = store.thread_attachments("HMSYNTH006")
    assert (row.status, row.attempts) == ("pending", 0), "no try is used up"

    down.clear()  # the platform answers again
    assert sync_all(backend, store, vault, config, reader=nothing_to_read).ok
    assert store.thread_attachments("HMSYNTH006")[0].status == "stored", "the next run has it"


def test_giving_up_is_known_also_when_no_conversation_was_left(store, vault, config) -> None:
    """Three conversations and none gets an answer: there is nothing to list as not
    tried, and the platform still must not be asked again for the picture that waits."""
    today = config.today()
    backend = FakeBackend()
    backend.reservations = booked(3, today)
    backend.threads["3"] = hello("3", picture=True)
    messages.sync_messages(backend, store, today=today, days=30)
    asked = failing(backend, {str(n): server_error(str(n), 503) for n in range(1, 4)})
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert asked == ["1", "2", "3"] and report.documents_later == 1
    assert report.errors == [
        "messages: 3 conversation(s) could not be read. Nothing is lost: the next run reads "
        "them again. HTTP 503 (reservations HMSYNTH001, HMSYNTH002, HMSYNTH003)"]


def test_with_two_conversations_to_read_the_download_step_stops_asking_by_itself(
        store, vault, config) -> None:
    """Two conversations cannot fail three times in a row, so the reading does not give
    up, and the download step asks for the conversations of the pictures that wait. After
    three without an answer it stops asking too, and no picture loses a try: not those it
    did not ask for, and not the three it asked."""
    today = config.today()
    backend = FakeBackend()
    backend.reservations = booked(2, today)
    earlier = [make_reservation(str(n), f"HMSYNTH{n:03}", arrival=today - timedelta(days=200 + n),
                                departure=today - timedelta(days=198 + n))
               for n in range(11, 16)]
    store.upsert_reservations(earlier)
    for reservation in earlier:  # an earlier run came to know their pictures: they wait
        backend.threads[reservation.backend_id] = hello(reservation.backend_id, picture=True)
        store.upsert_messages(reservation, backend.threads[reservation.backend_id])
    down = {str(n): server_error(str(n), 503) for n in (1, 2, *range(11, 16))}
    asked = failing(backend, down)
    for _ in range(9):  # more runs than a picture has tries
        asked.clear()
        report = sync_all(backend, store, vault, config, reader=nothing_to_read)
        assert asked[:2] == ["1", "2"] and len(asked) == 5, \
            "the two of the reading, then three of the waiting pictures and no more"
        assert (report.documents_later, report.documents_failed) == (5, [])
    assert {(row.status, row.attempts) for row in store.attachments("fake", ["pending"])} == {
        ("pending", 0)}, "no try is used up"

    down.clear()  # the platform answers again
    assert sync_all(backend, store, vault, config, reader=nothing_to_read).ok
    assert store.attachments("fake", ["pending", "missed"]) == [], "the next run has them"


def a_picture_that_waits(backend: FakeBackend, store, today: date) -> list[str]:
    """Two bookings, the second with a picture that an earlier run came to know and did
    not store. Returns the list of the conversations asked for from here on."""
    backend.reservations = booked(2, today)
    backend.threads["2"] = hello("2", picture=True)
    messages.sync_messages(backend, store, today=today, days=30)
    return failing(backend, {})


def unlisted(backend: FakeBackend, error: BackendError) -> None:
    """Make the list of reservations fail this way."""
    def listing(start: date, end: date, **_: object) -> list[Reservation]:
        raise error

    backend.list_reservations = listing  # type: ignore[method-assign]


def test_when_not_even_the_list_gets_an_answer_no_conversation_is_asked_for(
        store, vault, config) -> None:
    """Nothing answers, so no conversation is chosen and none can fail three times in a
    row. The conversation of a picture that waits must not be asked for either: each try
    costs minutes, and uses up one of the tries that picture has."""
    backend = FakeBackend()
    asked = a_picture_that_waits(backend, store, config.today())
    unlisted(backend, BackendError("network error talking to fake (ConnectError)"))
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert asked == []
    assert (report.documents_later, report.documents_failed) == (1, [])
    (row,) = store.thread_attachments("HMSYNTH002")
    assert (row.status, row.attempts) == ("pending", 0), "no try is used up"
    assert report.errors == [
        "reservations: network error talking to fake (ConnectError). Nothing is lost: the "
        "next run retries.",
        "messages: network error talking to fake (ConnectError). Nothing is lost: the next "
        "run retries."]

    backend.list_reservations = FakeBackend.list_reservations.__get__(backend)
    assert sync_all(backend, store, vault, config, reader=nothing_to_read).ok
    assert store.thread_attachments("HMSYNTH002")[0].status == "stored", "the next run has it"


def test_a_list_the_platform_refuses_does_not_keep_a_waiting_picture_from_being_read(
        store, vault, config) -> None:
    """A refused request is an answer: the platform is there, and the conversation of the
    picture that waits is read again as in any other run."""
    backend = FakeBackend()
    asked = a_picture_that_waits(backend, store, config.today())
    unlisted(backend, BackendError("fake API error: HTTP 422 on GET /reservations"))
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert asked == ["2"] and report.documents_stored == 1


# ------------------------------------------------------------------- the reasons


@pytest.fixture
def api() -> ApiClient:
    return ApiClient(backend="fake", base_url="https://api.example.invalid",
                     sleep=lambda _: None)


def reason_of(api: ApiClient, *, patient: bool = True) -> str:
    """The reason kept for what the client raises on reading a conversation."""
    with pytest.raises(BackendError) as failed:
        api.call("GET", "/reservations/7/messages", patient=patient)
    return messages.failure_reason(failed.value)


def test_a_reason_is_built_from_the_status_and_the_class_never_from_the_platforms_words(
        api) -> None:
    said = {"message": f"{PLATFORM_WORDS} (HTTP 404)"}
    with respx.mock() as router:
        route = router.get("https://api.example.invalid/reservations/7/messages")
        route.mock(return_value=httpx.Response(502, json=said))
        assert reason_of(api) == "HTTP 502"
        route.mock(return_value=httpx.Response(404, json=said))
        assert reason_of(api) == "HTTP 404"
        route.mock(return_value=httpx.Response(429, json=said))
        assert reason_of(api, patient=False) == "HTTP 429, read again too soon"
        route.mock(side_effect=httpx.ConnectTimeout("slow"))
        assert reason_of(api) == "no usable answer (ConnectTimeout)"
        route.mock(return_value=httpx.Response(200, content=b"<html>maintenance</html>"))
        assert reason_of(api) == "no usable answer (JSONDecodeError)"
    assert messages.failure_reason(BackendError(PLATFORM_WORDS)) == \
        "no usable answer (BackendError)"


def test_the_error_line_gives_the_reason_and_says_that_the_next_run_retries(
        store, vault, config) -> None:
    backend = FakeBackend()
    backend.reservations = booked(3, config.today())
    failing(backend, {"2": server_error("2")})
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.threads == 2
    assert report.errors == [
        "messages: 1 conversation(s) could not be read. Nothing is lost: the next run reads "
        "them again. HTTP 500 (reservation HMSYNTH002)"]


def test_a_failed_reservation_list_says_that_the_next_run_retries(
        store, vault, config, monkeypatch) -> None:
    backend = FakeBackend()

    def down(start: date, end: date, *, modified_since: datetime | None = None) -> list:
        raise BackendError("fake API error: HTTP 500 on GET /reservations")

    monkeypatch.setattr(backend, "list_reservations", down)
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.errors == [
        "reservations: fake API error: HTTP 500 on GET /reservations. Nothing is lost: the "
        "next run retries.",
        "messages: fake API error: HTTP 500 on GET /reservations. Nothing is lost: the next "
        "run retries."]


def downloading_fails(config, error: Exception) -> FakeBackend:
    """One booking with a picture, on a platform whose downloads fail this way."""
    backend = FakeBackend()
    backend.reservations = booked(1, config.today())
    backend.threads["1"] = hello("1", picture=True)

    def download(attachment: Attachment) -> bytes:
        raise error

    backend.fetch_attachment = download  # type: ignore[method-assign]
    return backend


def test_a_rate_limit_while_downloading_says_that_the_next_run_retries(
        store, vault, config) -> None:
    """The run goes on after it, so the line does not say that the run stopped; like the
    other lines about the platform it says that there is nothing to do."""
    backend = downloading_fails(
        config, RateLimitError("fake is still rate limiting after 4 retries"))
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert (report.threads, report.new_messages) == (1, 1)
    assert report.errors == ["documents: fake is still rate limiting after 4 retries. Nothing "
                             "is lost: the next run retries."]
    assert store.thread_attachments("HMSYNTH001")[0].status == "pending"

    del backend.fetch_attachment  # the platform takes requests again
    assert sync_all(backend, store, vault, config, reader=nothing_to_read).ok
    assert store.thread_attachments("HMSYNTH001")[0].status == "stored", "the next run has it"


def test_a_token_rejected_while_downloading_is_not_said_to_mend_itself(
        store, vault, config) -> None:
    report = sync_all(downloading_fails(config, AuthError(REJECTED)), store, vault, config,
                      reader=nothing_to_read)
    assert report.errors == [f"documents: {REJECTED}"], "the next run would fail the same way"


# --------------------------------------------------- a run that is stopped half-way


def stopped_at_the_third(config, error: Exception) -> FakeBackend:
    backend = FakeBackend()
    backend.reservations = booked(5, config.today())
    backend.threads["1"] = hello("1", picture=True)
    backend.threads["2"] = hello("2")
    failing(backend, {"3": error})
    return backend


def test_a_run_stopped_by_a_rate_limit_reports_what_it_had_stored(
        store, vault, config) -> None:
    backend = stopped_at_the_third(
        config, RateLimitError("fake is still rate limiting after 4 retries"))
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert (report.threads, report.new_messages) == (2, 2)
    assert [m.id for m in store.thread("HMSYNTH001")] == ["m1"]
    assert report.errors == ["fake is still rate limiting after 4 retries. The run stopped "
                             "there. Nothing is lost: the next run goes on."]
    assert report.documents_stored == 0, "told to slow down: nothing more is asked for"
    assert " error reservations=5 threads=2 new_messages=2 " in store.get_meta(
        LAST_SYNC_KEY, "fake")


def test_a_run_stopped_by_a_rejected_token_reports_what_it_had_stored(
        store, vault, config) -> None:
    backend = stopped_at_the_third(config, AuthError(REJECTED))
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert (report.threads, report.new_messages) == (2, 2)
    assert report.errors == [REJECTED]


def test_conversations_that_failed_before_the_stop_are_reported_with_it(
        store, vault, config) -> None:
    backend = FakeBackend()
    backend.reservations = booked(4, config.today())
    failing(backend, {"2": server_error("2"), "3": AuthError(REJECTED)})
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.threads == 1
    assert report.errors[0] == REJECTED, "what stopped the run comes first"
    assert "1 conversation(s) could not be read" in report.errors[1]
    assert "HTTP 500 (reservation HMSYNTH002)" in report.errors[1]


# -------------------------------------------- the first error line, for the Overview


def test_the_first_error_of_a_run_is_kept_until_a_good_run(store, vault, config) -> None:
    backend = stopped_at_the_third(config, AuthError(REJECTED))
    sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert store.get_meta(LAST_ERROR_KEY, "fake") == REJECTED

    good = FakeBackend()
    good.reservations = booked(2, config.today())
    assert sync_all(good, store, vault, config, reader=nothing_to_read).ok
    assert store.get_meta(LAST_ERROR_KEY, "fake") == ""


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
    backend.reservations = booked(2, config.today())
    state = WebState(config, secrets, backend)
    client = TestClient(create_app(state), follow_redirects=False)

    def csrf(page: str) -> str:
        return re.search(r'name="csrf" value="([^"]+)"', client.get(page).text).group(1)

    client.post("/login", data={"csrf": csrf("/login"), "password": PASSWORD})
    return client, state, backend, csrf("/")


def overview(client: TestClient) -> str:
    return html.unescape(" ".join(client.get("/").text.split()))


def test_the_overview_shows_why_the_last_scheduled_run_failed(web, monkeypatch) -> None:
    client, state, backend, _ = web
    listing = backend.list_reservations

    def rejected(start: date, end: date, *, modified_since: datetime | None = None) -> list:
        raise AuthError("fake rejected the credentials (HTTP 401) on GET /reservations. "
                        "Check `rentalkit auth status`.")

    monkeypatch.setattr(backend, "list_reservations", rejected)
    assert not state.run_sync().ok  # as the scheduler runs it: nobody looks at a flash
    page = overview(client)
    assert "Last sync:" in page and " error reservations=0 " in page
    assert ("The last sync had an error: fake rejected the credentials (HTTP 401) on GET "
            "/reservations. Check `rentalkit auth status`.") in page

    monkeypatch.setattr(backend, "list_reservations", listing)
    assert state.run_sync().ok
    page = overview(client)
    assert " ok reservations=2 " in page and "The last sync had an error" not in page


def test_after_sync_now_the_error_is_shown_once(web, monkeypatch) -> None:
    client, _, backend, csrf = web
    failing(backend, {"1": server_error("1")})
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    line = "HTTP 500 (reservation HMSYNTH001)"
    first = overview(client)
    assert "Sync had errors" in first and first.count(line) == 1
    assert "The last sync had an error" not in first, "the notice above says it already"
    later = overview(client)
    assert "Sync had errors" not in later and later.count(line) == 1
    assert "The last sync had an error: messages: 1 conversation(s) could not be read" in later
    assert PLATFORM_WORDS not in first + later


def test_the_log_of_a_scheduled_run_names_the_commands_and_the_reasons(web, caplog) -> None:
    _, state, backend, _ = web
    backend.threads["1"] = [Message(
        backend="fake", id="m1", reservation_id="1", sender=Sender.guest, body="my ID",
        sent_at=datetime(2027, 3, 1, 9, 0, tzinfo=UTC),
        attachments=[Attachment(backend="fake", message_id="m1",
                                url="https://files.example.invalid/m1")])]
    failing(backend, {"2": server_error("2", 502)})
    with caplog.at_level(logging.INFO, logger="rentalkit.web"):
        web_app.log_report(state.run_sync())
    said = [record.getMessage() for record in caplog.records if record.name == "rentalkit.web"]
    assert said[0].startswith("scheduled sync FAILED reservations=2 threads=1 ")
    assert said[1:] == [
        "sync error: messages: 1 conversation(s) could not be read. Nothing is lost: the next "
        "run reads them again. HTTP 502 (reservation HMSYNTH002)",
        "missed attachments (message ids): m1. `rentalkit docs check` says why for each; "
        "`rentalkit docs sync --retry-missed` tries them again."]
    assert PLATFORM_WORDS not in caplog.text


def test_a_sync_right_after_other_readings_says_read_again_too_soon(
        store, vault, config) -> None:
    backend = FakeBackend()
    backend.reservations = booked(3, config.today())
    failing(backend, {"1": refused("1"), "2": refused("2")})
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.threads == 1
    assert report.errors == [
        "messages: 2 conversation(s) could not be read. Nothing is lost: the next run reads "
        "them again. HTTP 429, read again too soon (reservations HMSYNTH001, HMSYNTH002)"]


# ------------------------------------------------------------------ command line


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


def test_sync_all_names_the_commands_for_what_could_not_be_downloaded(commands) -> None:
    """Its log is what the owner reads: the remedy belongs into the line."""
    backend, run = commands
    backend.threads["1"] = [Message(
        backend="fake", id="m1", reservation_id="1", sender=Sender.guest, body="my ID",
        sent_at=datetime(2027, 3, 1, 9, 0, tzinfo=UTC),
        attachments=[Attachment(backend="fake", message_id="m1",
                                url="https://files.example.invalid/m1")])]
    code, text = run("sync", "--all")
    assert code == 0 and "documents_missed=1" in text
    assert ("missed attachments (message ids): m1. `rentalkit docs check` says why for each; "
            "`rentalkit docs sync --retry-missed` tries them again.") in text


def test_messages_sync_does_not_ask_a_platform_again_that_does_not_answer(commands) -> None:
    backend, run = commands
    backend.threads["3"] = hello("3", picture=True)
    fetch = backend.fetch_attachment

    def broken(attachment: Attachment) -> bytes:
        raise BackendError("fake API error: HTTP 500 on GET /files")

    backend.fetch_attachment = broken  # type: ignore[method-assign]
    code, text = run("messages", "sync")
    assert code == 0 and "1 failed (will retry)" in text  # the picture waits
    backend.fetch_attachment = fetch  # type: ignore[method-assign]

    down = {str(n): server_error(str(n), 503) for n in range(1, 4)}
    asked = failing(backend, down)
    code, text = run("messages", "sync")
    assert asked == ["1", "2", "3"], "the conversation of the picture is not asked for again"
    assert ("3 conversation(s) could not be read: HTTP 503 (reservations HMSYNTH001, "
            "HMSYNTH002, HMSYNTH003).") in text
    assert "1 attachment(s) wait for the next run" in text

    down.clear()
    assert "Documents: 1 stored" in run("messages", "sync")[1]


def test_the_commands_give_the_reason_of_a_conversation_that_failed(commands) -> None:
    backend, run = commands
    failing(backend, {"2": server_error("2", 503)})
    code, text = run("sync", "--all")
    assert code == 1 and "threads=2 " in text
    assert ("error: messages: 1 conversation(s) could not be read. Nothing is lost: the next "
            "run reads them again. HTTP 503 (reservation HMSYNTH002)") in text
    code, text = run("messages", "sync")
    assert code == 0 and "Synced 2 thread(s)" in text
    assert "1 conversation(s) could not be read: HTTP 503 (reservation HMSYNTH002)." in text
    assert "run the command again" in text
    assert PLATFORM_WORDS not in text
