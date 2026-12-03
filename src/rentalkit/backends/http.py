"""Shared HTTP client: retries, 429 back-off, rate-limit tracking, header redaction.

Logging rule: method, path, status and redacted headers only. Never bodies or query
strings, which can hold guest data.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from .. import __version__
from ..errors import (
    AttachmentTooLargeError,
    AttachmentUnavailableError,
    AuthError,
    BackendError,
    RateLimitError,
    WriteError,
    quoting,
)
from ..models import RateLimitInfo

log = logging.getLogger("rentalkit.http")

# How the text of a rejected credential ends, and of one that is accepted and may not do
# what was asked. An adapter that goes on to say where a new one is made takes this
# sentence off, so that the remedy is named once.
STORE_NEW = "Store new ones with `rentalkit auth setup`."
MAY_NOT_READ = ("Create credentials that may read this and store them with `rentalkit auth "
                "setup`.")
MAY_NOT_WRITE = ("A write needs credentials with write access: create them and store them "
                 "with `rentalkit auth setup`.")

# Network errors that mean the request did not leave this machine.
_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
               httpx.UnsupportedProtocol)

REDACTED_HEADERS = frozenset(
    {"token", "refreshtoken", "code", "authorization", "x-api-key", "x-signature", "api-key",
     "hostex-access-token", "cookie", "set-cookie"}
)
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
MAX_DOWNLOAD_REDIRECTS = 5
# Some file servers refuse a client that does not look like a browser or says nothing
# about what it accepts.
DOWNLOAD_HEADERS = {
    "User-Agent": f"Mozilla/5.0 (compatible; rentalkit/{__version__})",
    "Accept": "image/*,application/pdf;q=0.9,*/*;q=0.8",
}
_PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".home.arpa")


@dataclass(frozen=True)
class Download:
    """What an attachment link answered."""

    status_code: int
    content: bytes
    content_type: str = ""
    host: str = ""  # the host that finally answered, after redirects


def resolve_host(host: str) -> list[str]:
    """The addresses a host name leads to, as this machine's resolver gives them; none
    when the name cannot be looked up. A function of its own so that the tests can put
    their own answers in its place: no test asks a real name server."""
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return [str(entry[4][0]) for entry in found]


def _public(address: str) -> bool:
    """Whether this is an address of the public internet. One that cannot be read is
    taken not to be."""
    try:
        return ipaddress.ip_address(address.split("%", 1)[0]).is_global
    except ValueError:
        return False


def _odd_spelling(host: str) -> bool:
    """Whether the system would read this host as an address although it is not written
    as four numbers: `127.1`, `0x7f.0.0.1` and the like, which no file server is given
    as, and which is how an address of the own network gets past a check of the name."""
    try:
        socket.inet_aton(host)
    except (OSError, ValueError):
        return False
    return True


def unsafe_link(url: str) -> str | None:
    """Why an attachment link must not be fetched, or None.

    The address arrives inside a conversation, so a stranger may have a say in it: only
    public https addresses are followed, never one of the machine's own network. A host
    given as a name is looked up, and refused when any address it leads to is not a
    public one. A name that cannot be looked up is let through: the request then fails
    by itself.

    What this does not cover: the name is looked up again when the connection is made,
    so a name server that gives a public address here and a private one a moment later
    is not caught. The link must still be https, and the certificate of whatever answers
    must be valid for the name.
    """
    private = "the link points to a private address"
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return "the link is not a valid address"
    if parts.scheme != "https" or not host:
        return "the link is not an https address"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        return None if address.is_global else private
    if _odd_spelling(host):
        return "the link gives its address in a short or hexadecimal form"
    if host == "localhost" or "." not in host or host.endswith(_PRIVATE_SUFFIXES):
        return private
    if not all(_public(found) for found in resolve_host(host)):
        return private
    return None


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        name: ("<redacted>" if name.lower() in REDACTED_HEADERS else value)
        for name, value in headers.items()
    }


def _default_retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


class ApiClient:
    def __init__(
        self,
        *,
        backend: str,
        base_url: str,
        auth: httpx.Auth | None = None,
        timeout: float = 30.0,
        max_retries: int = 4,
        max_wait: float = 310.0,
        sleep: Callable[[float], None] = time.sleep,
        rate_limit_parser: Callable[[httpx.Headers], RateLimitInfo | None] | None = None,
        retry_after: Callable[[httpx.Response], float | None] | None = None,
        retry_statuses: frozenset[int] | None = None,
        body_status: Callable[[httpx.Response], int | None] | None = None,
    ) -> None:
        """`retry_statuses`: the answers to a read that mean "try again"; by default
        every 5xx. A platform that reports a wrong request as a 500 names its own.

        `body_status`: for a platform that answers every request with HTTP 200 and says
        in the body what became of it: the status the answer stands for, or None where
        the HTTP status is the one. From there on the answer is treated as if it had
        come with that status (waiting on 429, trying a reading again, the errors)."""
        self.backend = backend
        self._retry_statuses = retry_statuses
        self._body_status = body_status
        self.rate_limit: RateLimitInfo | None = None
        self.last_headers: dict[str, str] = {}
        self._max_retries = max_retries
        self._max_wait = max_wait
        self._sleep = sleep
        self._parse_rate_limit = rate_limit_parser
        self._retry_after = retry_after or _default_retry_after
        self._timeout = timeout
        self._http = httpx.Client(
            base_url=base_url,
            auth=auth,
            timeout=timeout,
            headers={"Accept": "application/json", "User-Agent": f"rentalkit/{__version__}"},
        )

    def close(self) -> None:
        self._http.close()

    @staticmethod
    def _backoff(attempt: int) -> float:
        return float(min(2 ** (attempt - 1), 30))

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        patient: bool = True,
    ) -> httpx.Response:
        """Send a request. 429 is retried after a wait; 5xx and network errors only for
        GET, because a repeated write could be applied twice.

        With `patient=False` a 429 is handed back at once: for a limit that counts one
        small thing (one conversation), where waiting would hold everything else up and
        every new try counts against the same limit.
        """
        method = method.upper()
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._http.request(
                    method, path, params=params, json=json, headers=headers
                )
            except (httpx.TransportError, httpx.DecodingError) as exc:
                # DecodingError: the answer came and could not be read (a body that says
                # it is compressed and is not). For the caller that is an answer that
                # was lost on the way.
                if method == "GET" and attempt <= self._max_retries:
                    self._sleep(self._backoff(attempt))
                    continue
                problem = f"network error talking to {self.backend} ({type(exc).__name__})"
                if method == "GET" or isinstance(exc, _NEVER_SENT):
                    raise BackendError(problem) from exc
                # A write whose answer was lost. It is not repeated here, and whoever
                # reads the error must not repeat it blindly either.
                raise WriteError(
                    f"{problem}. The request had been sent and may have been carried out: "
                    f"look on {self.backend} before you repeat it."
                ) from exc
            if self._body_status is not None:
                stands_for = self._body_status(response)
                if stands_for is not None:
                    response.status_code = stands_for
            self._note(response, method, path)
            if response.status_code == 429:
                if not patient:
                    return response
                if attempt > self._max_retries:
                    raise RateLimitError(
                        f"{self.backend} is still rate limiting after {self._max_retries} retries"
                    )
                wait = self._retry_after(response)
                if wait is None:
                    wait = self._backoff(attempt)
                self._sleep(min(max(wait, 1.0), self._max_wait))
                continue
            if (method == "GET" and attempt <= self._max_retries
                    and self.tries_again(response.status_code)):
                self._sleep(self._backoff(attempt))
                continue
            return response

    def tries_again(self, status: int) -> bool:
        """Whether a reading answered with this status is taken for a fault that passes
        and asked for again before it is given up."""
        if self._retry_statuses is None:
            return status >= 500
        return status in self._retry_statuses

    def _note(self, response: httpx.Response, method: str, path: str) -> None:
        self.last_headers = dict(response.headers)
        if self._parse_rate_limit:
            info = self._parse_rate_limit(response.headers)
            if info is not None:
                self.rate_limit = info
        if log.isEnabledFor(logging.DEBUG):
            log.debug(
                "%s %s %s -> %s request_headers=%s",
                self.backend,
                method,
                path.split("?", 1)[0],
                response.status_code,
                redact_headers(response.request.headers),
            )

    def decode(self, response: httpx.Response, what: str) -> Any:
        """Turn a response into JSON, or raise a clean error.

        A refusal (4xx) is a plain error: the platform did not do what was asked. An
        answer that leaves open what became of a write (the platform failed while it
        handled it, or said yes in a way that cannot be read) is a WriteError.
        """
        status = response.status_code
        write = response.request.method != "GET"
        # The platform's own words are kept: they tell a wrong token from, say, a token
        # that may not be used from this address. They are marked as a quote, so that
        # the lines of the scheduled job can leave them out (see `errors.own_words`).
        said = _error_text(response) if status >= 400 else ""
        if status == 401:
            raise quoting(
                AuthError, f"{self.backend} rejected the credentials (HTTP 401) on {what}",
                said, f". {STORE_NEW}")
        if status == 403:
            # Not wrong credentials: the platform knows them and does not let them do this.
            raise quoting(
                AuthError,
                f"{self.backend} accepts the credentials but does not let them do this "
                f"(HTTP 403 on {what}", said, f"). {MAY_NOT_WRITE if write else MAY_NOT_READ}")
        if status == 429:
            raise quoting(
                BackendError,
                f"{self.backend} takes no more requests of this kind for the moment "
                f"(HTTP 429 on {what}", said, "): try again in a minute")
        if status >= 400:
            failed = WriteError if write and status >= 500 else BackendError
            raise quoting(failed, f"{self.backend} API error: HTTP {status} on {what}", said)
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            problem = f"{self.backend} returned a non-JSON response on {what}"
            if not write:
                raise BackendError(problem) from exc
            raise WriteError(
                f"{problem} (HTTP {status}). The request may have been carried out: look on "
                f"{self.backend} before you repeat it."
            ) from exc

    def call(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        patient: bool = True,
    ) -> Any:
        response = self.request(method, path, params=params, json=json, headers=headers,
                                patient=patient)
        return self.decode(response, f"{method.upper()} {path.split('?', 1)[0]}")

    def download(self, url: str, *, headers: Mapping[str, str] | None = None) -> Download:
        """Fetch an absolute URL (an attachment link) without this client's credentials.

        `headers` go to the host of `url` only: they are dropped when the answer redirects
        somewhere else. Reading stops at the size limit instead of after it.
        """
        first_host = (urlsplit(url).hostname or "").lower()
        current = url
        try:
            with httpx.Client(timeout=self._timeout, follow_redirects=False,
                              headers=DOWNLOAD_HEADERS) as plain:
                for _ in range(MAX_DOWNLOAD_REDIRECTS + 1):
                    problem = unsafe_link(current)
                    if problem:
                        raise AttachmentUnavailableError(f"attachment not fetched: {problem}")
                    host = (urlsplit(current).hostname or "").lower()
                    extra = headers if host == first_host else None
                    with plain.stream("GET", current, headers=extra) as response:
                        location = response.headers.get("location")
                        if response.status_code in (301, 302, 303, 307, 308) and location:
                            current = urljoin(current, location)
                            continue
                        body = bytearray()
                        for chunk in response.iter_bytes():
                            body.extend(chunk)
                            if len(body) > MAX_DOWNLOAD_BYTES:
                                # Final: asking again would only read 50 MB once more.
                                raise AttachmentTooLargeError(
                                    "the file is larger than the 50 MB that are downloaded")
                        return Download(
                            status_code=response.status_code, content=bytes(body),
                            content_type=response.headers.get("content-type", ""), host=host)
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError) as exc:
            raise BackendError(
                f"network error downloading an attachment ({type(exc).__name__})"
            ) from exc
        raise BackendError("too many redirects downloading an attachment")


def _error_text(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    # Validation answers name the fields that are wrong: {"errors": {"body": ["..."]}}.
    errors = body.get("errors")
    if isinstance(errors, dict):
        found = [text for texts in errors.values() if isinstance(texts, list)
                 for text in texts if isinstance(text, str) and text]
        if found:
            return f" ({'; '.join(found)[:200]})"
    for key in ("error", "detail", "message", "reason_phrase", "title", "error_msg"):
        value = body.get(key)
        if isinstance(value, str) and value:
            return f" ({value[:200]})"
    return ""


class Throttle:
    """Client-side minimum interval between calls that share a key."""

    def __init__(
        self,
        min_interval: float,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._min = min_interval
        self._sleep = sleep
        self._clock = clock
        self._last: dict[str, float] = {}

    def wait(self, key: str = "") -> None:
        now = self._clock()
        last = self._last.get(key)
        if last is not None and now - last < self._min:
            self._sleep(self._min - (now - last))
            now = self._clock()
        self._last[key] = now


class Window:
    """Client-side limit of `calls` calls in any `seconds` for calls that share a key.

    Unlike `Throttle` it does not space the calls out: the first `calls` go through at
    once, and only the one after them waits.
    """

    def __init__(
        self,
        calls: int,
        seconds: float,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._calls = calls
        self._seconds = seconds
        self._sleep = sleep
        self._clock = clock
        self._seen: dict[str, deque[float]] = {}

    def wait(self, key: str = "") -> None:
        seen = self._seen.setdefault(key, deque(maxlen=self._calls))
        now = self._clock()
        if len(seen) == self._calls and now - seen[0] < self._seconds:
            self._sleep(self._seconds - (now - seen[0]))
            now = max(self._clock(), seen[0] + self._seconds)
        seen.append(now)
