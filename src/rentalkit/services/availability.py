"""The nights that cannot be booked, and opening the blocked ones again.

A night of the calendar is closed for one of two reasons the platform may name: it is
*reserved* (a stay), or it is *blocked* (closed by hand, by an imported calendar or by a
setting). Only a blocked night is ever opened here: a reserved one is left alone, and so
is a night that lies in a stay stored here, whatever the calendar calls it.

Opening is a write. It follows the rules of a price write: a plan first, which changes
nothing; then the write, a reading of the calendar after it, and an audit record
(`calendar.open`) however it ended.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from ..backends.base import OpensNights, RentalBackend
from ..backends.util import daterange
from ..errors import BackendError, NotSentError, NotSupportedError, RentalkitError, WriteError
from ..models import CalendarDay, ReservationStatus
from ..store import Store
from . import price_history
from .prices import settle_pauses

ACTION = "calendar.open"
FEATURE = "opening blocked nights"
BLOCKED = "blocked"
RESERVED = "reserved"
UNSAID = "not said"  # the platform says that the night cannot be booked, and not why


@dataclass(frozen=True)
class Run:
    """Consecutive nights that are closed for the same reason."""

    start: date
    end: date
    reason: str  # BLOCKED, RESERVED or UNSAID

    @property
    def nights(self) -> int:
        return (self.end - self.start).days + 1

    def __str__(self) -> str:
        return f"{self.start}" if self.start == self.end else f"{self.start}..{self.end}"


def is_closed(day: CalendarDay) -> bool:
    return day.available is False or day.reason in (BLOCKED, RESERVED)


def reason_of(day: CalendarDay) -> str:
    return day.reason if day.reason in (BLOCKED, RESERVED) else UNSAID


def runs(days: Iterable[tuple[date, str]]) -> list[Run]:
    """Nights with a reason as runs of consecutive nights with the same one."""
    found: list[Run] = []
    for day, reason in sorted(set(days)):
        last = found[-1] if found else None
        if last and last.reason == reason and (day - last.end).days == 1:
            found[-1] = Run(last.start, day, reason)
        else:
            found.append(Run(day, day, reason))
    return found


def closed(calendar: Iterable[CalendarDay]) -> list[Run]:
    """The nights of a calendar reading that cannot be booked."""
    return runs((day.day, reason_of(day)) for day in calendar if is_closed(day))


def supported(backend: RentalBackend) -> bool:
    return isinstance(backend, OpensNights)


def read(backend: RentalBackend, store: Store, first: date, last: date) -> list[Run]:
    """Read the calendar and say which of its nights cannot be booked. The platform is
    only read; what the reading shows of prices goes into the price history."""
    if last < first:
        raise RentalkitError("the last night is before the first")
    calendar = backend.get_calendar(first, last)
    price_history.note_calendar(store, backend.name, calendar)
    return closed(calendar)


@dataclass(frozen=True)
class OpenPlan:
    """What opening a span of nights would do. Nothing was changed."""

    first: date
    last: date
    nights: tuple[date, ...]  # blocked: these would be opened
    reserved: tuple[date, ...] = ()  # left alone
    unsaid: tuple[date, ...] = ()  # closed without a reason given: left alone
    in_a_stay: tuple[date, ...] = ()  # blocked, but in a stay stored here: left alone
    open_already: int = 0
    unknown: int = 0  # nights of the span the calendar did not return

    @property
    def to_open(self) -> list[Run]:
        return runs((day, BLOCKED) for day in self.nights)

    @property
    def notes(self) -> list[str]:
        """Why nights of the span are left as they are, one sentence each."""
        said = []
        for days, why in (
            (self.reserved, "reserved, and stay closed"),
            (self.in_a_stay, "blocked on the calendar but in a stay stored here, and stay "
                             "closed: `rentalkit reservations list` shows the stay"),
            (self.unsaid, "closed without a reason given, and stay closed: only a night "
                          "the platform calls blocked is opened"),
        ):
            if days:
                shown = ", ".join(str(run) for run in runs((day, "") for day in days)[:6])
                said.append(f"{len(days)} night(s) are {why} ({shown}).")
        if self.unknown:
            said.append(f"{self.unknown} night(s) of the span are not on the calendar that "
                        "was read.")
        return said


def make_plan(backend: RentalBackend, store: Store, first: date, last: date, *,
              today: date) -> OpenPlan:
    """Read the calendar and work out which nights of [first, last] would be opened.
    What the write would refuse is refused here already."""
    if not supported(backend):
        raise NotSupportedError(backend.name, FEATURE)
    if last < first:
        raise RentalkitError("the last night is before the first")
    if first < today:
        raise RentalkitError(f"{first} is in the past: give nights from {today} on")
    horizon = backend.capabilities().price_horizon_days
    if horizon is not None and last > today + timedelta(days=horizon):
        raise RentalkitError(
            f"{backend.name} takes calendar changes up to {horizon} days ahead (until "
            f"{today + timedelta(days=horizon)}); the span goes on until {last}.")
    calendar = backend.get_calendar(first, last)
    price_history.note_calendar(store, backend.name, calendar)
    stays = store.reservations(start=first, end=last, by="overlap")
    taken = {day for stay in stays if stay.status is not ReservationStatus.cancelled
             for day in daterange(stay.arrival, stay.departure) if day < stay.departure}
    nights, reserved, unsaid, in_a_stay = [], [], [], []
    for day in calendar:
        if not first <= day.day <= last or not is_closed(day):
            continue
        reason = reason_of(day)
        if reason == RESERVED:
            reserved.append(day.day)
        elif reason == UNSAID:
            unsaid.append(day.day)
        elif day.day in taken:
            in_a_stay.append(day.day)
        else:
            nights.append(day.day)
    seen = {day.day for day in calendar if first <= day.day <= last}
    span = (last - first).days + 1
    closed_count = len(nights) + len(reserved) + len(unsaid) + len(in_a_stay)
    return OpenPlan(first=first, last=last, nights=tuple(sorted(set(nights))),
                    reserved=tuple(reserved), unsaid=tuple(unsaid),
                    in_a_stay=tuple(in_a_stay), open_already=len(seen) - closed_count,
                    unknown=span - len(seen))


@dataclass
class Opened:
    """How a write ended that the platform took."""

    audit_id: int
    verified: bool  # the reading after the write shows every night as open
    still_closed: list[Run] = field(default_factory=list)
    waited: float = 0.0
    problem: str | None = None  # why the calendar could not be read after the write


def _runs_json(found: Iterable[Run]) -> list[list[str]]:
    return [[run.start.isoformat(), run.end.isoformat(), run.reason] for run in found]


def apply_plan(backend: RentalBackend, store: Store, plan: OpenPlan, *,
               sleep: Callable[[float], None] = time.sleep) -> Opened:
    """Open the nights of a plan, read the calendar again and store an audit record.

    Where the platform applies a write in the background, the reading is repeated for
    as long as the backend says such a write may take to show; nights that are still
    closed after that are returned, not raised. Raises WriteError when the write is
    refused or interrupted; the audit record is stored then too. A refusal made before
    anything was sent (NotSentError) passes through: there is nothing to record.
    """
    if not isinstance(backend, OpensNights):
        raise NotSupportedError(backend.name, FEATURE)
    if not plan.nights:
        raise RentalkitError("no blocked night to open in this span")
    nights = set(plan.nights)
    write_error: str | None = None
    try:
        backend.open_nights(list(plan.nights))
    except NotSentError:
        raise
    except BackendError as exc:
        write_error = str(exc)
        if isinstance(exc, WriteError):
            write_error += (". Part of the change may have been taken: read the list of "
                            "closed nights again")
    except KeyboardInterrupt:
        write_error = ("the write was interrupted. Part of it may have been taken: read "
                       "the list of closed nights again")
    result = Opened(audit_id=0, verified=False)
    result.problem = "the check did not finish"
    still: list[Run] = []
    try:
        pauses = (settle_pauses(backend.capabilities().write_settle_seconds)
                  if write_error is None else iter(()))
        while True:
            calendar = backend.get_calendar(plan.first, plan.last)
            still = closed(day for day in calendar if day.day in nights)
            pause = next(pauses, None) if still else None
            if pause is None:
                break
            sleep(pause)
            result.waited += pause
        price_history.note_calendar(store, backend.name, calendar)
        result.problem = None
    except BackendError as exc:
        result.problem = str(exc)
    except KeyboardInterrupt:
        result.problem = "the check was interrupted"
    finally:
        result.still_closed = still
        result.verified = write_error is None and result.problem is None and not still
        detail: dict[str, Any] = {
            "nights": _runs_json(plan.to_open),
            "count": len(plan.nights),
            "write_error": write_error,
            "read_error": result.problem,
            "verified": result.verified,
            "still_closed": None if result.problem else _runs_json(still),
        }
        result.audit_id = store.audit(backend.name, ACTION, detail)
    if write_error is not None:
        raise WriteError(f"{write_error.rstrip('. ')}. Audit record #{result.audit_id}.")
    return result


def outcome(name: str, plan: OpenPlan, done: Opened) -> str:
    """What became of a write the platform took, as one text."""
    count = len(plan.nights)
    if done.verified:
        return (f"{count} night(s) opened on {name} and checked: they can be booked "
                f"again. Audit record #{done.audit_id}.")
    if done.problem:
        return (f"{name} took the change for {count} night(s), but the calendar could "
                f"not be read after it ({done.problem}). Read the closed nights again in "
                f"a few minutes. Audit record #{done.audit_id}.")
    left = sum(run.nights for run in done.still_closed)
    shown = ", ".join(str(run) for run in done.still_closed[:6])
    return (f"{name} took the change for {count} night(s), but {left} still show as "
            f"closed after {done.waited:.0f} s ({shown}). The platform may apply it "
            "later; if they stay closed, a setting or an imported calendar closes them, "
            f"and that is changed on the platform itself. Audit record #{done.audit_id}.")
