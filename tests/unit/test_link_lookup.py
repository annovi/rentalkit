"""The check of an attachment link before it is fetched: what its host name leads to,
and the spellings of an address that get past a check of the name alone.

No test asks a real name server: the look-up is a function of its own, and here the
answers are made up.
"""

from __future__ import annotations

import socket

import httpx
import pytest
import respx

from rentalkit.backends import http
from rentalkit.backends.http import ApiClient, unsafe_link
from rentalkit.backends.http import resolve_host as real_lookup
from rentalkit.errors import AttachmentUnavailableError

FILE = "https://files.example.invalid/a/picture.jpg"
JPG = b"\xff\xd8\xff" + b"synthetic"
PUBLIC, PUBLIC_V6 = "8.8.8.8", "2001:4860:4860::8888"
PRIVATE = "the link points to a private address"
ODD = "the link gives its address in a short or hexadecimal form"


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture
def client() -> ApiClient:
    return ApiClient(backend="fake", base_url="https://api.example.invalid", sleep=lambda _: None)


@pytest.fixture
def names(monkeypatch):
    """What the name server answers, by host name, and every name it was asked for."""
    answers: dict[str, list[str]] = {}
    asked: list[str] = []

    def lookup(host: str) -> list[str]:
        asked.append(host)
        return answers.get(host, [])

    monkeypatch.setattr(http, "resolve_host", lookup)
    return answers, asked


@pytest.mark.parametrize("addresses", [
    ["192.168.1.20"], ["10.0.0.7"], ["127.0.0.1"], ["::1"], ["169.254.169.254"],
    ["fe80::1%en0"], ["fd12:3456:789a::1"], ["0.0.0.0"],
    [PUBLIC, "10.0.0.7"],  # one address of the own network among public ones is enough
    ["no address at all"],  # what cannot be read is not taken to be public
])
def test_a_name_that_leads_into_the_own_network_is_refused(names, addresses) -> None:
    answers, asked = names
    answers["pictures.example.invalid"] = addresses
    assert unsafe_link("https://pictures.example.invalid/x.jpg") == PRIVATE
    assert asked == ["pictures.example.invalid"]


def test_a_name_that_leads_to_public_addresses_passes(names) -> None:
    answers, asked = names
    answers["files.example.invalid"] = [PUBLIC, PUBLIC_V6]
    assert unsafe_link(FILE) is None
    assert unsafe_link("https://FILES.example.invalid.:8443/x") is None
    assert asked == ["files.example.invalid"] * 2, "asked without the dot, in small letters"


def test_a_name_that_cannot_be_looked_up_is_let_through(names) -> None:
    """The request then fails by itself, as a network error that is tried again."""
    _, asked = names
    assert unsafe_link("https://nowhere.example.invalid/x.jpg") is None
    assert asked == ["nowhere.example.invalid"]


@pytest.mark.parametrize("target", [
    "https://localhost./a.jpg", "https://printer.local./a.jpg", "https://nas./a.jpg",
    "https://127.0.0.1./a.jpg", "https://192.168.1.1./a.jpg",
])
def test_a_dot_at_the_end_does_not_hide_a_private_name(names, target) -> None:
    _, asked = names
    assert unsafe_link(target) == PRIVATE
    assert asked == [], "refused by its name: nothing is looked up"


@pytest.mark.parametrize("target", [
    "https://127.1/a.jpg", "https://10.1/a.jpg", "https://192.168.1/a.jpg",
    "https://0x7f.0.0.1/a.jpg", "https://0x7f.1/a.jpg", "https://0177.0.0.1/a.jpg",
    "https://127.1./a.jpg", "https://8.8/a.jpg",
])
def test_a_short_or_hexadecimal_spelling_of_an_address_is_refused(names, target) -> None:
    """The system reads `127.1` as 127.0.0.1. No file server is given like that."""
    _, asked = names
    assert unsafe_link(target) == ODD
    assert asked == []


