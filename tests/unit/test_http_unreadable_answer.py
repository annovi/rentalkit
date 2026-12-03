"""An answer that arrives and cannot be read: its body says it is compressed and is not.

The request is behind the client and there is nothing to show for it. For a write that
is the same as an answer that was lost on the way: it may have been carried out, so the
error must say so, as a clean error and not as a stack trace. A reading is simply tried
again.

No real network: the transport is mocked. The body is handed over as a stream, so it is
decoded inside the client, as it is on a real connection.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
import respx

from rentalkit.backends.http import ApiClient
from rentalkit.errors import BackendError, WriteError

BASE = "https://api.example.invalid"


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture
def client() -> ApiClient:
    return ApiClient(backend="fake", base_url=BASE, sleep=lambda _: None)


def unreadable(status: int) -> Callable[[httpx.Request], httpx.Response]:
    """Answers with a body that is announced as gzip and is not."""

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"content-encoding": "gzip"},
                              stream=httpx.ByteStream(b"this is not gzip"))

    return answer


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_a_write_whose_answer_cannot_be_read_may_have_been_carried_out(
        router, client, method) -> None:
    route = router.route(method=method, url=f"{BASE}/things").mock(side_effect=unreadable(202))
    with pytest.raises(WriteError) as failed:
        client.call(method, "/things", json={"a": 1})
    assert str(failed.value) == (
        "network error talking to fake (DecodingError). The request had been sent and may "
        "have been carried out: look on fake before you repeat it.")
    assert route.call_count == 1, "a write is never repeated by the client"


def test_a_reading_whose_answer_cannot_be_read_is_tried_again_and_is_a_plain_error(
        router, client) -> None:
    route = router.get(f"{BASE}/things").mock(side_effect=unreadable(200))
    with pytest.raises(BackendError) as failed:
        client.call("GET", "/things")
    assert str(failed.value) == "network error talking to fake (DecodingError)"
    assert not isinstance(failed.value, WriteError), "a reading changes nothing"
    assert route.call_count == 5


def test_a_reading_that_can_be_read_at_the_second_try_is_returned(router, client) -> None:
    answers = iter([unreadable(200), lambda request: httpx.Response(200, json={"ok": True})])
    route = router.get(f"{BASE}/things").mock(side_effect=lambda request: next(answers)(request))
    assert client.call("GET", "/things") == {"ok": True}
    assert route.call_count == 2
