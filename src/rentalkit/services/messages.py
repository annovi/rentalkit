"""F2: sync threads, inbox, templates, send, mark read."""

from __future__ import annotations

import logging
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from jinja2 import FileSystemLoader, StrictUndefined, TemplateError, TemplateNotFound
from jinja2.sandbox import SandboxedEnvironment

from ..backends.base import RentalBackend, require
from ..errors import (
    AuthError,
    BackendError,
    NotSentError,
    NotSupportedError,
    RateLimitError,
    RentalkitError,
    WriteError,
)
from ..models import Attachment, Message, Reservation, ReservationStatus, Sender
from ..store import Store

log = logging.getLogger("rentalkit.messages")

PACKAGE_TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
TEMPLATE_SUFFIX = ".txt.j2"
THREAD_STATUSES = (
    ReservationStatus.confirmed,
    ReservationStatus.request,
    ReservationStatus.cancelled,
)
# How a suggested reply marks what the owner still has to fill in. A message that
# contains it is never sent.
DRAFT_MARK = "[TO CHECK"
# How far ahead a sync reads when it is not told. Guests write, and send their documents,
# when they book, which can be many months before they arrive; and a booking whose dates
# are moved far ahead has to be listed again, or it would keep its old dates here.
AHEAD_DAYS = 730
# After this many conversations in a row that got no answer, one more is asked for, from
# the other end of the list. When that one gets no answer either, the others are left for
# the next run: when the platform does not answer, each one costs minutes of waiting.
MAX_FAILURES_IN_A_ROW = 3
NOT_TRIED = "not tried: the platform does not answer; the next run retries"
# How many reservation ids one reason names in a report before the rest is counted: the
# line goes into a notice of the web interface, which has room for a few thousand bytes.
MAX_IDS_NAMED = 10
# The status as this package writes it into the text of its own errors.
_HTTP_STATUS = re.compile(r"\bHTTP (\d{3})\b")


@dataclass
class MessageSync:
    threads: int = 0
    new_messages: int = 0
    failed: list[str] = field(default_factory=list)  # reservation ids, never names
    # Why each of them failed, by reservation id, in words built here (`failure_reason`).
    reasons: dict[str, str] = field(default_factory=dict)
    # Attachments seen in this run, with any inline content still in memory.
    fresh_attachments: dict[tuple[str, int], Attachment] = field(default_factory=dict)
    # Whether the reading was given up because the platform does not answer.
    gave_up: bool = False

    def fail(self, reservation_id: str, reason: str) -> None:
        self.failed.append(reservation_id)
        self.reasons[reservation_id] = reason

    def failures(self) -> str:
        """The distinct reasons, each with the reservations it stands for: ids, status
        codes and class names only, so the text can go into a log."""
        by_reason: dict[str, list[str]] = {}
        for reservation_id in self.failed:
            reason = self.reasons.get(reservation_id, "reason not kept")
            by_reason.setdefault(reason, []).append(reservation_id)
        return "; ".join(f"{reason} ({_named(reason, ids)})" for reason, ids in by_reason.items())


def _named(reason: str, ids: list[str]) -> str:
    """The reservations a reason stands for. Those that were not tried are counted, not
    named: they can be every booking of two years, and nothing is to be done about one
    of them. Of the others the first few are named and the rest counted."""
    if reason == NOT_TRIED:
        return f"{len(ids)} conversation{'s' if len(ids) > 1 else ''}"
    shown = ", ".join(ids[:MAX_IDS_NAMED])
    more = f" and {len(ids) - MAX_IDS_NAMED} more" if len(ids) > MAX_IDS_NAMED else ""
    return f"reservation{'s' if len(ids) > 1 else ''} {shown}{more}"


def _status(exc: Exception) -> int | None:
    """The HTTP status in the text of one of this package's own errors, when it has one."""
    found = _HTTP_STATUS.search(str(exc))
    return int(found.group(1)) if found else None


def failure_reason(exc: Exception) -> str:
    """Why a conversation could not be read, short enough for a report.

    Built from the HTTP status that this package wrote into the text of its own error
    and, where there is none, from the class of the error. The platform's own words,
    which that text may quote, are never used: the reason goes into the log of the
    scheduled job.
    """
    status = _status(exc)
    if status is None:
        return f"no usable answer ({type(exc.__cause__ or exc).__name__})"
    if status == 429:
        # Only two readings a minute of one conversation are allowed, and another one
        # came just before this. Nothing was missed by it.
        return "HTTP 429, read again too soon"
    return f"HTTP {status}"


