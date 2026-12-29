"""The calendar month by month: which nights are reserved, blocked or open.

A day stands for the night that follows it, as everywhere in rentalkit. A night is
*reserved* when a confirmed stay stored here sleeps in it, or when the platform calls it
reserved; *blocked* when the platform says it cannot be booked and no stay holds it
(blocked by hand, by an imported calendar or by a setting of the platform); *open* when
it can be booked. The platform is asked about the nights from today on, at the moment
the page is shown: a night it does not return, or every night when it cannot be asked,
is *not read*. A night before today is *past* unless a stay held it.

An open night can still be impossible to book: a stay has to begin on an open night
whose minimum stay fits in the open nights that follow it, up to the next closed one.
Where no such arrival day lies before an open night of the same gap, that night is
marked *short* (the minimum stay is longer than the gap), as a channel such as Airbnb
greys it out. A gap that reaches past the nights that were read is not judged.

Nothing is written. The reading of the calendar keeps its prices in the price history,
as every reading of the calendar does.
"""

from __future__ import annotations

import calendar as stdcalendar
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from ..backends.base import RentalBackend
from ..backends.util import daterange
from ..errors import RentalkitError
from ..models import CalendarDay, Reservation, ReservationStatus
from ..store import Store
from . import availability
from .reservations import ACTIVE

RESERVED = "reserved"
BLOCKED = "blocked"
OPEN = "open"
UNKNOWN = "unknown"  # the platform was not asked, or did not return the night
PAST = "past"  # before today, and no stay held it

DEFAULT_MONTHS = 3
MAX_MONTHS = 12

WORDS = {RESERVED: "booked", BLOCKED: "blocked", OPEN: "free", UNKNOWN: "not read",
         PAST: "past"}


@dataclass(frozen=True)
class Day:
    """One square of a month: a day, and what holds the night that follows it."""

    day: date
    in_month: bool  # False for the days of the weeks around the month
    state: str = UNKNOWN
    stay: Reservation | None = None  # the confirmed stay that sleeps here
    arrival: bool = False  # a confirmed stay arrives on this day
    departure: bool = False  # a confirmed stay leaves on this day
    label: str = ""  # the stay's name, where it begins or begins a week
    price: Decimal | None = None  # what an open night costs, as the calendar holds it
    min_stay: int | None = None  # the minimum stay of an arrival on an open night
    short: bool = False  # open, but no stay can be booked over it (see the module)
    gap: int = 0  # for a short night: the open nights of its gap
    today: bool = False
    past: bool = False
    # How the stay is drawn: as a bar over its nights, one tone after the other.
    tone: int = 0  # 0 or 1, in turn from one stay to the next
    joins_prev: bool = False  # the same stay sleeps the night before
    joins_next: bool = False  # and the night after
    span: int = 0  # where the name is: the nights of the stay from here to the end of the week

    @property
    def about(self) -> str:
        """The same in words, for a reader who does not see the colours."""
        said = [name for name, on in (("departure", self.departure),
                                      ("arrival", self.arrival)) if on]
        said.append(WORDS[self.state])
        if self.short:
            said.append(f"cannot be booked: minimum stay {self.min_stay}, "
                        f"{self.gap} night(s) free")
        if self.stay is not None:
            said.append(stay_name(self.stay))
        return ("today, " if self.today else "") + ", ".join(said)


@dataclass(frozen=True)
class Run:
    """Free nights one after the other, `first` to `last`."""

    first: date
    last: date
    short: bool = False  # none of them can be booked: the minimum stay does not fit
    min_stay: int | None = None

    @property
    def nights(self) -> int:
        return (self.last - self.first).days + 1


@dataclass
class Month:
    first: date
    weeks: list[list[Day]]
    stays: list[Reservation] = field(default_factory=list)  # active stays with a night in it
    counts: dict[str, int] = field(default_factory=dict)  # nights of the month by state
    short: int = 0  # open nights of the month that cannot be booked
    arrivals: int = 0  # confirmed stays that arrive in the month
    guests: int = 0  # their guests (adults and children)
    free: list[Run] = field(default_factory=list)  # the free nights of the month, in runs

    @property
    def days(self) -> int:
        return stdcalendar.monthrange(self.first.year, self.first.month)[1]

    @property
    def occupancy_pct(self) -> Decimal:
        pct = Decimal(self.counts.get(RESERVED, 0)) * 100 / Decimal(self.days)
        return pct.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


@dataclass
class View:
    months: list[Month]
    problem: str | None = None  # why the platform could not be asked


def stay_name(stay: Reservation) -> str:
    return stay.first_name or stay.airbnb_code or stay.backend_id


def month_start(text: str, today: date) -> date:
    """The first day of a month written YYYY-MM; this month when the text is empty."""
    text = text.strip()
    if not text:
        return today.replace(day=1)
    try:
        year, month = (int(part) for part in text.split("-"))
        return date(year, month, 1)
    except ValueError:
        raise RentalkitError(f"month: write it as YYYY-MM, not {text!r}") from None


def short_nights(states: dict[date, tuple[str, CalendarDay]]) -> dict[date, int]:
    """The open nights no stay can be booked over, with the length of their gap. A gap
    is a run of open nights followed by a closed one; a stay may begin on a night of it
    whose minimum stay fits in the nights from there to the end of the gap, and then
    holds any night up to that end. A gap followed by a night that was not read is left
    out: how long it is, is not known."""
    gaps: list[list[date]] = []
    for night in sorted(states):
        if states[night][0] != availability.OPEN:
            continue
        if gaps and (night - gaps[-1][-1]).days == 1:
            gaps[-1].append(night)
        else:
            gaps.append([night])
    found: dict[date, int] = {}
    for gap in gaps:
        end = gap[-1]
        after = states.get(end + timedelta(days=1))
        if after is None:
            continue
        arrival = next((day for day in gap
                        if (states[day][1].min_stay or 1) <= (end - day).days + 1), None)
        for day in gap:
            if arrival is None or day < arrival:
                found[day] = len(gap)
    return found


