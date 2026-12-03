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
    the minute and is refused. Nothing is wrong with the picture, and the reason kept
    with it says so."""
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
    assert result.failed == [row.message_id] and result.missed == [] and h.sleeps == []
    assert (row.status, row.attempts) == ("pending", 1)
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
