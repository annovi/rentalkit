"""What the shared client says when a request fails, and which kind of error it raises.

A write whose answer was lost may have been carried out; a refused permission is not a
rejected token; a rejected token names the remedy and not the command that checks it.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from rentalkit.backends.http import ApiClient
from rentalkit.errors import AuthError, BackendError, WriteError

BASE = "https://api.example.invalid"
PLAIN = "network error talking to fake"
MAYBE = ("The request had been sent and may have been carried out: look on fake before you "
         "repeat it.")


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture
def client() -> ApiClient:
    return ApiClient(backend="fake", base_url=BASE, sleep=lambda _: None)


@pytest.mark.parametrize("lost", [httpx.ReadTimeout, httpx.ReadError, httpx.WriteTimeout,
                                  httpx.RemoteProtocolError])
@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_a_write_whose_answer_was_lost_may_have_been_carried_out(router, client, method, lost):
    route = router.route(method=method, url=f"{BASE}/things").mock(side_effect=lost("gone"))
    with pytest.raises(WriteError) as failed:
        client.call(method, "/things", json={"a": 1})
    assert str(failed.value) == f"{PLAIN} ({lost.__name__}). {MAYBE}"
    assert route.call_count == 1, "a write is never repeated by the client"


@pytest.mark.parametrize("unsent", [httpx.ConnectError, httpx.ConnectTimeout,
                                    httpx.PoolTimeout, httpx.UnsupportedProtocol])
def test_a_write_that_never_left_is_a_plain_network_error(router, client, unsent):
    route = router.post(f"{BASE}/things").mock(side_effect=unsent("no connection"))
    with pytest.raises(BackendError) as failed:
        client.call("POST", "/things", json={"a": 1})
    assert str(failed.value) == f"{PLAIN} ({unsent.__name__})"
    assert not isinstance(failed.value, WriteError), "nothing reached the platform"
    assert route.call_count == 1


def test_a_reading_that_fails_is_tried_again_and_changes_nothing(router, client):
    route = router.get(f"{BASE}/things").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(BackendError) as failed:
        client.call("GET", "/things")
    assert str(failed.value) == f"{PLAIN} (ReadTimeout)"
    assert not isinstance(failed.value, WriteError)
    assert route.call_count == 5


def test_a_refused_permission_is_not_called_rejected_credentials(router, client):
    refusal = httpx.Response(403, json={"message": "This action is unauthorized."})
    router.put(f"{BASE}/calendar").mock(return_value=refusal)
    with pytest.raises(AuthError) as refused:
        client.call("PUT", "/calendar", json={})
    text = str(refused.value)
    assert text == (
        "fake accepts the credentials but does not let them do this (HTTP 403 on PUT /calendar "
        "(This action is unauthorized.)). A write needs credentials with write access: "
        "create them and store them with `rentalkit auth setup`.")
    assert "rejected" not in text and "auth status" not in text
    assert not isinstance(refused.value, WriteError), "a refusal: nothing was done"

    router.get(f"{BASE}/properties").mock(return_value=refusal)
    with pytest.raises(AuthError) as refused:
        client.call("GET", "/properties")
    assert str(refused.value) == (
        "fake accepts the credentials but does not let them do this (HTTP 403 on GET "
        "/properties (This action is unauthorized.)). Create credentials that may read this "
        "and store them with `rentalkit auth setup`.")


def test_rejected_credentials_name_the_remedy_and_not_the_check(router, client):
    router.get(f"{BASE}/properties").mock(
        return_value=httpx.Response(401, json={"message": "Unauthenticated."}))
    with pytest.raises(AuthError) as rejected:
        client.call("GET", "/properties")
    assert str(rejected.value) == (
        "fake rejected the credentials (HTTP 401) on GET /properties (Unauthenticated.). "
        "Store new ones with `rentalkit auth setup`.")
    assert "auth status" not in str(rejected.value)


def test_only_a_refusal_says_that_a_write_was_not_carried_out(router, client):
    """A refusal (4xx) is a plain error: nothing was done. A failure on the platform's
    side, or a success that cannot be read, leaves open what became of the write."""
    router.put(f"{BASE}/calendar").mock(
        return_value=httpx.Response(422, json={"reason_phrase": "The calendar is restricted"}))
    with pytest.raises(BackendError, match=r"HTTP 422 on PUT /calendar \(The calendar") as no:
        client.call("PUT", "/calendar", json={})
    assert not isinstance(no.value, WriteError)

    router.put(f"{BASE}/calendar").mock(return_value=httpx.Response(500, text="oops"))
    with pytest.raises(WriteError) as failed:
        client.call("PUT", "/calendar", json={})
    assert str(failed.value) == "fake API error: HTTP 500 on PUT /calendar"

    router.put(f"{BASE}/calendar").mock(return_value=httpx.Response(202, text="<html>ok</html>"))
    with pytest.raises(WriteError) as unread:
        client.call("PUT", "/calendar", json={})
    assert str(unread.value) == (
        "fake returned a non-JSON response on PUT /calendar (HTTP 202). The request may have "
        "been carried out: look on fake before you repeat it.")


def test_a_reading_that_fails_on_the_platform_is_never_a_write_error(router, client):
    router.get(f"{BASE}/things").mock(return_value=httpx.Response(503, text="later"))
    with pytest.raises(BackendError, match="HTTP 503 on GET /things") as failed:
        client.call("GET", "/things")
    assert not isinstance(failed.value, WriteError)
    router.get(f"{BASE}/things").mock(return_value=httpx.Response(200, text="<html>"))
    with pytest.raises(BackendError) as unread:
        client.call("GET", "/things")
    assert str(unread.value) == "fake returned a non-JSON response on GET /things"
    assert not isinstance(unread.value, WriteError)