def add_months(first: date, months: int) -> date:
    index = first.year * 12 + first.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def month_view(backend: RentalBackend, store: Store, first_month: date, today: date,
               count: int = DEFAULT_MONTHS) -> View:
    """`count` months from the month of `first_month` on, each as weeks of seven days,
    Monday first."""
    if not 1 <= count <= MAX_MONTHS:
        raise RentalkitError(f"months: from 1 to {MAX_MONTHS}")
    first = first_month.replace(day=1)
    last = add_months(first, count) - timedelta(days=1)
    stays = store.reservations(start=first, end=last, by="overlap", statuses=ACTIVE)
    sleeps: dict[date, Reservation] = {}
    tones: dict[str, int] = {}
    arrivals: set[date] = set()
    departures: set[date] = set()
    for stay in sorted(stays, key=lambda s: (s.arrival, s.key)):
        if stay.status is not ReservationStatus.confirmed or stay.departure <= stay.arrival:
            continue
        tones[stay.key] = len(tones) % 2
        arrivals.add(stay.arrival)
        departures.add(stay.departure)
        # (A night either side of the months too: a bar goes on from or into it.)
        for night in daterange(max(stay.arrival, first - timedelta(days=1)),
                               min(stay.departure - timedelta(days=1), last + timedelta(days=1))):
            sleeps.setdefault(night, stay)

    live: dict[date, tuple[str, CalendarDay]] = {}
    problem = None
    asked_from = max(first, today)
    if asked_from <= last:
        try:
            live = dict(availability.night_states(backend, store, asked_from, last))
        except RentalkitError as exc:
            problem = str(exc)

    short = short_nights(live)

    def state_of(night: date) -> str:
        if night in sleeps:
            return RESERVED
        if night < today:
            return PAST
        said = live.get(night)
        if said is None:
            return UNKNOWN
        if said[0] == availability.OPEN:
            return OPEN
        return RESERVED if said[0] == availability.RESERVED else BLOCKED

    months = []
    for offset in range(count):
        month_first = add_months(first, offset)
        month_last = add_months(month_first, 1) - timedelta(days=1)
        grid_first = month_first - timedelta(days=month_first.weekday())
        grid_last = month_last + timedelta(days=6 - month_last.weekday())
        squares: list[Day] = []
        counts = dict.fromkeys(WORDS, 0)
        for night in daterange(grid_first, grid_last):
            if not month_first <= night <= month_last:
                squares.append(Day(day=night, in_month=False))
                continue
            state = state_of(night)
            counts[state] += 1
            stay = sleeps.get(night)
            begins = stay is not None and (night == stay.arrival or night.weekday() == 0
                                           or night == month_first)
            said = live.get(night)
            calendar_day = said[1] if said is not None and state == OPEN else None
            squares.append(Day(
                day=night, in_month=True, state=state, stay=stay,
                arrival=night in arrivals, departure=night in departures,
                label=stay_name(stay) if begins and stay is not None else "",
                price=calendar_day.price if calendar_day else None,
                min_stay=calendar_day.min_stay if calendar_day else None,
                short=calendar_day is not None and night in short,
                gap=short.get(night, 0), today=night == today, past=night < today,
                tone=tones.get(stay.key, 0) if stay is not None else 0,
                joins_prev=_same(stay, sleeps.get(night - timedelta(days=1))),
                joins_next=_same(stay, sleeps.get(night + timedelta(days=1))),
                span=_span(stay, sleeps, night, month_last) if begins else 0))
        weeks = [squares[start:start + 7] for start in range(0, len(squares), 7)]
        in_month = [stay for stay in stays
                    if stay.arrival <= month_last and stay.departure > month_first]
        arriving = [stay for stay in in_month if stay.status is ReservationStatus.confirmed
                    and month_first <= stay.arrival <= month_last]
        months.append(Month(first=month_first, weeks=weeks, stays=in_month, counts=counts,
                            short=sum(1 for day in squares if day.short),
                            arrivals=len(arriving),
                            guests=sum(stay.guests for stay in arriving),
                            free=free_runs(squares)))
    return View(months=months, problem=problem)


def _same(stay: Reservation | None, other: Reservation | None) -> bool:
    return stay is not None and other is not None and other.key == stay.key


def _span(stay: Reservation | None, sleeps: dict[date, Reservation], night: date,
          month_last: date) -> int:
    """The nights the stay holds from `night` to the end of its week and of the month."""
    span = 0
    while (_same(stay, sleeps.get(night)) and night <= month_last
           and (span == 0 or night.weekday() != 0)):
        span += 1
        night += timedelta(days=1)
    return span


def free_runs(squares: list[Day]) -> list[Run]:
    """The free nights of a month, as runs of nights one after the other."""
    runs: list[list[Day]] = []
    for square in squares:
        if not square.in_month or square.state != OPEN:
            continue
        if runs and runs[-1][-1].day == square.day - timedelta(days=1):
            runs[-1].append(square)
        else:
            runs.append([square])
    return [Run(first=run[0].day, last=run[-1].day, short=all(day.short for day in run),
                min_stay=max((day.min_stay or 0 for day in run), default=0) or None)
            for run in runs]
