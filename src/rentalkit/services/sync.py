"""The scheduled job: reservations, messages, documents, guest reading, retention purge."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from ..backends.base import RentalBackend
from ..config import Config
from ..errors import (
    AuthError,
    BackendError,
    NotSupportedError,
    RateLimitError,
    RentalkitError,
    own_words,
)
from ..store import MAX_REFUSALS, Store
from . import documents, idscan, messages, reservations
from . import guests as guest_service
from .documents import Vault

LAST_SYNC_KEY = "last_sync"
# The first error line of the last run, empty after a good one. The Overview shows it:
# nobody reads the notices of a scheduled run, and the counts do not say what to do.
LAST_ERROR_KEY = "last_sync_error"
# What to do about attachments that could not be downloaded: the two commands that
# `rentalkit docs sync` names for them.
MISSED_HINT = ("`rentalkit docs check` says why for each; `rentalkit docs sync --retry-missed` "
               "tries them again.")
log = logging.getLogger("rentalkit.sync")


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
    documents_later: int = 0
    documents_discarded: int = 0
    documents_read: int = 0
    documents_unread: int = 0  # still to be read for guest data: this run's time ran out
    guests_added: int = 0
    purged: int = 0
    guests_purged: int = 0
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # The note about conversations the platform refuses at every run, when there are
    # any. It is among `notes` too; the log of the web scheduler, which writes no other
    # note, takes it from here: that log is all its owner has.
    refused: str = ""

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
            f"documents_failed={len(self.documents_failed)}",
            f"documents_later={self.documents_later}",
            f"documents_read={self.documents_read}",
            f"guests_added={self.guests_added}",
            f"purged={self.purged}",
            f"guests_purged={self.guests_purged}",
        ]
        return " ".join(parts)

    def missed_line(self) -> str:
        """The attachments that could not be downloaded (message ids only), with what the
        owner can do about them: the log of the scheduled job is what they read."""
        return (f"missed attachments (message ids): {', '.join(self.documents_missed)}. "
                f"{MISSED_HINT}")


def _read_documents(
    store: Store, vault: Vault, config: Config, reader: guest_service.Reader | None,
    report: SyncReport,
) -> None:
    """Propose guests from documents not read yet. Local only; never fails the sync.

    The newest stays are read first and the reading stops when the time a run may spend
    on it (guests.READ_BUDGET_SECONDS) is used up: the next run goes on from there.
    With a retention, the documents of stays whose guests it has erased are left alone:
    what this run added there, the purge that follows would erase again, and one guest
    too many would stay in the head count (see guests._to_read).
    """
    kept_from = guest_service.retention_cutoff(config)
    unread = guest_service.unread(store, kept_from)
    if not unread:
        return
    if reader is None:
        missing = idscan.availability()
        if missing:
            report.notes.append(f"{unread} document(s) not read for guest data: {missing}")
            return
        reader = guest_service.default_reader(config)
    try:
        result = guest_service.scan_documents(store, vault, reader,
                                              budget=guest_service.READ_BUDGET_SECONDS,
                                              kept_from=kept_from)
    except RentalkitError as exc:
        report.notes.append(f"guest reading skipped ({exc})")
        return
    report.documents_read = result.documents
    report.documents_unread = result.left
    report.guests_added = result.guests_added
    report.notes.extend(f"guest reading: {note}" for note in result.notes)
    if result.left:
        report.notes.append(
            f"{result.left} document(s) are still to be read for guest data: the next run "
            "goes on; `rentalkit guests scan` reads them all now")


def sync_all(
    backend: RentalBackend,
    store: Store,
    vault: Vault,
    config: Config,
    *,
    days: int = 30,
    ahead_days: int | None = None,
    reader: guest_service.Reader | None = None,
) -> SyncReport:
    """Run every sync step. A step the backend cannot do is noted, not silently skipped.

    The conversations read are those of the stays that touch the days from `days` ago to
    `ahead_days` from now, whatever the day of arrival (see `messages.sync_messages`;
    without `ahead_days` it is messages.AHEAD_DAYS, since guests write when they book).
    `reader` reads guest data from a stored document; the default is the local reader of
    this machine, when one is installed. Whatever happens, the outcome is recorded.
    """
    report = SyncReport(started_at=datetime.now(UTC))
    try:
        _run(backend, store, vault, config, report, days=days, ahead_days=ahead_days,
             reader=reader)
    except _Stop:
        pass
    except Exception as exc:  # noqa: BLE001 - the outcome must be recorded whatever happens
        # The text of an unexpected error may quote data: only its kind is kept.
        log.error("sync stopped by an unexpected error: %s", type(exc).__name__)
        _stopped_by(report, f"unexpected error ({type(exc).__name__}); run the step by "
                            "itself with --verbose to see where")
    return _finish(store, backend, report)


class _Stop(Exception):
    """Nothing more can be done in this run (no access, or told to slow down)."""


def _stopped(exc: RentalkitError) -> str:
    """The line for what stopped the run. A rejected token says itself what to do; after
    a rate limit there is nothing to do, and the line says so. Like every error line of
    a run it is in this package's own words: what the platform wrote into its answer
    stays out of the log and off the Overview."""
    if isinstance(exc, RateLimitError):
        return (f"{own_words(exc)}. The run stopped there. Nothing is lost: the next run "
                "goes on.")
    return own_words(exc)


def _stopped_by(report: SyncReport, line: str) -> None:
    """Put the line for what stopped the run before the lines of what only failed in it.
    The first line is the one kept for the Overview, which has room for one: it must not
    say that the next run mends a failure while the run is stopped by something else."""
    report.errors.insert(0, line)


def _failed_step(step: str, exc: RentalkitError) -> str:
    """The line for a step that failed while the run went on. When the platform is the
    cause there is nothing to do, and the line says so. A rejected token is not such a
    cause: the next run would fail the same way, and its own text says what to do."""
    mends_itself = (isinstance(exc, BackendError)
                    and not isinstance(exc, (AuthError, NotSupportedError)))
    if mends_itself:
        return (f"{step}: {own_words(exc).rstrip('.')}. Nothing is lost: the next run "
                "retries.")
    return f"{step}: {own_words(exc)}"


def refused_note(backend: RentalBackend, refused: dict[str, str]) -> str:
    """The sentence about conversations the platform refuses again and again (booking
    code and answer of each). It promises nothing: every run asks for them, and is
    refused. Where the backend hands out pictures, one command reads a single
    conversation and prints what the platform answers in full."""
    limit = messages.MAX_IDS_NAMED
    shown = ", ".join(f"{key}: {answer}" for key, answer in list(refused.items())[:limit])
    more = f" and {len(refused) - limit} more" if len(refused) > limit else ""
    one = len(refused) == 1
    text = (f"{len(refused)} conversation(s) cannot be read: {backend.name} refuses "
            f"{'it' if one else 'each of them'} at every run ({shown}{more}). "
            f"{'It is' if one else 'They are'} still asked for at each run.")
    if backend.capabilities().attachments:
        text += " `rentalkit docs sync --reservation <code>` shows the answer for one."
    return text


def _conversations_read(
    report: SyncReport, read: messages.MessageSync, store: Store, backend: RentalBackend,
    *, access: bool = True,
) -> None:
    """Carry over what the reading of the conversations did, however it ended: what was
    stored before a stop is stored, and the counts have to say so.

    The conversations that could not be read are of three kinds, and each gets the
    sentence that is true for it. One the platform refuses again and again is a note,
    not an error: the next run would say the same, and a run that fails for nothing
    else is a good run. One it refused for the first time is asked for again, and
    nobody knows yet what the answer will be. The others got no answer, or were not
    tried: the next run reads them. Not when the credentials were refused (`access`
    off): then the next run reads nothing until there are new ones.

    A refusal is a note only in a run that was handed a conversation. When every one
    is refused, nothing shows that each refusal is about its own conversation: the
    place that hands them out may be at fault, and the run stays an error however often
    that was the answer.
    """
    report.threads = read.threads
    report.new_messages = read.new_messages
    if not read.failed:
        return
    refused = messages.refused_in_a_row(store, backend.name, read)
    for_good = [reservation_id for reservation_id, times in refused.items()
                if times >= MAX_REFUSALS and read.threads]
    first = [reservation_id for reservation_id in refused if reservation_id not in for_good]
    others = [reservation_id for reservation_id in read.failed if reservation_id not in refused]
    if others:
        mends = "Nothing is lost: the next run reads them again. " if access else ""
        report.errors.append(
            f"messages: {len(others)} conversation(s) could not be read. {mends}"
            f"{read.failures(others)}")
    if first:
        again = "The next run asks for them again. " if access else ""
        report.errors.append(
            f"messages: {len(first)} conversation(s) were refused by {backend.name}. "
            f"{again}{read.failures(first)}")
    if for_good:
        report.refused = refused_note(
            backend, {read.codes[reservation_id]: read.reasons[reservation_id]
                      for reservation_id in for_good})
        report.notes.append(report.refused)


def _run(
    backend: RentalBackend, store: Store, vault: Vault, config: Config, report: SyncReport,
    *, days: int, ahead_days: int | None, reader: guest_service.Reader | None,
) -> None:
    today = config.today()
    try:
        start, end = reservations.default_window(today)
        report.reservations = reservations.sync_reservations(backend, store, start, end)
    except (AuthError, RateLimitError) as exc:
        _stopped_by(report, _stopped(exc))
        raise _Stop from exc
    except RentalkitError as exc:
        report.errors.append(_failed_step("reservations", exc))

    # Filled in as the reading goes: when something stops it, what it had done is known.
    read = messages.MessageSync()
    access = True
    try:
        messages.sync_messages(backend, store, today=today, days=days, ahead_days=ahead_days,
                               result=read)
    except NotSupportedError as exc:
        report.notes.append(f"messages skipped ({exc})")
    except (AuthError, RateLimitError) as exc:
        access = not isinstance(exc, AuthError)
        _stopped_by(report, _stopped(exc))
        raise _Stop from exc
    except RentalkitError as exc:
        report.errors.append(_failed_step("messages", exc))
    finally:
        _conversations_read(report, read, store, backend, access=access)

    try:
        # A platform that gave no answer for the conversations, or for the list they are
        # chosen from, is not asked for a conversation again in this run: a picture that
        # waits for one waits for the next run, and none of its tries is used up.
        relists = 0 if read.gave_up else documents.MAX_RELISTS
        docs = documents.sync_documents(backend, store, vault, fresh=read.fresh_attachments,
                                        relists=relists,
                                        failed_before=set(read.codes.values()))
        report.documents_stored = docs.stored
        report.documents_duplicate = docs.duplicates
        report.documents_missed = docs.missed
        report.documents_failed = docs.failed
        report.documents_later = docs.later
        report.documents_discarded = docs.discarded
        if docs.discarded:
            report.notes.append(
                f"{docs.discarded} stored file(s) were not documents (the answer of a link "
                "that had expired): removed, and asked for again")
    except NotSupportedError as exc:
        report.notes.append(f"documents skipped ({exc})")
    except RentalkitError as exc:
        report.errors.append(_failed_step("documents", exc))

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
            report.errors.append(f"purge: {own_words(exc)}")


def _finish(store: Store, backend: RentalBackend, report: SyncReport) -> SyncReport:
    status = "ok" if report.ok else "error"
    store.set_meta(
        LAST_SYNC_KEY,
        f"{report.started_at.isoformat(timespec='seconds')} {status} {report.summary()}",
        backend.name,
    )
    store.set_meta(LAST_ERROR_KEY, report.errors[0] if report.errors else "", backend.name)
    return report
