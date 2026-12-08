"""The button "Update now": what is asked of the updater, what is kept, and what the
Overview says before and after. No Docker and no network: the request is a function
handed in. All values are invented.
"""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from rentalkit.config import Config
from rentalkit.errors import ConfigError, RentalkitError
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan, update
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import FakeBackend

OLD, NEW = "a" * 40, "b" * 40
URL = "http://updater:8080/v1/update"
AT = datetime(2026, 12, 8, 20, 15, tzinfo=UTC)
PASSWORD = "correct horse battery"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    token = tmp_path / "update.token"
    token.write_text("synthetic-update-token\n")
    monkeypatch.setenv(update.URL_ENV, URL)
    monkeypatch.setenv(update.TOKEN_FILE_ENV, str(token))
    monkeypatch.delenv(update.TOKEN_ENV, raising=False)
    monkeypatch.setenv(update.REVISION_ENV, OLD)
    path = tmp_path / "r.db"
    return Store(path), lambda: Store(path)


def answering(status: int, seen: list | None = None):
    def post(url, *, headers, timeout):
        if seen is not None:
            seen.append((url, headers, timeout))
        return httpx.Response(status, json={"summary": {"updated": 0}})
    return post


def test_nothing_is_set_up_without_the_address(monkeypatch) -> None:
    monkeypatch.delenv(update.URL_ENV, raising=False)
    monkeypatch.delenv(update.REVISION_ENV, raising=False)
    store = Store(":memory:")
    assert update.updater() is None
    found = update.status(store)
    assert not found.can_update and found.revision == "unknown" and found.line == ""
    assert "not set up" in found.problem
    with pytest.raises(RentalkitError, match="not set up"):
        update.start(store, lambda: store)


