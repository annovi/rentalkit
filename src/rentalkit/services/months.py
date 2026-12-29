"""The calendar month by month: which nights are reserved, blocked or open.

A day stands for the night that follows it, as everywhere in rentalkit. A night is
*reserved* when a confirmed stay stored here sleeps in it, or when the platform calls it
reserved; *blocked* when the platform says it cannot be booked and no stay holds it
(blocked by hand, by an imported calendar or by a setting of the platform); *open* when
it can be booked. The platform is asked about the nights from today on, at the moment
the page is shown: a night it does not return, or every night when it cannot be asked,
is *not read*. A night before today is *past* unless a stay held it.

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

WORDS = {RESERVED: "reserved", BLOCKED: "blocked", OPEN: "open", UNKNOWN: "not read",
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
    today: bool = False
    past: bool = False

    @property
    def about(self) -> str:
        """The same in words, for a reader who does not see the colours."""
        said = [name for name, on in (("departure", self.departure),
                                      ("arrival", self.arrival)) if on]
        said.append(WORDS[self.state])
        if self.stay is not None:
            said.append(stay_name(self.stay))
        return ("today, " if self.today else "") + ", ".join(said)


@dataclass
class Month:
    first: date
    weeks: list[list[Day]]
    stays: list[Reservation] = field(default_factory=list)  # active stays with a night in it
    counts: dict[str, int] = field(default_factory=dict)  # nights of the month by state
    arrivals: int = 0  # confirmed stays that arrive in the month
    guests: int = 0  # their guests (adults and children)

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
    arrivals: set[date] = set()
    departures: set[date] = set()
    for stay in sorted(stays, key=lambda s: (s.arrival, s.key)):
        if stay.status is not ReservationStatus.confirmed or stay.departure <= stay.arrival:
            continue
        arrivals.add(stay.arrival)
        departures.add(stay.departure)
        for night in daterange(max(stay.arrival, first), min(stay.departure - timedelta(days=1),
                                                             last)):
            sleeps.setdefault(night, stay)

    live: dict[date, tuple[str, CalendarDay]] = {}
    problem = None
    asked_from = max(first, today)
    if asked_from <= last:
        try:
            live = dict(availability.night_states(backend, store, asked_from, last))
        except RentalkitError as exc:
            problem = str(exc)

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
            price = said[1].price if said is not None and state == OPEN else None
            squares.append(Day(
                day=night, in_month=True, state=state, stay=stay,
                arrival=night in arrivals, departure=night in departures,
                label=stay_name(stay) if begins and stay is not None else "",
                price=price, today=night == today, past=night < today))
        weeks = [squares[start:start + 7] for start in range(0, len(squares), 7)]
        in_month = [stay for stay in stays
                    if stay.arrival <= month_last and stay.departure > month_first]
        arriving = [stay for stay in in_month if stay.status is ReservationStatus.confirmed
                    and month_first <= stay.arrival <= month_last]
        months.append(Month(first=month_first, weeks=weeks, stays=in_month, counts=counts,
                            arrivals=len(arriving),
                            guests=sum(stay.guests for stay in arriving)))
    return View(months=months, problem=problem)