def _unanswered(backend: RentalBackend, exc: Exception) -> bool:
    """Whether a failure means that the platform is not answering: no usable answer at
    all, or an error on its side that the client tried again in vain. A 4xx is its
    answer about that one request and says nothing about the others; so is a 5xx that
    the client of this backend does not try again."""
    status = _status(exc)
    return status is None or (status >= 500 and _tried_again(backend, status))


def refusal(backend: RentalBackend, exc: Exception) -> str | None:
    """The platform's answer when it refused this one conversation by itself: "HTTP 404".
    None when it did not answer, which says nothing about the conversation, and for the
    limit of readings a minute, which only asks to wait."""
    if _status(exc) == 429 or _unanswered(backend, exc):
        return None
    return failure_reason(exc)


def _tried_again(backend: RentalBackend, status: int) -> bool:
    """Whether the client of this backend takes `status` for a fault that passes, and
    tries the request again before it gives up: only such a failure costs the minutes of
    waiting that the stop is there to save. Smoobu answers a wrong request with a plain
    500, so its client does not try that one again. A backend that cannot say is taken
    to try every 5xx again, as the shared client does when it is not told otherwise."""
    tries_again = getattr(getattr(backend, "client", None), "tries_again", None)
    return bool(tries_again(status)) if callable(tries_again) else True


def _listed(
    backend: RentalBackend, start: date, end: date, result: MessageSync
) -> list[Reservation]:
    """The reservations of these days as the platform lists them now. When not even the
    list gets an answer the reading is given up before it began, and `result` says so:
    a run that goes on must not ask for a conversation after that."""
    try:
        return backend.list_reservations(start, end)
    except (AuthError, RateLimitError, NotSupportedError):
        raise
    except BackendError as exc:
        result.gave_up = _unanswered(backend, exc)
        raise


def sync_thread(backend: RentalBackend, store: Store, reservation: Reservation) -> list[Message]:
    messages = backend.list_messages(reservation.backend_id)
    store.upsert_messages(reservation, messages,
                          attachments=backend.capabilities().attachments)
    return messages


def _conversations(
    backend: RentalBackend, store: Store, start: date, end: date
) -> list[Reservation]:
    """The reservations whose conversations a run reads: the stays that touch the days
    from `start` to `end`, and every reservation that still holds a reply kept as it was
    sent, wherever its stay lies, because only a reading of its conversation settles it."""
    targets = [
        r
        for r in store.reservations(start=start, end=end, by="overlap", statuses=THREAD_STATUSES,
                                    dedupe=False)
        if r.backend == backend.name
    ]
    chosen = {r.backend_id for r in targets}
    for key in store.kept_reply_keys():
        reservation = store.find_reservation(key, backend.name)
        if (reservation is not None and reservation.backend == backend.name
                and reservation.backend_id not in chosen):
            targets.append(reservation)
            chosen.add(reservation.backend_id)
    return targets


