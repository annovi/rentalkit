"""The nights that cannot be booked, and closing and opening nights by hand.

A night of the calendar is closed because it is *reserved* (a stay) or because it is
*blocked* (closed by hand, by an imported calendar or by a setting). Some platforms say
which; where one only says that the night cannot be booked, a night that lies in a stay
counts as reserved and any other one is listed as *closed*.

A night is opened only when it is blocked or closed and lies in no stay: the stays are
asked from the platform for this at that moment, since the ones stored here may be
behind it. A night is blocked only when it can be booked now.

Both are writes. They follow the rules of a price write: a plan first, which changes
nothing; then the write, a reading of the calendar after it, and an audit record
(`calendar.open`, `calendar.block`) however it ended.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from ..backends.base import RentalBackend, SetsAvailability
from ..backends.util import daterange
from ..errors import BackendError, NotSentError, NotSupportedError, RentalkitError, WriteError
from ..models import CalendarDay, ReservationStatus
from ..store import Store
from . import price_history
from .prices import settle_pauses

OPEN_ACTION = "calendar.open"
BLOCK_ACTION = "calendar.block"
FEATURE = "blocking and opening nights"
BLOCKED = "blocked"  # the platform says so
RESERVED = "reserved"  # the platform says so, or the night lies in a stay
CLOSED = "closed"  # cannot be booked; the platform does not say why, and no stay is known
OPEN = "open"  # can be booked (`night_states` only)


@dataclass(frozen=True)
class Run:
    """Consecutive nights in the same state."""

    start: date
    end: date
    reason: str  # BLOCKED, RESERVED or CLOSED; "" where the state is not the point

    @property
    def nights(self) -> int:
        return (self.end - self.start).days + 1

    def __str__(self) -> str:
        return f"{self.start}" if self.start == self.end else f"{self.start}..{self.end}"


def runs(days: Iterable[tuple[date, str]]) -> list[Run]:
    """Nights with a state as runs of consecutive nights in the same one."""
    found: list[Run] = []
    for day, reason in sorted(set(days)):
        last = found[-1] if found else None
        if last and last.reason == reason and (day - last.end).days == 1:
            found[-1] = Run(last.start, day, reason)
        else:
            found.append(Run(day, day, reason))
    return found


def _shown(days: Iterable[date], limit: int = 6) -> str:
    found = runs((day, "") for day in days)
    more = len(found) - limit
    return ", ".join(str(run) for run in found[:limit]) + (f" and {more} more" if more > 0 else "")


def is_closed(day: CalendarDay) -> bool:
    return day.available is False or day.reason in (BLOCKED, RESERVED)


def supported(backend: RentalBackend) -> bool:
    return isinstance(backend, SetsAvailability)


def _calendar(backend: RentalBackend, store: Store, first: date, last: date) -> list[CalendarDay]:
    """The calendar a block is written to, where the platform has one of its own for
    that; else the calendar of the prices. What the reading shows of prices goes into
    the price history."""
    if isinstance(backend, SetsAvailability):
        calendar = backend.get_availability(first, last)
    else:
        calendar = backend.get_calendar(first, last)
    price_history.note_calendar(store, backend.name, calendar)
    return calendar


def _taken(backend: RentalBackend, store: Store, first: date, last: date, *,
           live: bool) -> set[date]:
    """The nights of [first, last] that lie in a stay: one stored here and, with
    `live`, one the platform lists at this moment. A cancelled stay holds no night."""
    stays = list(store.reservations(start=first, end=last, by="overlap"))
    if live:
        stays.extend(backend.list_reservations(first, last))
    return {day for stay in stays if stay.status is not ReservationStatus.cancelled
            for day in daterange(stay.arrival, stay.departure)
            if day < stay.departure and first <= day <= last}


def _reason(day: CalendarDay, taken: set[date]) -> str:
    if day.reason in (BLOCKED, RESERVED):
        return day.reason
    return RESERVED if day.day in taken else CLOSED


def night_states(backend: RentalBackend, store: Store, first: date,
                 last: date) -> dict[date, tuple[str, CalendarDay]]:
    """Every night of [first, last] that the calendar returns, with its state: OPEN for
    one that can be booked, else why it cannot (BLOCKED, RESERVED or CLOSED, as `read`
    says). A night the calendar does not return is not in the answer. Nothing is
    written."""
    if last < first:
        raise RentalkitError("the last night is before the first")
    calendar = _calendar(backend, store, first, last)
    unsaid = any(day.reason not in (BLOCKED, RESERVED) for day in calendar if is_closed(day))
    taken = _taken(backend, store, first, last, live=unsaid)
    return {day.day: (_reason(day, taken) if is_closed(day) else OPEN, day)
            for day in calendar}


def read(backend: RentalBackend, store: Store, first: date, last: date) -> list[Run]:
    """Read the calendar and say which of its nights cannot be booked, and why. Nothing
    is written. Where the platform does not say why a night is closed, its stays are
    asked too, to tell a reserved night from another closed one."""
    states = night_states(backend, store, first, last)
    return runs((night, state) for night, (state, _) in states.items() if state != OPEN)


@dataclass(frozen=True)
class Plan:
    """What opening or blocking a span of nights would do. Nothing was changed."""

    first: date
    last: date
    available: bool  # True: nights are opened. False: nights are blocked.
    nights: tuple[date, ...]  # the nights that would change
    reserved: tuple[date, ...] = ()  # an opening leaves these closed
    in_a_stay: tuple[date, ...] = ()  # called blocked, but in a stay: left closed too
    already: int = 0  # nights that are in the wanted state already
    unknown: int = 0  # nights of the span the calendar did not return

    @property
    def verb(self) -> str:
        return "open" if self.available else "block"

    @property
    def to_change(self) -> list[Run]:
        return runs((day, "") for day in self.nights)

    @property
    def notes(self) -> list[str]:
        """Why nights of the span are left as they are, one sentence each."""
        said = []
        if self.reserved:
            said.append(f"{len(self.reserved)} night(s) are reserved, and stay closed "
                        f"({_shown(self.reserved)}).")
        if self.in_a_stay:
            said.append(f"{len(self.in_a_stay)} night(s) are blocked on the calendar but "
                        f"lie in a stay, and stay closed ({_shown(self.in_a_stay)}).")
        if self.unknown:
            said.append(f"{self.unknown} night(s) of the span are not on the calendar that "
                        "was read.")
        return said


def make_plan(backend: RentalBackend, store: Store, first: date, last: date, *,
              today: date, available: bool = True) -> Plan:
    """Read the calendar and work out which nights of [first, last] would be opened
    (`available`) or blocked. What the write would refuse is refused here already."""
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
    calendar = [day for day in _calendar(backend, store, first, last)
                if first <= day.day <= last]
    span = (last - first).days + 1
    closed = [day for day in calendar if is_closed(day)]
    if not available:
        nights = sorted({day.day for day in calendar if not is_closed(day)})
        return Plan(first=first, last=last, available=False, nights=tuple(nights),
                    already=len(closed), unknown=span - len(calendar))
    # The stays as the platform lists them now: a booking made a minute ago must not
    # be opened because it is not stored here yet.
    taken = _taken(backend, store, first, last, live=True) if closed else set()
    nights, reserved, in_a_stay = [], [], []
    for day in closed:
        if _reason(day, taken) == RESERVED:
            reserved.append(day.day)
        elif day.day in taken:
            in_a_stay.append(day.day)
        else:
            nights.append(day.day)
    return Plan(first=first, last=last, available=True, nights=tuple(sorted(set(nights))),
                reserved=tuple(reserved), in_a_stay=tuple(in_a_stay),
                already=len(calendar) - len(closed), unknown=span - len(calendar))


@dataclass
class Done:
    """How a write ended that the platform took."""

    audit_id: int
    verified: bool  # the reading after the write shows every night as wanted
    unchanged: list[Run] = field(default_factory=list)  # nights still in the old state
    waited: float = 0.0
    problem: str | None = None  # why the calendar could not be read after the write


def _runs_json(found: Iterable[Run]) -> list[list[str]]:
    return [[run.start.isoformat(), run.end.isoformat()] for run in found]


def apply_plan(backend: RentalBackend, store: Store, plan: Plan, *,
               sleep: Callable[[float], None] = time.sleep) -> Done:
    """Write the nights of a plan, read the calendar again and store an audit record.

    Where the platform applies a write in the background, the reading is repeated for
    as long as the backend says such a write may take to show; nights that still show
    the old state after that are returned, not raised. Raises WriteError when the write
    is refused or interrupted; the audit record is stored then too. A refusal made
    before anything was sent (NotSentError) passes through: there is nothing to record.
    """
    if not isinstance(backend, SetsAvailability):
        raise NotSupportedError(backend.name, FEATURE)
    if not plan.nights:
        raise RentalkitError(f"no night to {plan.verb} in this span")
    nights = set(plan.nights)
    again = "read the list of closed nights again"
    write_error: str | None = None
    try:
        backend.set_availability(list(plan.nights), plan.available)
    except NotSentError:
        raise
    except BackendError as exc:
        write_error = str(exc)
        if isinstance(exc, WriteError):
            write_error = (f"{write_error.rstrip('. ')}. Part of the change may have been "
                           f"taken: {again}")
    except KeyboardInterrupt:
        write_error = f"the write was interrupted. Part of it may have been taken: {again}"
    result = Done(audit_id=0, verified=False, problem="the check did not finish")
    unchanged: list[Run] = []
    try:
        pauses = (settle_pauses(backend.capabilities().write_settle_seconds)
                  if write_error is None else iter(()))
        while True:
            calendar = backend.get_availability(plan.first, plan.last)
            unchanged = runs((day.day, "") for day in calendar
                             if day.day in nights and is_closed(day) == plan.available)
            pause = next(pauses, None) if unchanged else None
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
        result.unchanged = unchanged
        result.verified = write_error is None and result.problem is None and not unchanged
        detail: dict[str, Any] = {
            "nights": _runs_json(plan.to_change),
            "count": len(plan.nights),
            "available": plan.available,
            "write_error": write_error,
            "read_error": result.problem,
            "verified": result.verified,
            "unchanged": None if result.problem else _runs_json(unchanged),
        }
        result.audit_id = store.audit(
            backend.name, OPEN_ACTION if plan.available else BLOCK_ACTION, detail)
    if write_error is not None:
        raise WriteError(f"{write_error.rstrip('. ')}. Audit record #{result.audit_id}.")
    return result


def outcome(name: str, plan: Plan, done: Done) -> str:
    """What became of a write the platform took, as one text."""
    count = len(plan.nights)
    record = f"Audit record #{done.audit_id}."
    if done.verified:
        if plan.available:
            return (f"{count} night(s) opened on {name} and checked: they can be booked "
                    f"again. {record}")
        return (f"{count} night(s) blocked on {name} and checked: they cannot be booked. "
                f"{record}")
    if done.problem:
        return (f"{name} took the change for {count} night(s), but the calendar could "
                f"not be read after it ({done.problem}). Read the closed nights again in "
                f"a few minutes. {record}")
    left = sum(run.nights for run in done.unchanged)
    shown = ", ".join(str(run) for run in done.unchanged[:6])
    state = "closed" if plan.available else "open"
    why = ("if they stay closed, a setting or an imported calendar closes them, and that "
           "is changed on the platform itself" if plan.available else
           "if they stay open, block them on the platform itself")
    return (f"{name} took the change for {count} night(s), but {left} still show as "
            f"{state} after {done.waited:.0f} s ({shown}). The platform may apply it "
            f"later; {why}. {record}")
