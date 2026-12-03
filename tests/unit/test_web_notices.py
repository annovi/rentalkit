"""The notices of a page travel in the session cookie, and a browser drops a cookie
beyond 4096 bytes without a word. However much a run has to say, the cookie stays below
that: the first notices arrive, a long one is cut short, and a last one says that there
were more."""

from __future__ import annotations

import html
import re
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from rentalkit.config import Config
from rentalkit.errors import BackendError
from rentalkit.models import Message
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan
from rentalkit.services.sync import SyncReport
from rentalkit.web import WebState, create_app, set_password
from rentalkit.web import app as web_app
from tests.fakes import FakeBackend, make_reservation

PASSWORD = "correct horse battery"
COOKIE_LIMIT = 4096  # what a browser accepts for the name and the value of one cookie


def cookie_size(answer: Response) -> int:
    """The name and the value of the session cookie this answer sets."""
    header = answer.headers["set-cookie"]
    return len(header.split(";", 1)[0])


def booking(number: int, today: date) -> object:
    """A booking with an id as long as a platform's (36 characters)."""
    return make_reservation(f"0a1b2c3d-4e5f-4a6b-8c7d-{number:012}", f"HMSYNTH{number:03}",
                            arrival=today + timedelta(days=number),
                            departure=today + timedelta(days=number + 2))


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = FakeBackend()
    state = WebState(config, secrets, backend)
    client = TestClient(create_app(state), follow_redirects=False)

    def csrf(page: str) -> str:
        return re.search(r'name="csrf" value="([^"]+)"', client.get(page).text).group(1)

    client.post("/login", data={"csrf": csrf("/login"), "password": PASSWORD})
    return client, state, backend, csrf("/")


def overview(client: TestClient) -> str:
    return html.unescape(" ".join(client.get("/").text.split()))


@pytest.mark.parametrize("down", [60, 120, 400])
def test_sync_now_with_every_conversation_down_still_shows_its_notices(web, down) -> None:
    """Two years of bookings and a platform that answers no conversation: the notice
    names the few that were tried and counts the rest."""
    client, state, backend, csrf = web
    backend.reservations = [booking(n, state.config.today()) for n in range(1, down + 1)]

    def reading(reservation_id: str) -> list[Message]:
        raise BackendError(f"fake API error: HTTP 503 on GET /reservations/{reservation_id}"
                           "/messages")

    backend.list_messages = reading  # type: ignore[method-assign]
    answer = client.post("/sync", data={"csrf": csrf})
    assert answer.status_code == 303 and cookie_size(answer) < COOKIE_LIMIT
    page = overview(client)
    assert "Sync had errors" in page
    assert (f"messages: {down} conversation(s) could not be read. Nothing is lost: the next "
            "run reads them again. HTTP 503 (reservations ") in page
    assert f"the next run retries ({down - 4} conversations)" in page


def many_errors(count: int, length: int) -> SyncReport:
    report = SyncReport(started_at=datetime.now(UTC))
    report.errors = [f"step {n}: " + "x" * length for n in range(1, count + 1)]
    return report


def test_more_notices_than_fit_end_with_one_that_says_so(web, monkeypatch) -> None:
    client, state, _, csrf = web
    monkeypatch.setattr(state, "run_sync", lambda: many_errors(40, 180))
    answer = client.post("/sync", data={"csrf": csrf})
    assert cookie_size(answer) < COOKIE_LIMIT
    page = overview(client)
    assert "Sync had errors" in page and "step 1: xxx" in page, "the first ones arrive"
    assert "step 40: " not in page
    assert page.count(web_app.NO_ROOM) == 1, "said once, however many were left out"


def test_one_notice_longer_than_the_room_is_cut_short(web, monkeypatch) -> None:
    client, state, _, csrf = web
    monkeypatch.setattr(state, "run_sync", lambda: many_errors(1, 9000))
    answer = client.post("/sync", data={"csrf": csrf})
    assert cookie_size(answer) < COOKIE_LIMIT
    page = overview(client)
    assert "step 1: xxx" in page and web_app.CUT_SHORT.strip() in page
    assert "x" * 3000 not in page


def test_text_that_json_writes_longer_is_measured_as_the_cookie_holds_it(
        web, monkeypatch) -> None:
    """A letter outside ASCII takes six bytes in the cookie."""
    client, state, _, csrf = web
    report = SyncReport(started_at=datetime.now(UTC))
    report.errors = ["ä" * 700, "ö" * 700, "ü" * 700]
    monkeypatch.setattr(state, "run_sync", lambda: report)
    answer = client.post("/sync", data={"csrf": csrf})
    assert cookie_size(answer) < COOKIE_LIMIT
    assert "Sync had errors" in overview(client)


def test_a_few_ordinary_notices_arrive_as_they_are(web, monkeypatch) -> None:
    client, state, _, csrf = web
    monkeypatch.setattr(state, "run_sync", lambda: many_errors(3, 100))
    client.post("/sync", data={"csrf": csrf})
    page = overview(client)
    for n in (1, 2, 3):
        assert f"step {n}: " + "x" * 100 in page
    assert web_app.NO_ROOM not in page and web_app.CUT_SHORT.strip() not in page
