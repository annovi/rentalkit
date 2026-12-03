"""Every route of the web interface that changes something needs a login and the token
of the session (CSRF). The list is built from the app's own routes, so a route that is
added later is checked here without anybody having to remember it.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from rentalkit.config import Config
from rentalkit.models import Message, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import PNG, FakeBackend, make_reservation

PASSWORD = "correct horse battery"
# How a session begins and ends: no login is needed for these two, only the token.
OPEN = {"/login", "/logout"}
READING = {"GET", "HEAD", "OPTIONS"}
# What stands in the place holders of a route. A name that is not known here gets "1".
VALUES = {"key": "HMSYNTH001", "guest_id": "1", "doc_id": "1"}
FORM = {"body": "x", "text": "x", "profile": "x", "name": "x", "value": "x"}


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = FakeBackend()
    arrival = config.today() + timedelta(days=10)
    backend.reservations = [make_reservation("1", "HMSYNTH001", arrival=arrival,
                                             departure=arrival + timedelta(days=4))]
    backend.threads["1"] = [Message(backend="fake", id="m1", reservation_id="1",
                                    sender=Sender.guest, body="hello",
                                    sent_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC))]
    client = TestClient(create_app(WebState(config, secrets, backend)), follow_redirects=False)
    return client, backend


def token(client: TestClient, page: str = "/login") -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', client.get(page).text)
    assert match, f"no CSRF field on {page}"
    return match.group(1)


def login(client: TestClient) -> str:
    response = client.post("/login", data={"csrf": token(client), "password": PASSWORD})
    assert response.status_code == 303 and response.headers["location"] == "/"
    return token(client, "/")


def writes(client: TestClient) -> list[tuple[str, str]]:
    """(method, path) of every route that is not a reading, place holders filled in."""
    found = set()
    for route in client.app.routes:
        for method in set(getattr(route, "methods", None) or ()) - READING:
            path = re.sub(r"\{(\w+)[^}]*\}", lambda m: VALUES.get(m.group(1), "1"), route.path)
            found.add((method, path))
    return sorted(found)


def guarded(client: TestClient) -> list[tuple[str, str]]:
    return [(method, path) for method, path in writes(client) if path not in OPEN]


def untouched(backend: FakeBackend) -> bool:
    return not (backend.sent or backend.price_writes or backend.read or backend.logged_in)


def test_the_list_holds_the_routes_of_the_app(web) -> None:
    client, _ = web
    paths = {path for _, path in guarded(client)}
    assert len(paths) > 20
    assert {"/sync", "/prices/apply", "/messages/HMSYNTH001/send", "/messages/HMSYNTH001/read",
            "/messages/HMSYNTH001/preview", "/messages/HMSYNTH001/attachments",
            "/documents/retry", "/documents/dismiss", "/exports/install", "/exports/value",
            "/guests/HMSYNTH001/1/delete"} <= paths
    assert {path for _, path in writes(client)} >= OPEN


def test_every_write_needs_a_login(web) -> None:
    """A visitor who was never logged in has a session and a token of its own (the login
    page hands them out). The token alone must not be enough."""
    client, backend = web
    csrf = token(client)
    for method, path in guarded(client):
        for body in ({"data": {**FORM, "csrf": csrf}},
                     {"data": {"csrf": csrf}, "files": {"files": ("id.png", PNG, "image/png")}}):
            response = client.request(method, path, **body)
            assert response.status_code == 303, (method, path, response.status_code)
            assert response.headers["location"] == "/login", (method, path)
    assert untouched(backend)


def test_every_write_needs_the_token_of_the_session(web) -> None:
    client, backend = web
    foreign = token(TestClient(client.app))  # the token of somebody else's session
    login(client)
    for method, path in guarded(client):
        for body in ({"data": FORM}, {"data": {**FORM, "csrf": "forged"}},
                     {"data": {**FORM, "csrf": foreign}},
                     {"files": {"files": ("id.png", PNG, "image/png")}}):
            response = client.request(method, path, **body)
            assert response.status_code == 403, (method, path, sorted(body))
    assert untouched(backend)


def test_a_token_kept_from_a_session_that_is_gone_gets_the_login_page(web) -> None:
    """After a logout (here: the cookie is gone) the old token gets exactly the redirect
    to the login page, on every route."""
    client, backend = web
    csrf = login(client)
    client.cookies.clear()
    for method, path in guarded(client):
        response = client.request(method, path, data={**FORM, "csrf": csrf},
                                  files={"files": ("id.png", PNG, "image/png")})
        assert response.status_code == 303 and response.headers["location"] == "/login", (
            method, path, response.status_code)
    assert untouched(backend)


def test_logging_in_and_out_need_the_token(web) -> None:
    client, _ = web
    client.get("/login")
    assert client.post("/login", data={"password": PASSWORD}).status_code == 403
    assert client.post("/login", data={"password": PASSWORD, "csrf": "forged"}).status_code == 403
    assert client.get("/").status_code == 303, "not logged in by that"
    login(client)
    assert client.post("/logout").status_code == 403
    assert client.post("/logout", data={"csrf": "forged"}).status_code == 403
    assert client.get("/").status_code == 200, "still logged in"