def test_an_address_without_a_token_is_said(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(update.URL_ENV, URL)
    monkeypatch.delenv(update.TOKEN_ENV, raising=False)
    monkeypatch.setenv(update.TOKEN_FILE_ENV, str(tmp_path / "missing"))
    with pytest.raises(ConfigError, match="cannot read the update token file"):
        update.updater()
    found = update.status(Store(":memory:"))
    assert not found.can_update and "cannot read the update token file" in found.problem
    monkeypatch.delenv(update.TOKEN_FILE_ENV)
    with pytest.raises(ConfigError, match="no token was given"):
        update.updater()
    monkeypatch.setenv(update.TOKEN_ENV, "synthetic")
    assert update.updater() == update.Updater(URL, "synthetic")


def test_the_updater_is_asked_with_the_token_and_the_answer_is_kept(setup) -> None:
    store, open_store = setup
    seen: list = []
    update.start(store, open_store, post=answering(200, seen), background=False,
                 now=lambda: AT)
    assert seen == [(URL, {"Authorization": "Bearer synthetic-update-token"},
                     update.TIMEOUT_SECONDS)]
    kept = json.loads(store.get_meta(update.META_KEY))
    assert kept == {"at": "2026-12-08T20:15:00+00:00", "from": OLD, "boot": update.BOOT,
                    "state": "newest", "detail": ""}
    found = update.status(store, now=lambda: AT)
    assert found.can_update and found.revision == "aaaaaaa"
    assert found.line == "Checked on 2026-12-08 20:15: this is the newest image."


@pytest.mark.parametrize(("status", "said"), [
    (401, "the updater refused the token (HTTP 401)"),
    (429, "the updater is busy with an update already (HTTP 429)"),
    (503, "the updater answered HTTP 503"),
])
def test_a_refusal_is_said_by_its_status_only(setup, status, said) -> None:
    store, open_store = setup
    update.start(store, open_store, post=answering(status), background=False, now=lambda: AT)
    found = update.status(store, now=lambda: AT)
    assert found.kind == "warn"
    assert found.line == f"The update asked on 2026-12-08 20:15 did not work: {said}."


def test_an_updater_that_is_not_there_is_said(setup) -> None:
    store, open_store = setup

    def nobody(url, *, headers, timeout):
        raise httpx.ConnectError("synthetic-update-token must not be quoted")

    update.start(store, open_store, post=nobody, background=False, now=lambda: AT)
    line = update.status(store, now=lambda: AT).line
    assert "the updater could not be reached" in line and "synthetic" not in line


def test_the_container_that_starts_after_it_says_that_it_is_new(setup, monkeypatch) -> None:
    """The request never comes back when this container is the one replaced: what was
    kept before it is what the new one reads."""
    store, open_store = setup

    def replaced(url, *, headers, timeout):
        raise SystemExit  # the program is stopped while it waits

    with pytest.raises(SystemExit):
        update.start(store, open_store, post=replaced, background=False, now=lambda: AT)
    soon = lambda: AT + timedelta(minutes=2)  # noqa: E731
    waiting = update.status(store, now=soon)
    assert waiting.kind == "ok" and "An update was asked on 2026-12-08 20:15" in waiting.line
    with pytest.raises(RentalkitError, match="still on its way"):
        update.start(store, open_store, post=answering(200), background=False, now=soon)
    late = update.status(store, now=lambda: AT + timedelta(minutes=20))
    assert late.kind == "warn" and "has not finished" in late.line
    # The new container: another start of the program, from another image.
    monkeypatch.setattr(update, "BOOT", "another-start")
    monkeypatch.setenv(update.REVISION_ENV, NEW)
    found = update.status(store, now=soon)
    assert found.revision == "bbbbbbb" and found.kind == "ok"
    assert found.line == "Updated on 2026-12-08 20:15: from aaaaaaa to bbbbbbb."
    # Started again from the same image, or from one without a stamp.
    monkeypatch.setenv(update.REVISION_ENV, OLD)
    assert "with the same version (aaaaaaa)" in update.status(store, now=soon).line
    # After a start the earlier request is over: a new one can be made.
    update.start(store, open_store, post=answering(200), background=False, now=soon)


def test_the_time_is_shown_at_the_property(setup) -> None:
    from zoneinfo import ZoneInfo

    store, open_store = setup
    update.start(store, open_store, post=answering(200), background=False, now=lambda: AT)
    assert "2026-12-08 21:15" in update.status(store, tz=ZoneInfo("Europe/Paris")).line


# ------------------------------------------------------------------------------ page


def token(text: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', text)
    assert match, "no field csrf on the page"
    return match.group(1)


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    monkeypatch.delenv(update.URL_ENV, raising=False)
    monkeypatch.setenv(update.REVISION_ENV, OLD)
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    found = TestClient(create_app(WebState(config, secrets, FakeBackend())),
                       follow_redirects=False)
    response = found.post("/login", data={"csrf": token(found.get("/login").text),
                                          "password": PASSWORD})
    assert response.status_code == 303
    return found


def shown(client: TestClient) -> str:
    response = client.get("/")
    assert response.status_code == 200, response.text
    body = response.text[response.text.index("<main"):]
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", body)).split())


def test_the_overview_shows_the_version_and_no_button_without_an_updater(client) -> None:
    said = shown(client)
    assert "Version: aaaaaaa · Updating from here is not set up" in said
    assert "Update now" not in said
    refused = client.post("/update", data={"csrf": token(client.get("/").text)})
    assert refused.status_code == 400


def test_the_button_asks_the_updater(client, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(update.URL_ENV, URL)
    monkeypatch.setenv(update.TOKEN_ENV, "synthetic-update-token")
    asked: list = []
    monkeypatch.setattr(update.httpx, "post", answering(200, asked))
    monkeypatch.setattr(update.threading, "Thread", lambda target, **_: type(
        "Now", (), {"start": lambda self: target()})())
    page = client.get("/").text
    assert "Update now" in page and 'action="/update"' in page
    assert client.post("/update").status_code == 403 and asked == []
    done = client.post("/update", data={"csrf": token(page)})
    assert done.status_code == 303 and done.headers["location"] == "/"
    assert [call[0] for call in asked] == [URL]
    said = shown(client)
    assert "The updater was asked for the newest image" in said
    assert "this is the newest image" in said and "synthetic-update-token" not in said
