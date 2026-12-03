"""With the real Hospitable adapter and a mocked platform: what is kept with a picture
when the limit on readings refuses one, and a file too large to be downloaded."""

from __future__ import annotations

import httpx
import pytest
import respx

from rentalkit.backends import http
from rentalkit.services import documents
from rentalkit.services.documents import Vault
from tests.fakes import PNG, make_reservation

from .harness import HospitableHarness, ok

HOSP = HospitableHarness.base
PICTURE = "https://files.example.invalid/synthetic/id.png"


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


@pytest.fixture
def stay(store):
    reservation = make_reservation(HospitableHarness.r1_id, "HMSYNTH001", backend="hospitable")
    store.upsert_reservations([reservation])
    return reservation


def test_a_reading_refused_for_the_limit_of_one_conversation_is_kept_as_that(
    router, store, vault, stay
) -> None:
    """Two commands run close together: the second reads the conversation again within
    the minute and is refused. Nothing is wrong with the picture: the reason kept with
    it says so, and none of its tries is used."""
    h = HospitableHarness()
    router.get(f"{HOSP}/reservations/{h.r1_id}/messages").mock(side_effect=[
        ok("hospitable", "messages.json"),
        httpx.Response(429, json={"message": "Too Many Attempts."}),
        ok("hospitable", "messages.json"),
    ])
    file = router.get(PICTURE).mock(return_value=httpx.Response(200, content=PNG))
    now = [1000.0]
    backend = h.backend(clock=lambda: now[0])
    store.upsert_messages(stay, backend.list_messages(h.r1_id), attachments=True)

    now[0] += 40
    result = documents.sync_documents(backend, store, vault)
    (row,) = store.thread_attachments("HMSYNTH001")
    assert (result.later, result.failed, result.missed) == (1, [], []) and h.sleeps == []
    assert (row.status, row.attempts) == ("pending", 0)
    assert row.error == ("the platform allows two readings of a conversation a minute; it is "
                         "read again at the next run")
    assert file.call_count == 0, "a link handed out earlier is not tried"
    assert documents.describe(row) == f"not downloaded yet (last try: {row.error})"

    now[0] += 1200  # the next scheduled run
    assert documents.sync_documents(backend, store, vault).stored == 1
    (row,) = store.thread_attachments("HMSYNTH001")
    assert row.status == "stored" and file.call_count == 1


def test_a_file_over_the_size_limit_is_read_once_whatever_link_comes_later(
    router, store, vault, stay, monkeypatch
) -> None:
    monkeypatch.setattr(http, "MAX_DOWNLOAD_BYTES", 1000)
    h = HospitableHarness()
    handed_out: list[str] = []

    def conversation(request: httpx.Request) -> httpx.Response:
        # Every reading hands out another link to the same file.
        handed_out.append(f"https://files.example.invalid/big?signature={len(handed_out)}")
        return httpx.Response(200, json={"data": [{
            "platform": "airbnb", "platform_id": "8100", "reservation_id": h.r1_id,
            "sender_type": "guest", "body": "", "created_at": "2027-03-01T10:07:00Z",
            "attachments": [{"type": "image", "url": handed_out[-1]}]}]})

    router.get(f"{HOSP}/reservations/{h.r1_id}/messages").mock(side_effect=conversation)
    big = router.get(url__regex=r"https://files\.example\.invalid/big.*").mock(
        return_value=httpx.Response(200, content=b"\xff\xd8\xff" + b"x" * 2000))
    now = [1000.0]
    backend = h.backend(clock=lambda: now[0])

    for _ in range(7):  # scheduled runs, half an hour apart
        thread = backend.list_messages(h.r1_id)
        store.upsert_messages(stay, thread, attachments=True)
        fresh = {(a.message_id, a.index): a for m in thread for a in m.attachments}
        result = documents.sync_documents(backend, store, vault, fresh=fresh)
        now[0] += 1800
    assert len(handed_out) == 7 and big.call_count == 1, "read up to the limit once"
    (row,) = store.thread_attachments("HMSYNTH001")
    assert (row.status, row.attempts) == ("ignored", 1)
    assert row.error == "the file is larger than the 50 MB that are downloaded"
    assert result.missed == [] and result.failed == [], "nothing is left to report or retry"
    assert documents.describe(row) == (
        "not downloaded: the file is larger than the 50 MB that are downloaded")

    # Asking by hand does not read it again either.
    documents.sync_documents(backend, store, vault, retry_missed=True, past=True)
    now[0] += 1800
    documents.fetch_thread(backend, store, vault, stay)
    assert big.call_count == 1
    assert store.thread_attachments("HMSYNTH001")[0].status == "ignored"