def sync_messages(
    backend: RentalBackend, store: Store, *, today: date, days: int = 60,
    back_days: int | None = None, ahead_days: int | None = None,
    result: MessageSync | None = None,
) -> MessageSync:
    """Read the conversations of the stays that touch the days from `days` ago to
    `ahead_days` from now: a stay that has not ended before today minus `days` and does
    not begin after today plus `ahead_days`. A guest who is still in the house is read
    however long ago the stay began.

    `ahead_days` is used as given, also when it is smaller than `days`. Without it the
    reading goes AHEAD_DAYS ahead: a guest who books months ahead may write, and send a
    document, on the day of the booking, and a link to a picture does not wait for the
    arrival to come closer.

    `back_days` reaches further into the past than `days` (a year of history, say). Of
    the stays reached only that way the text is kept and the pictures are only noted:
    they are not downloaded until the owner asks for that conversation. The same holds
    for a stay outside the days that is read only because a reply to it is still kept as
    it was sent.

    When the platform does not answer, the run does not wait for every conversation in
    turn: after MAX_FAILURES_IN_A_ROW conversations in a row that got no answer, or an
    error on the platform's side that the client tried again in vain, one more is asked
    for, from the other end of the list. When that one gets no answer either, the others
    are listed as failed without a try; when it answers, the platform is there and the
    reading goes on, so that a few bookings next to each other whose conversations fail
    for good cannot keep every later one from being read, run after run. A conversation
    the platform refuses by itself (a 4xx, or with Smoobu a plain 500) does not count
    at all.

    A reply kept as it was sent is settled by a reading of its conversation. When that
    conversation cannot be read, or its reservation is no longer known from this backend,
    the store is told so (`Store.settle_unread`): such a reply must not stay "being
    delivered", and be asked for at every run, for good.

    `result` is filled in as the reading goes, so a caller
    that passes one still has the counts when an error stops the run, and knows from
    `gave_up` that the platform did not answer, also when it was the list of
    reservations that got no answer and the error of that is raised.
    """
    require(backend, "read_messages", "reading messages")
    result = MessageSync() if result is None else result
    pictures_from = today - timedelta(days=days)
    start = today - timedelta(days=back_days if back_days is not None else days)
    end = today + timedelta(days=AHEAD_DAYS if ahead_days is None else ahead_days)
    store.upsert_reservations(_listed(backend, start, end, result))
    targets = _conversations(backend, store, start, end)
    downloads = backend.capabilities().attachments
    kept = set(store.kept_reply_keys())
    for key in kept - {reservation.key for reservation in targets}:
        store.settle_unread(key)  # its conversation cannot be asked for from this backend
    waiting = deque(targets)
    in_a_row = 0
    while waiting:
        # After some in a row without an answer: one more, from the other end of the list.
        last_try = in_a_row >= MAX_FAILURES_IN_A_ROW
        reservation = waiting.pop() if last_try else waiting.popleft()
        try:
            messages = backend.list_messages(reservation.backend_id)
        except (AuthError, RateLimitError):
            raise
        except BackendError as exc:
            reason = failure_reason(exc)
            log.warning("conversation of reservation %s not read: %s", reservation.backend_id,
                        reason)
            result.fail(reservation.backend_id, reason)
            store.note_reading_failed(backend.name, reservation.key,
                                      refused=refusal(backend, exc))
            if reservation.key in kept:
                store.settle_unread(reservation.key)
            if not _unanswered(backend, exc):
                in_a_row = 0
            elif last_try:
                break
            else:
                in_a_row += 1
            continue
        in_a_row = 0
        result.threads += 1
        # Pictures are wanted of the stays that touch the days from `days` ago to `end`.
        recent = reservation.departure >= pictures_from and reservation.arrival <= end
        result.new_messages += store.upsert_messages(reservation, messages,
                                                     attachments=recent and downloads)
        for message in messages if recent else []:
            for attachment in message.attachments:
                result.fresh_attachments[(attachment.message_id, attachment.index)] = attachment
    if in_a_row >= MAX_FAILURES_IN_A_ROW:
        result.gave_up = True
        _leave_for_the_next_run(list(waiting), result)
    return result


def _leave_for_the_next_run(left: list[Reservation], result: MessageSync) -> None:
    """The platform does not answer: the conversations not read yet are not tried."""
    for reservation in left:
        result.fail(reservation.backend_id, NOT_TRIED)
    if left:
        log.warning("%s conversation(s) not tried: the platform does not answer", len(left))


# -------------------------------------------------------------------------- inbox


def unread_count(thread: list[Message]) -> int:
    """Guest messages not read yet.

    Where the platform exposes a read flag it is used. Where it does not, a guest message
    counts as unread when it is newer than the last host message and has not been marked
    read locally. Where the platform gives no time on any message either, the order of
    the conversation stands in for it.
    """
    # A reply the platform took and its conversation does not show is not an answer yet.
    answers = [(i, m) for i, m in enumerate(thread)
               if m.sender is Sender.host and not m.unconfirmed]
    host_times = [m.sent_at for _, m in answers if m.sent_at]
    last_host = max(host_times) if host_times else None
    timed = any(m.sent_at for m in thread)
    last_host_at = max((i for i, _ in answers), default=-1)
    count = 0
    for index, m in enumerate(thread):
        if m.sender is not Sender.guest or m.local_read or m.read is True:
            continue
        if m.read is None:
            if timed and last_host and m.sent_at and m.sent_at <= last_host:
                continue
            if not timed and index < last_host_at:
                continue
        count += 1
    return count


@dataclass
class ThreadSummary:
    res_key: str
    reservation: Reservation | None
    last: Message
    count: int
    unread: int

    @property
    def preview(self) -> str:
        text = " ".join(self.last.body.split())
        return text if len(text) <= 70 else text[:67] + "..."


def inbox(store: Store, backend_name: str, *, unread_only: bool = False) -> list[ThreadSummary]:
    summaries: list[ThreadSummary] = []
    for key in store.thread_keys():
        thread = store.thread(key, backend_name)
        if not thread:
            continue
        unread = unread_count(thread)
        if unread_only and not unread:
            continue
        summaries.append(
            ThreadSummary(
                res_key=key,
                reservation=store.find_reservation(key, backend_name),
                last=thread[-1],
                count=len(thread),
                unread=unread,
            )
        )
    def newest_first(summary: ThreadSummary) -> tuple[bool, float, int]:
        # Without a time, a platform's own message number stands in for recency.
        last = summary.last
        number = int(last.id) if last.id.isdigit() else 0
        return (last.sent_at is not None, last.sent_at.timestamp() if last.sent_at else 0.0,
                number)

    summaries.sort(key=newest_first, reverse=True)
    return summaries


