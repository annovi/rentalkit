"""Errors the CLI reports as a one-line message instead of a stack trace."""

from __future__ import annotations


class RentalkitError(Exception):
    """Base class for every expected failure."""


class ConfigError(RentalkitError):
    """Bad or missing configuration, or a keychain problem."""


class BackendError(RentalkitError):
    """The channel manager returned an error or could not be reached."""

    # The same text without the words of the platform's answer, when the text quotes
    # any. Whoever puts such words into an error says so with `quoting`.
    unquoted: str | None = None


def quoting[E: BackendError](kind: type[E], before: str, words: str, after: str = "") -> E:
    """An error of this kind whose text quotes the platform's own `words` between
    `before` and `after`. The words tell the owner why a login or a price was refused,
    so a command run by hand prints them. They are kept apart because nobody knows what
    a platform writes into an answer (see `own_words`)."""
    error = kind(f"{before}{words}{after}")
    error.unquoted = f"{before}{after}"
    return error


def own_words(exc: BaseException) -> str:
    """What an error says, without the words of the platform's answer that its text may
    quote: for the lines of the scheduled job, which go into a log and onto the Overview
    and must hold no guest data."""
    unquoted = getattr(exc, "unquoted", None)
    return str(exc) if unquoted is None else unquoted


class AuthError(BackendError):
    """Credentials are missing, expired or rejected."""


class RateLimitError(BackendError):
    """Still rate limited after the configured number of retries."""


class WriteError(BackendError):
    """A remote write failed, partly failed, or could not be verified."""


class NotSentError(WriteError):
    """A write refused here, before anything was sent: nothing on the platform changed."""


class AttachmentUnavailableError(BackendError):
    """An attachment exists but can no longer be downloaded (expired link)."""


class AttachmentTooLargeError(AttachmentUnavailableError):
    """An attachment is larger than what is downloaded. Asking again would only read
    that much once more, so this answer is final."""


class NotSupportedError(BackendError):
    """The active backend cannot do this."""

    def __init__(self, backend: str, feature: str) -> None:
        self.backend = backend
        self.feature = feature
        super().__init__(f"{feature}: not supported by {backend}")
