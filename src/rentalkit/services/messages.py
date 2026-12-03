"""F2: sync threads, inbox, templates, send, mark read."""

from __future__ import annotations

import logging
import re
from collections import deque
from collections.abc import Collection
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
# The kinds of a reading that failed (see `FailedReadings`).
TOO_SOON = "too soon"
REFUSED = "refused"
NO_ANSWER = "no answer"
# What the control ends with (see `control_reading`), besides NO_ANSWER.
GIVEN = "given"
NOT_GIVEN = "not given"
# After this many conversations answered with HTTP 403 in a run that was given no
# conversation yet, the run asks for the control: one conversation that was read before.
MAX_FORBIDDEN_UNCHECKED = 3
# How many conversations read before are asked for as the control.
MAX_CONTROLS = 3
# How many reservations one reason names in a report before the rest is counted: the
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
    # The reservation key (the booking code) of each of them, by reservation id.
    codes: dict[str, str] = field(default_factory=dict)
    # Attachments seen in this run, with any inline content still in memory.
    fresh_attachments: dict[tuple[str, int], Attachment] = field(default_factory=dict)
    # Whether the reading was given up because the platform does not answer.
    gave_up: bool = False

    def fail(self, reservation: Reservation, reason: str) -> None:
        self.failed.append(reservation.backend_id)
        self.reasons[reservation.backend_id] = reason
        self.codes[reservation.backend_id] = reservation.key

    def failures(self, of: Collection[str] | None = None) -> str:
        """The distinct reasons, each with the reservations it stands for, named by
        booking code as everywhere else: codes, status codes and class names only, so
        the text can go into a log. With `of`, only these of the failed ones (reservation
        ids)."""
        by_reason: dict[str, list[str]] = {}
        for reservation_id in self.failed:
            if of is not None and reservation_id not in of:
                continue
            reason = self.reasons.get(reservation_id, "reason not kept")
            by_reason.setdefault(reason, []).append(
                self.codes.get(reservation_id, reservation_id))
        return "; ".join(f"{reason} ({_named(reason, codes)})"
                         for reason, codes in by_reason.items())


def _named(reason: str, codes: list[str]) -> str:
    """The reservations a reason stands for. Those that were not tried are counted, not
    named: they can be every booking of two years, and nothing is to be done about one
    of them. Of the others the first few are named and the rest counted."""
    if reason == NOT_TRIED:
        return f"{len(codes)} conversation{'s' if len(codes) > 1 else ''}"
    shown = ", ".join(codes[:MAX_IDS_NAMED])
    more = f" and {len(codes) - MAX_IDS_NAMED} more" if len(codes) > MAX_IDS_NAMED else ""
    return f"reservation{'s' if len(codes) > 1 else ''} {shown}{more}"


def refused_in_a_row(store: Store, backend_name: str, result: MessageSync) -> dict[str, int]:
    """Of the conversations this reading could not read, those the platform refused by
    itself: this run's answer is the refusal on record. By reservation id, each with how
    many times in a row it was refused, this run's included.

    From MAX_REFUSALS times on, a report must not say of such a conversation that the
    next run reads it: every run that reaches it asks for it, and is refused. One that
    got no answer this time is not among them, whatever is on record for it.
    """
    on_record = store.refusals(backend_name)
    found: dict[str, int] = {}
    for reservation_id in result.failed:
        count, answer = on_record.get(result.codes.get(reservation_id, ""), (0, ""))
        if count and answer == result.reasons.get(reservation_id):
            found[reservation_id] = count
    return found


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


def failure_kind(backend: RentalBackend, exc: Exception) -> str:
    """Which kind of failure a reading ended with (see `FailedReadings`): TOO_SOON,
    REFUSED or NO_ANSWER. An error about the credentials themselves is none of them and
    is raised as it is: HTTP 401, or no credentials at all. HTTP 403 comes as an
    AuthError too, but it can be the platform's answer about one conversation."""
    if not isinstance(exc, BackendError):
        return NO_ANSWER  # an answer this program could not handle: not the platform's "no"
    status = _status(exc)
    if isinstance(exc, AuthError) and status != 403:
        raise exc
    if status == 429:
        return TOO_SOON
    return NO_ANSWER if _unanswered(backend, exc) else REFUSED


