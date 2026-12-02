"""The scheduled job: reservations, messages, documents, guest reading, retention purge."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from ..backends.base import RentalBackend
from ..config import Config
from ..errors import AuthError, NotSupportedError, RateLimitError, RentalkitError
from ..store import Store
from . import documents, idscan, messages, reservations
from . import guests as guest_service
from .documents import Vault

LAST_SYNC_KEY = "last_sync"


@dataclass
class SyncReport:
    started_at: datetime
    reservations: int = 0
    threads: int = 0
    new_messages: int = 0
    documents_stored: int = 0
    documents_duplicate: int = 0
    documents_missed: list[str] = field(default_factory=list)
    documents_failed: list[str] = field(default_factory=list)
    documents_read: int = 0
    guests_added: int = 0
    purged: int = 0
    guests_purged: int = 0
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def summary(self) -> str:
        """Counts and ids only, safe for a log file."""
        parts = [
            f"reservations={self.reservations}",
            f"threads={self.threads}",
            f"new_messages={self.new_messages}",
            f"documents_stored={self.documents_stored}",
            f"documents_duplicate={self.documents_duplicate}",
            f"documents_missed={len(self.documents_missed)}",
            f"documents_read={self.documents_read}",
            f"guests_added={self.guests_added}",
            f"purged={self.purged}",
            f"guests_purged={self.guests_purged}",
        ]
        return " ".join(parts)


def _read_documents(
    store: Store, vault: Vault, config: Config, reader: guest_service.Reader | None,
    report: SyncReport,
) -> None:
    """Propose guests from documents not read yet. Local only; never fails the sync."""
    unread = [doc for doc in store.documents() if store.document_scan(doc.sha256) is None]
    if not unread:
        return
    if reader is None:
        missing = idscan.availability()
        if missing:
            report.notes.append(f"{len(unread)} document(s) not read for guest data: {missing}")
            return
        reader = guest_service.default_reader(config)
    try:
        result = guest_service.scan_documents(store, vault, reader)
    except RentalkitError as exc:
        report.notes.append(f"guest reading skipped ({exc})")
        return
    report.documents_read = result.documents
    report.guests_added = result.guests_added
    report.notes.extend(f"guest reading: {note}" for note in result.notes)


def sync_all(
    backend: RentalBackend,
    store: Store,
    vault: Vault,
    config: Config,
    *,
    days: int = 30,
    reader: guest_service.Reader | None = None,
) -> SyncReport:
    """Run every sync step. A step the backend cannot do is noted, not silently skipped.

    `reader` reads guest data from a stored document; the default is the local reader of
    this machine, when one is installed.
    """
    report = SyncReport(started_at=datetime.now(UTC))
    today = config.today()
    fresh = None
    try:
        start, end = reservations.default_window(today)
        report.reservations = reservations.sync_reservations(backend, store, start, end)
    except (AuthError, RateLimitError) as exc:
        report.errors.append(str(exc))
        return _finish(store, backend, report)
    except RentalkitError as exc:
        report.errors.append(f"reservations: {exc}")

    try:
        result = messages.sync_messages(backend, store, today=today, days=days)
        report.threads = result.threads
        report.new_messages = result.new_messages
        fresh = result.fresh_attachments
        if result.failed:
            report.errors.append(
                f"messages: {len(result.failed)} thread(s) failed: {', '.join(result.failed)}"
            )
    except NotSupportedError as exc:
        report.notes.append(f"messages skipped ({exc})")
    except (AuthError, RateLimitError) as exc:
        report.errors.append(str(exc))
        return _finish(store, backend, report)
    except RentalkitError as exc:
        report.errors.append(f"messages: {exc}")

    try:
        docs = documents.sync_documents(backend, store, vault, fresh=fresh)
        report.documents_stored = docs.stored
        report.documents_duplicate = docs.duplicates
        report.documents_missed = docs.missed
        report.documents_failed = docs.failed
    except NotSupportedError as exc:
        report.notes.append(f"documents skipped ({exc})")
    except RentalkitError as exc:
        report.errors.append(f"documents: {exc}")

    _read_documents(store, vault, config, reader, report)

    if config.retention_days > 0:
        try:
            purged = documents.purge(store, vault, older_than_days=config.retention_days,
                                     apply=True)
            report.purged = len(purged)
            erased = guest_service.purge(store, vault, older_than_days=config.retention_days,
                                         apply=True, today=today)
            report.guests_purged = len(erased)
        except RentalkitError as exc:
            report.errors.append(f"purge: {exc}")
    return _finish(store, backend, report)


def _finish(store: Store, backend: RentalBackend, report: SyncReport) -> SyncReport:
    status = "ok" if report.ok else "error"
    store.set_meta(
        LAST_SYNC_KEY,
        f"{report.started_at.isoformat(timespec='seconds')} {status} {report.summary()}",
        backend.name,
    )
    return report
