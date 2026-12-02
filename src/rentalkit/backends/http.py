"""Shared HTTP client: retries, 429 back-off, rate-limit tracking, header redaction.

Logging rule: method, path, status and redacted headers only. Never bodies or query
strings, which can hold guest data.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from .. import __version__
from ..errors import AuthError, BackendError, RateLimitError
from ..models import RateLimitInfo

log = logging.getLogger("rentalkit.http")

REDACTED_HEADERS = frozenset(
    {"token", "refreshtoken", "code", "authorization", "x-api-key", "x-signature", "api-key",
     "cookie", "set-cookie"}
)
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024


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
    ) -> None:
        self.backend = backend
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
    ) -> httpx.Response:
        """Send a request. 429 is always retried; 5xx and network errors only for GET,
        because a repeated write could be applied twice."""
        method = method.upper()
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._http.request(
                    method, path, params=params, json=json, headers=headers
                )
            except httpx.TransportError as exc:
                if method == "GET" and attempt <= self._max_retries:
                    self._sleep(self._backoff(attempt))
                    continue
                raise BackendError(
                    f"network error talking to {self.backend} ({type(exc).__name__})"
                ) from exc
            self._note(response, method, path)
            if response.status_code == 429:
                if attempt > self._max_retries:
                    raise RateLimitError(
                        f"{self.backend} is still rate limiting after {self._max_retries} retries"
                    )
                wait = self._retry_after(response)
                if wait is None:
                    wait = self._backoff(attempt)
                self._sleep(min(max(wait, 1.0), self._max_wait))
                continue
            if response.status_code >= 500 and method == "GET" and attempt <= self._max_retries:
                self._sleep(self._backoff(attempt))
                continue
            return response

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
        """Turn a response into JSON, or raise a clean error."""
        status = response.status_code
        if status in (401, 403):
            raise AuthError(
                f"{self.backend} rejected the credentials (HTTP {status}) on {what}. "
                "Check `rentalkit auth status`."
            )
        if status >= 400:
            raise BackendError(
                f"{self.backend} API error: HTTP {status} on {what}{_error_text(response)}"
            )
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise BackendError(f"{self.backend} returned a non-JSON response on {what}") from exc

    def call(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        response = self.request(method, path, params=params, json=json, headers=headers)
        return self.decode(response, f"{method.upper()} {path.split('?', 1)[0]}")

    def download(self, url: str, *, headers: Mapping[str, str] | None = None) -> httpx.Response:
        """Fetch an absolute URL (attachment link) without this client's credentials."""
        try:
            with httpx.Client(timeout=self._timeout, follow_redirects=True) as plain:
                response = plain.get(url, headers=headers)
        except httpx.TransportError as exc:
            raise BackendError(
                f"network error downloading an attachment ({type(exc).__name__})"
            ) from exc
        if len(response.content) > MAX_DOWNLOAD_BYTES:
            raise BackendError("attachment is larger than the 50 MB limit")
        return response


def _error_text(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    if isinstance(body, dict):
        for key in ("error", "detail", "message", "title"):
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
