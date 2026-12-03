"""Errors the CLI reports as a one-line message instead of a stack trace."""

from __future__ import annotations


class RentalkitError(Exception):
    """Base class for every expected failure."""


class ConfigError(RentalkitError):
    """Bad or missing configuration, or a keychain problem."""


class BackendError(RentalkitError):
    """The channel manager returned an error or could not be reached."""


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