def new_link_at_every_reading(router, h: HospitableHarness) -> tuple[list[str], respx.Route]:
    """The platform hands out another link to the same picture at every reading it
    answers. Returns the links handed out, and the route of the conversation."""
    handed_out: list[str] = []

    def conversation(request: httpx.Request) -> httpx.Response:
        handed_out.append(f"https://files.example.invalid/id.png?n={len(handed_out) + 1}")
        return httpx.Response(200, json={"data": [{
            "platform": "airbnb", "platform_id": "8200", "reservation_id": h.r1_id,
            "sender_type": "guest", "body": "Here is my ID",
            "created_at": "2027-03-01T10:07:00Z",
            "attachments": [{"type": "image", "url": handed_out[-1]}]}]})

    route = router.get(f"{HOSP}/reservations/{h.r1_id}/messages").mock(side_effect=conversation)
    return handed_out, route


def asked_with(file: respx.Route) -> list[str]:
    """The links the file was asked for with, in order: what follows the "?"."""
    return [str(call.request.url).rsplit("?", 1)[-1] for call in file.calls]


WEB_PAGE = httpx.Response(200, content=b"<html><body>Please log in</body></html>",
                          headers={"content-type": "text/html"})


def test_a_link_that_answers_with_a_web_page_gets_the_link_of_a_new_reading(
    router, store, vault, stay
) -> None:
    """The link the sync has just read answers HTTP 200 with a login page. The adapter
    gives a reading that is seconds old again, and cannot tell a web page from a file:
    the download step has to end that reuse, or its second try asks for the very link
    that has just failed and the picture is given up after three links, not five."""
    h = HospitableHarness()
    handed_out, readings = new_link_at_every_reading(router, h)
    file = router.get(url__startswith="https://files.example.invalid/id.png").mock(
        return_value=WEB_PAGE)
    now = [1000.0]
    backend = h.backend(clock=lambda: now[0])
    seen: list[tuple[int, list[str], int]] = []
    for _ in range(3):  # scheduled runs, twenty minutes apart
        before = (readings.call_count, file.call_count)
        thread = backend.list_messages(h.r1_id)  # what the sync of the messages does
        store.upsert_messages(stay, thread, attachments=True)
        fresh = {(a.message_id, a.index): a for m in thread for a in m.attachments}
        now[0] += 2  # the downloads begin two seconds after the reading
        result = documents.sync_documents(backend, store, vault, fresh=fresh)
        (row,) = store.thread_attachments("HMSYNTH001")
        seen.append((readings.call_count - before[0], asked_with(file)[before[1]:],
                     row.attempts))
        assert (row.status, result.missed) == ("missed", ["airbnb-8200"])
        now[0] += 1200
    assert seen == [(2, ["n=1", "n=2"], 2), (2, ["n=3", "n=4"], 4), (1, ["n=5"], 5)], \
        "five tries, each with a link of its own"
    assert row.error == ("what came back is a web page, not a picture or a PDF: the link "
                         "has probably expired or needs a login")
    assert h.sleeps == []


def test_the_pictures_of_one_stay_are_tried_with_a_second_link_after_a_web_page(
    router, store, vault, stay
) -> None:
    """`docs sync --reservation` and the button on the conversation page: the reading is
    always a moment old when the download begins."""
    h = HospitableHarness()
    handed_out, readings = new_link_at_every_reading(router, h)
    file = router.get(url__startswith="https://files.example.invalid/id.png").mock(
        side_effect=[WEB_PAGE, httpx.Response(200, content=PNG)])
    backend = h.backend(clock=lambda: 1000.0)
    result = documents.fetch_thread(backend, store, vault, stay)
    assert readings.call_count == 2 and asked_with(file) == ["n=1", "n=2"]
    assert (result.stored, result.missed) == (1, [])


def test_a_reading_whose_links_work_is_still_given_again_for_a_moment(
    router, store, vault, stay
) -> None:
    """Only a link that gave no file ends the reuse of a reading."""
    h = HospitableHarness()
    handed_out, readings = new_link_at_every_reading(router, h)
    file = router.get(url__startswith="https://files.example.invalid/id.png").mock(
        return_value=httpx.Response(200, content=PNG))
    now = [1000.0]
    backend = h.backend(clock=lambda: now[0])
    thread = backend.list_messages(h.r1_id)
    store.upsert_messages(stay, thread, attachments=True)
    fresh = {(a.message_id, a.index): a for m in thread for a in m.attachments}
    assert documents.sync_documents(backend, store, vault, fresh=fresh).stored == 1
    now[0] += 5
    backend.list_messages(h.r1_id)
    assert readings.call_count == 1 and asked_with(file) == ["n=1"]