def control_reading(backend: RentalBackend, store: Store, but: Collection[str] = ()) -> str:
    """Ask for one conversation that was read before, to see whether the platform gives
    conversations to these credentials at all. The one read last comes first; those in
    `but` are not asked. The answer is only looked at, never stored.

    GIVEN when one is handed out. NO_ANSWER when the platform does not answer: that ends
    the check. NOT_GIVEN when there is none to ask, or when each one asked (MAX_CONTROLS
    at most) was refused itself or could not be asked for the limit of readings a
    minute. What ends a run ends this too: HTTP 401, or a rate limit that does not pass.
    """
    asked = 0
    for key in store.last_read_threads(backend.name):
        if asked == MAX_CONTROLS:
            break
        if key in but:
            continue
        reservation = store.find_reservation(key, backend.name)
        if reservation is None or reservation.backend != backend.name:
            continue
        asked += 1
        try:
            backend.list_messages(reservation.backend_id)
        except RateLimitError:
            raise
        except BackendError as exc:
            kind = failure_kind(backend, exc)
            log.info("control reading of reservation %s: %s", reservation.backend_id, kind)
            if kind == NO_ANSWER:
                return NO_ANSWER
            continue
        log.info("control reading of reservation %s: given", reservation.backend_id)
        return GIVEN
    return NOT_GIVEN


def refused_alone(backend: RentalBackend, store: Store, key: str, exc: AuthError) -> bool:
    """Whether an HTTP 403 for the conversation of `key` is about that conversation and
    not about the credentials: the platform gives another one to the same credentials."""
    return _status(exc) == 403 and control_reading(backend, store, {key}) == GIVEN