@pytest.mark.parametrize("target", [
    "https://2130706433/a.jpg", "https://017700000001/a.jpg", "https://0x7f000001/a.jpg"])
def test_an_address_written_as_one_number_is_refused(names, target) -> None:
    assert unsafe_link(target) is not None
    assert names[1] == []


def test_addresses_written_in_full_are_judged_as_before(names) -> None:
    _, asked = names
    assert unsafe_link("https://8.8.8.8/x") is None
    assert unsafe_link(f"https://[{PUBLIC_V6}]/x") is None
    assert unsafe_link("https://10.0.0.5:8443/a.jpg") == PRIVATE
    assert unsafe_link("https://[::1]/a.jpg") == PRIVATE
    assert asked == [], "an address needs no look-up"


def test_the_first_link_is_not_requested_when_its_name_leads_home(router, client, names) -> None:
    answers, _ = names
    answers["files.example.invalid"] = ["192.168.1.20"]
    with pytest.raises(AttachmentUnavailableError, match="attachment not fetched: " + PRIVATE):
        client.download(FILE)
    assert len(router.calls) == 0


@pytest.mark.parametrize(("target", "why"), [
    ("https://cdn.example.invalid/real.jpg", PRIVATE),
    ("https://127.1/real.jpg", ODD),
    ("https://localhost./real.jpg", PRIVATE),
])
def test_every_redirect_is_checked_the_same_way(router, client, names, target, why) -> None:
    answers, asked = names
    answers["files.example.invalid"] = [PUBLIC]
    answers["cdn.example.invalid"] = [PUBLIC, "10.0.0.5"]
    router.get(FILE).mock(return_value=httpx.Response(302, headers={"location": target}))
    with pytest.raises(AttachmentUnavailableError, match="attachment not fetched: " + why):
        client.download(FILE)
    assert len(router.calls) == 1, "only the public address was contacted"
    assert asked[0] == "files.example.invalid"


def test_a_redirect_to_a_public_name_is_followed(router, client, names) -> None:
    answers, asked = names
    answers["files.example.invalid"] = [PUBLIC]
    answers["cdn.example.invalid"] = [PUBLIC_V6]
    router.get(FILE).mock(return_value=httpx.Response(
        302, headers={"location": "https://cdn.example.invalid/real.jpg"}))
    router.get("https://cdn.example.invalid/real.jpg").mock(
        return_value=httpx.Response(200, content=JPG))
    assert client.download(FILE).content == JPG
    assert asked == ["files.example.invalid", "cdn.example.invalid"]


def test_the_look_up_gives_the_addresses_or_none(monkeypatch) -> None:
    def found(host, port, **kwargs):
        assert (host, port, kwargs) == ("files.example.invalid", None,
                                        {"type": socket.SOCK_STREAM})
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 0)),
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (PUBLIC_V6, 0, 0, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", found)
    assert real_lookup("files.example.invalid") == [PUBLIC, PUBLIC_V6]

    def unknown(host, port, **kwargs):
        raise socket.gaierror(8, "nodename nor servname provided, or not known")

    monkeypatch.setattr(socket, "getaddrinfo", unknown)
    assert real_lookup("nowhere.example.invalid") == []

    def odd(host, port, **kwargs):
        raise UnicodeError("label empty or too long")

    monkeypatch.setattr(socket, "getaddrinfo", odd)
    assert real_lookup("a..example.invalid") == []


def test_no_test_asks_a_real_name_server(monkeypatch) -> None:
    """The look-up is replaced for every test (tests/conftest.py)."""
    def real(*args, **kwargs):
        raise AssertionError("a test asked the name server")

    monkeypatch.setattr(socket, "getaddrinfo", real)
    assert http.resolve_host is not real_lookup
    assert unsafe_link(FILE) is None
    assert unsafe_link("https://a0.example.invalid/im/x?y=1") is None