# ---------------------------------------------------------------------- templates


def template_dirs(user_dir: Path | None) -> list[Path]:
    """User templates first, so they override the ones shipped with the package."""
    dirs = [user_dir] if user_dir and user_dir.is_dir() else []
    return [*dirs, PACKAGE_TEMPLATES]


def list_templates(dirs: list[Path]) -> list[str]:
    names = {
        path.name[: -len(TEMPLATE_SUFFIX)]
        for directory in dirs
        for path in directory.glob(f"*{TEMPLATE_SUFFIX}")
    }
    return sorted(names)


def template_context(reservation: Reservation) -> dict[str, Any]:
    return {
        "guest_first_name": reservation.first_name,
        "guest_name": reservation.guest_name,
        "arrival": reservation.arrival,
        "departure": reservation.departure,
        "nights": reservation.nights,
        "guests": reservation.guests,
        "adults": reservation.adults,
        "children": reservation.children,
        "code": reservation.airbnb_code or reservation.backend_id,
    }


def render_template(
    name: str, reservation: Reservation, dirs: list[Path], extra: dict[str, Any] | None = None
) -> str:
    """Render a plain-text message. Unknown variables are an error, not an empty string."""
    env = SandboxedEnvironment(
        loader=FileSystemLoader([str(d) for d in dirs]),
        undefined=StrictUndefined,
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["datefmt"] = lambda value, fmt="%d/%m/%Y": value.strftime(fmt)
    try:
        template = env.get_template(name + TEMPLATE_SUFFIX)
    except TemplateNotFound as exc:
        available = ", ".join(list_templates(dirs)) or "none"
        raise RentalkitError(f"no template named {name!r} (available: {available})") from exc
    try:
        return template.render(**template_context(reservation), **(extra or {})).strip()
    except TemplateError as exc:
        raise RentalkitError(f"template {name!r} failed: {exc}") from exc


# ------------------------------------------------------------------ send and read


def send_message(
    backend: RentalBackend, store: Store, reservation: Reservation, body: str, *, deliver: bool
) -> bool:
    """Deliver only when `deliver` is set. Returns whether the message was sent."""
    require(backend, "send_messages", "sending messages")
    body = body.strip()
    if not body:
        raise RentalkitError("the message is empty")
    if DRAFT_MARK in body:
        raise RentalkitError(
            f"the message still holds a {DRAFT_MARK}: ...] note from a suggested reply: "
            "replace it before sending"
        )
    if not deliver:
        return False
    if reservation.backend != backend.name:
        raise RentalkitError(
            f"reservation {reservation.key} was last synced from {reservation.backend}; "
            f"run `rentalkit reservations sync` with {backend.name} before sending"
        )
    try:
        sent = backend.send_message(reservation.backend_id, body)
    except NotSentError:
        raise  # refused before anything left this machine
    except WriteError as exc:
        # The request had left and its answer did not come, or could not be read: the
        # reply may have gone out. The try is on record, like a reply that was taken.
        store.audit(backend.name, "message.send",
                    {"reservation": reservation.key, "characters": len(body),
                     "outcome": "unknown", "error": type(exc.__cause__ or exc).__name__})
        raise
    store.audit(backend.name, "message.send",
                {"reservation": reservation.key, "characters": len(body)})
    if sent is not None:
        # Taken, and delivered in the background: reading the conversation now would not
        # show it. It is kept as it was sent until a reading brings the platform's copy.
        store.add_sent(reservation, sent)
        return True
    try:
        sync_thread(backend, store, reservation)
    except BackendError:
        log.warning("thread refresh after send failed for reservation %s", reservation.backend_id)
    return True


def in_delivery(thread: list[Message]) -> bool:
    """Whether a reply sent from here is still kept as it was sent: the platform took
    it, and no reading of the conversation has shown it yet."""
    return any(m.pending for m in thread)


def mark_read(backend: RentalBackend, store: Store, reservation: Reservation) -> str:
    """Mark a thread read. Returns 'remote' or 'local' to say where the state lives."""
    where = "local"
    if backend.capabilities().mark_read and reservation.backend == backend.name:
        thread = store.thread(reservation.key, backend.name)
        ids = [
            m.id for m in thread
            if m.backend == backend.name and m.sender is Sender.guest and m.read is False
        ]
        if ids:
            backend.mark_read(ids)
        where = "remote"
    store.mark_local_read(reservation.key)
    return where