class FailedReadings:
    """What a run that reads many conversations makes of the ones it could not read.
    Written once, for the sync of the messages, for the reading of earlier conversations
    and for the reading of those whose pictures wait (services/documents.py).

    A reading that failed is one of three kinds. The limit of readings a minute (HTTP
    429) says nothing and counts for nothing. A refusal is the platform's answer about
    one conversation: a 4xx, or a 5xx that the client of this backend does not try
    again. It is counted against the conversation (`Store.note_reading_failed(...,
    refused=...)`) and does not stop the others. Anything else is no answer: it is never
    counted against the conversation, and after `limit` of them in a row the run stops
    asking, because the platform is taken not to be answering. `unanswered` names the
    conversations that got no answer in this run: once the run has stopped asking,
    nothing is taken to be wrong with any of them.

    HTTP 403 is a refusal too, but it comes as an AuthError, and it may also mean that
    these credentials read no conversation at all. It is about the one conversation only
    when the platform is seen to give others to the same credentials. So it counts when
    the same run is given another conversation, before or after it. Until then it is
    held: the failed try goes on record at once, so that the conversation comes behind
    the others next time, and the count is added when the proof comes.

    When MAX_FORBIDDEN_UNCHECKED conversations answered HTTP 403 and the run was given
    none so far, and again at the end of a run that still holds one, the run asks for a
    control: a conversation that was read before (`control_reading`). When it is given,
    what is held counts and the run goes on. When it is not, the first HTTP 403 is
    raised as the AuthError it is: the credentials may really not read conversations. A
    run that has stopped asking does not ask for the control either.

    When the platform is not answering (the run stopped asking, or the control got no
    answer), nothing new can be shown. An HTTP 403 for a conversation that already has
    a counted HTTP 403 on record needs no showing: an earlier run saw that it is about
    that conversation. It is not raised then, and no count is added, as for the
    conversations that got no answer: the run reports a platform that does not answer,
    not credentials to replace.

    HTTP 401 is none of all this: the credentials were rejected, and that error ends the
    run at once.

    `before` names the conversations that a step before this one, in the same run, asked
    for and could not read: what that step made of each stands. When this step asks for
    one of them again (the download step does, for a picture that waits), a refusal is
    put on record as a failed try without a count, and an HTTP 403 for it is not held:
    one run counts one refusal of a conversation once.
    """

    def __init__(
        self, backend: RentalBackend, store: Store, *, limit: int = MAX_FAILURES_IN_A_ROW,
        before: Collection[str] = (),
    ) -> None:
        self._backend = backend
        self._store = store
        self._limit = limit
        self._before = set(before)
        self._asked: set[str] = set()
        self._shown = False  # the run was given a conversation
        self._forbidden: dict[str, Exception] = {}  # HTTP 403 held, each with its error
        self.in_a_row = 0  # readings in a row without an answer
        self.unanswered: set[str] = set()  # the conversations that got no answer

    @property
    def stopped(self) -> bool:
        """Whether the run should ask for no further conversation: the platform does
        not answer."""
        return self.in_a_row >= self._limit

    def given(self, key: str) -> None:
        """The platform handed out this conversation: it is there, and these credentials
        read conversations. An HTTP 403 that is held counts from now on."""
        self._asked.add(key)
        self.in_a_row = 0
        self._proof()

    def failed(self, key: str, exc: Exception) -> str:
        """Take note of a reading that failed, and return its kind. Raises the error
        itself when it ends the run (see `failure_kind`), and the AuthError of a held
        HTTP 403 when the control that is asked for then is not given."""
        kind = failure_kind(self._backend, exc)
        self._asked.add(key)
        again = key in self._before  # the step before has dealt with it in this run
        held = (kind == REFUSED and isinstance(exc, AuthError) and not self._shown
                and not again)
        counted = kind == REFUSED and not held and not again
        self._store.note_reading_failed(
            self._backend.name, key, refused=failure_reason(exc) if counted else None)
        if kind == REFUSED:
            self.in_a_row = 0  # the platform is there: this says nothing about the others
        elif kind == NO_ANSWER:
            self.in_a_row += 1
            self.unanswered.add(key)
        if held:
            self._forbidden[key] = exc
            if len(self._forbidden) >= MAX_FORBIDDEN_UNCHECKED:
                self._control()
        return kind

    def close(self) -> None:
        """The run has asked for all it is going to ask for. An HTTP 403 that is still
        held is put to the control, unless the run stopped asking; without a control
        that is given, it is raised, unless it is on record as its conversation's own."""
        if self._forbidden and not self.stopped:
            self._control()
        elif self._forbidden:
            self._known()
        self._unexplained()

    def _proof(self) -> None:
        """The platform gave a conversation: every HTTP 403 that is held is about the
        conversation it is held for."""
        self._shown = True
        held, self._forbidden = self._forbidden, {}
        for key, exc in held.items():
            self._store.note_reading_failed(self._backend.name, key,
                                            refused=failure_reason(exc))

    def _control(self) -> None:
        outcome = control_reading(self._backend, self._store, self._asked)
        if outcome == GIVEN:
            self._proof()
        elif outcome == NO_ANSWER:
            self._known()
        self._unexplained()

    def _known(self) -> None:
        """The platform is not answering: let go of every HTTP 403 that is held for a
        conversation with a counted HTTP 403 on record. It stays uncounted in this run."""
        on_record = self._store.refusals(self._backend.name)
        self._forbidden = {key: exc for key, exc in self._forbidden.items()
                           if on_record.get(key, (0, ""))[1] != failure_reason(exc)}

    def _unexplained(self) -> None:
        """Raise the first HTTP 403 that nothing showed to be about one conversation."""
        held, self._forbidden = self._forbidden, {}
        if held:
            raise next(iter(held.values()))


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

    HTTP 403 for one conversation does not end the run either, when the platform gives
    other conversations to the same credentials: it is that conversation's refusal, and
    the others are read. When nothing shows that, it is raised as the AuthError it is
    (see `FailedReadings`). HTTP 401 ends the run at once.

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
    rule = FailedReadings(backend, store)
    while waiting:
        # After some in a row without an answer: one more, from the other end of the list.
        last_try = rule.stopped
        reservation = waiting.pop() if last_try else waiting.popleft()
        try:
            messages = backend.list_messages(reservation.backend_id)
        except RateLimitError:
            raise
        except BackendError as exc:
            kind = failure_kind(backend, exc)  # raises what ends the run: HTTP 401
            reason = failure_reason(exc)
            log.warning("conversation of reservation %s not read: %s", reservation.backend_id,
                        reason)
            result.fail(reservation, reason)
            if reservation.key in kept:
                store.settle_unread(reservation.key)
            rule.failed(reservation.key, exc)
            if last_try and kind == NO_ANSWER:
                break
            continue
        rule.given(reservation.key)
        result.threads += 1
        # Pictures are wanted of the stays that touch the days from `days` ago to `end`.
        recent = reservation.departure >= pictures_from and reservation.arrival <= end
        result.new_messages += store.upsert_messages(reservation, messages,
                                                     attachments=recent and downloads)
        for message in messages if recent else []:
            for attachment in message.attachments:
                result.fresh_attachments[(attachment.message_id, attachment.index)] = attachment
    if rule.stopped:
        result.gave_up = True
        _leave_for_the_next_run(list(waiting), result)
    rule.close()
    return result


def _leave_for_the_next_run(left: list[Reservation], result: MessageSync) -> None:
    """The platform does not answer: the conversations not read yet are not tried."""
    for reservation in left:
        result.fail(reservation, NOT_TRIED)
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
