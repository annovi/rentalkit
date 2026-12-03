"""Downloading an attachment link: what is followed, what is sent, what is refused."""

from __future__ import annotations

import httpx
import pytest
import respx

from rentalkit.backends import http
from rentalkit.backends.http import ApiClient, unsafe_link
from rentalkit.errors import AttachmentUnavailableError, BackendError

FILE = "https://files.example.invalid/a/picture.jpg"
JPG = b"\xff\xd8\xff" + b"synthetic"


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture
def client() -> ApiClient:
    return ApiClient(backend="fake", base_url="https://api.example.invalid", sleep=lambda _: None)


def test_a_link_is_fetched_without_the_api_credentials(router, client) -> None:
    route = router.get(FILE).mock(return_value=httpx.Response(
        200, content=JPG, headers={"content-type": "image/jpeg"}))
    answer = client.download(FILE)
    assert (answer.status_code, answer.content, answer.content_type, answer.host) == (
        200, JPG, "image/jpeg", "files.example.invalid")
    sent = route.calls.last.request.headers
    assert "authorization" not in sent and "rentalkit" in sent["user-agent"]
    assert sent["accept"].startswith("image/")


def test_a_redirect_is_followed_and_extra_headers_stay_with_the_first_host(router, client):
    first = router.get(FILE).mock(return_value=httpx.Response(
        302, headers={"location": "https://cdn.example.invalid/real.jpg"}))
    second = router.get("https://cdn.example.invalid/real.jpg").mock(
        return_value=httpx.Response(200, content=JPG))
    answer = client.download(FILE, headers={"Authorization": "Bearer secret"})
    assert answer.content == JPG and answer.host == "cdn.example.invalid"
    assert first.calls.last.request.headers["authorization"] == "Bearer secret"
    assert "authorization" not in second.calls.last.request.headers, \
        "a credential never follows a redirect to another host"

    router.get("https://loop.example.invalid/x").mock(return_value=httpx.Response(
        302, headers={"location": "https://loop.example.invalid/x"}))
    with pytest.raises(BackendError, match="too many redirects"):
        client.download("https://loop.example.invalid/x")


@pytest.mark.parametrize("target", [
    "http://files.example.invalid/a.jpg",
    "https://localhost/a.jpg",
    "https://nas/a.jpg",
    "https://printer.local/a.jpg",
    "https://192.168.1.1/a.jpg",
    "https://10.0.0.5:8443/a.jpg",
    "https://127.0.0.1/a.jpg",
    "https://[::1]/a.jpg",
    "https://169.254.169.254/latest/meta-data",
    "ftp://files.example.invalid/a.jpg",
    "file:///etc/passwd",
])
def test_only_public_https_links_are_followed(router, client, target) -> None:
    assert unsafe_link(target) is not None
    with pytest.raises(AttachmentUnavailableError, match="attachment not fetched"):
        client.download(target)
    router.get(FILE).mock(return_value=httpx.Response(302, headers={"location": target}))
    with pytest.raises(AttachmentUnavailableError):
        client.download(FILE)
    assert len(router.calls) == 1, "only the public address was contacted"


def test_something_that_is_no_address_is_refused(router, client) -> None:
    for target in ("not a link", "", "https://", "//files.example.invalid/a.jpg"):
        assert unsafe_link(target) is not None, target
        with pytest.raises(AttachmentUnavailableError):
            client.download(target)
    assert len(router.calls) == 0


def test_public_addresses_pass() -> None:
    for target in (FILE, "https://a0.example.com/im/x?y=1", "https://8.8.8.8/x",
                   "https://EXAMPLE.org:8443/x"):
        assert unsafe_link(target) is None, target


def test_reading_stops_at_the_size_limit(router, client, monkeypatch) -> None:
    monkeypatch.setattr(http, "MAX_DOWNLOAD_BYTES", 10)
    router.get(FILE).mock(return_value=httpx.Response(200, content=b"x" * 11))
    with pytest.raises(AttachmentUnavailableError, match="larger than the 50 MB"):
        client.download(FILE)  # final: asking again would only read as much once more
    router.get(FILE).mock(return_value=httpx.Response(200, content=b"x" * 10))
    assert len(client.download(FILE).content) == 10


def test_a_network_problem_is_a_clean_error(router, client) -> None:
    router.get(FILE).mock(side_effect=httpx.ConnectTimeout("slow"))
    with pytest.raises(BackendError, match=r"network error downloading an attachment "
                                           r"\(ConnectTimeout\)") as failed:
        client.download(FILE)
    assert not isinstance(failed.value, AttachmentUnavailableError), "this one is retried"
    router.get(FILE).mock(return_value=httpx.Response(403, content=b"<html>no</html>"))
    assert client.download(FILE).status_code == 403, "the caller decides what a status means"
