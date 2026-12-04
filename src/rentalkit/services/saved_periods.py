"""The saved periods and the calendar of the platform: what the calendar holds, taking
its prices over as periods, and taking a period out of the calendar again.

No platform can clear a price through its API: removing a period writes the ordinary
price back over its nights. That write, like every other, goes through
`prices.make_plan` and `prices.apply_plan`: a plan that shows every change, the reading
after the write, the audit record. Nothing here asks for the typed confirmation; that
is for whoever shows the plan.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from ..backends.base import CalendarDefaults, RentalBackend
from ..backends.util import daterange
from ..errors import RentalkitError, WriteError
from ..models import MOVES, CalendarDay, PriceRange, SavedPeriod, weekend_night
from ..store import Store
from . import price_history, prices
from .periods import names_of, number, plain, years_of
from .prices import Applied, Night, PricePlan

# How many runs of nights a check names for a period that does not show its price.
SHOWN_RUNS = 3
# How far ahead of today the calendar is read to see on which nights the platform asks
# its weekend rate.
WEEKEND_PROBE_DAYS = 56
REMOVE_ORIGIN = "periods.remove"


@dataclass(frozen=True)
class Run:
    """Consecutive nights on which the calendar shows one price and one minimum stay."""

    start: date
    end: date  # inclusive
    price: Decimal
    min_stay: int | None

    @property
    def nights(self) -> int:
        return (self.end - self.start).days + 1


@dataclass(frozen=True)
class PeriodCheck:
    """One saved period against the calendar."""

    period: SavedPeriod
    nights: int  # its nights inside the span that was read
    unpriced: int  # of these, the nights the platform gave without a price: left out
    off: int  # the nights that do not show its price, or its minimum stay if it has one
    first_off: date | None  # the first such night
    shown: tuple[Run, ...]  # what these nights show instead: the first runs, three at most
    more_runs: int  # how many runs there are beyond those

    @property
    def ok(self) -> bool:
        return self.off == 0


@dataclass(frozen=True)
class Check:
    """What the calendar of the platform holds between two nights."""

    backend: str
    first: date
    last: date
    # The ordinary price the other prices were told from: as given, else as the platform
    # says. `nightly` None: not known, so `other` lists every run outside the periods.
    nightly: Decimal | None
    weekend: Decimal | None
    periods: list[PeriodCheck]  # the saved periods that have nights in the span
    other: list[Run]  # prices outside every saved period that are not the ordinary one
    notes: list[str]
    defaults: CalendarDefaults | None = None  # what the platform said, when it was asked


def _runs(days: Iterable[CalendarDay]) -> list[Run]:
    """Days that have a price, as runs of consecutive nights with the same price and
    minimum stay."""
    runs: list[Run] = []
    for day in sorted(days, key=lambda d: d.day):
        if day.price is None:
            continue
        last = runs[-1] if runs else None
        if (last is not None and last.end == day.day - timedelta(days=1)
                and last.price == day.price and last.min_stay == day.min_stay):
            runs[-1] = Run(last.start, day.day, last.price, last.min_stay)
        else:
            runs.append(Run(day.day, day.day, day.price, day.min_stay))
    return runs


def _span(first: date, last: date) -> None:
    if last < first:
        raise RentalkitError(f"The last night {last} is before the first night {first}.")


def check(
    backend: RentalBackend, store: Store, *, first: date, last: date,
    nightly: Decimal | None = None, weekend: Decimal | None = None,
) -> Check:
    """Compare the saved periods with the calendar of the platform for `first`..`last`.

    One reading of the calendar. For every saved period with nights in the span: how
    many of them do not show its price (the weekend price on the nights of Friday and
    Saturday), or its minimum stay when it has one and the platform shows one, the first
    such night, and what they show instead. "Other prices": the runs of nights outside
    every saved period whose price is neither the nightly nor the weekend rate.

    `nightly` and `weekend` are the ordinary prices. Without `nightly` the platform is
    asked, where it can say (`calendar_defaults`); what it could not say is a note. With
    no ordinary price known, every run outside the saved periods is listed, and a note
    says so. Nights the platform gives without a price are left out everywhere.
    Nothing is changed, here or on the platform.
    """
    _span(first, last)
    calendar = backend.get_calendar(first, last)
    price_history.note_calendar(store, backend.name, calendar)
    saved = store.periods(first=first, last=last)
    notes: list[str] = []
    defaults: CalendarDefaults | None = None
    if nightly is None and backend.capabilities().calendar_defaults:
        defaults = backend.calendar_defaults()
        notes.extend(defaults.problems)
        nightly = defaults.nightly
        if weekend is None:
            weekend = defaults.weekend
    priced = {day.day: day for day in calendar
              if day.price is not None and first <= day.day <= last}
    if not priced:
        notes.append(f"{backend.name} gave no price for any night of this span.")

    checks: list[PeriodCheck] = []
    covered: set[date] = set()
    for period in saved:
        low, high = max(period.start, first), min(period.end, last)
        off: list[CalendarDay] = []
        unpriced = 0
        for day in daterange(low, high):
            covered.add(day)
            live = priced.get(day)
            if live is None:
                unpriced += 1
            elif live.price != period.price_on(day) or (
                    period.min_stay is not None and live.min_stay is not None
                    and live.min_stay != period.min_stay):
                off.append(live)
        runs = _runs(off)
        checks.append(PeriodCheck(
            period=period, nights=(high - low).days + 1, unpriced=unpriced, off=len(off),
            first_off=off[0].day if off else None, shown=tuple(runs[:SHOWN_RUNS]),
            more_runs=max(0, len(runs) - SHOWN_RUNS)))

    ordinary = {nightly, weekend} - {None} if nightly is not None else set()
    other = _runs(day for day in priced.values()
                  if day.day not in covered and day.price not in ordinary)
    if nightly is None:
        notes.append(
            f"The ordinary price of {backend.name} is not known here, so the nights at that "
            "price are in the list of other prices too. Give it with --base (and "
            "--weekend-base, where the weekend costs more) to leave them out.")
    return Check(backend=backend.name, first=first, last=last, nightly=nightly,
                 weekend=weekend, periods=checks, other=other, notes=notes, defaults=defaults)


def clean_name(name: str) -> str:
    """The name of a period as it is stored: without the blanks around it. One that is
    too long or holds a control character is an error."""
    name = name.strip()
    problem = prices.name_problem(name)
    if problem:
        raise RentalkitError(f"The name {problem}. Choose another one.")
    return name


@dataclass(frozen=True)
class FileSaved:
    """The periods of a price file as they were saved, and what there is to say about
    the ones that took the place of a saved period with exactly their nights."""

    periods: list[SavedPeriod]
    notes: list[str]  # sentences: what stayed as set on the list, what the file took back


def save_file(store: Store, found: prices.PriceFile, *, origin: str) -> FileSaved:
    """Save the periods of a price file.

    What the file has no column for stays as it was set on the list: a period that
    takes the place of a saved one with exactly its nights keeps that one's `moves`
    when the file has no `moves` column, and its name when the file has no column for
    names. A file that has the column is taken at its word, and a note says where that
    put another name or another way to move in the place of one that was set.
    """
    was = {(period.start, period.end): period for period in store.periods()}
    saved = store.save_periods(found.periods, origin=origin, keep=[
        column for column in ("name", "moves") if column not in found.columns])
    twins = [(period, was[period.start, period.end]) for period in saved
             if (period.start, period.end) in was]
    notes: list[str] = []
    for column, unset in (("moves", "date"), ("name", "")):
        said = column in found.columns
        about = [new for new, old in twins if getattr(old, column) != unset
                 and (getattr(new, column) != getattr(old, column)) == said]
        if not about:
            continue
        one = len(about) == 1
        who = "It" if len(saved) == 1 else f"{len(about)} of them"
        if column == "moves":
            ways = ", ".join(sorted({period.moves for period in about}))
            notes.append(
                f"{who} move{'s' if one else ''} to another year as the file says ({ways}), "
                f"not as {'it was' if one else 'they were'} set on the list." if said else
                f"{who} keep{'s' if one else ''} the way {'it moves' if one else 'they move'} "
                f"to another year ({ways}) from the list: the file has no column for it.")
        else:
            notes.append(
                f"{who} {'has' if one else 'have'} the name{'' if one else 's'} of the file, "
                f"not the one{'' if one else 's'} set on the list." if said else
                f"{who} keep{'s' if one else ''} {'its name' if one else 'their names'} from "
                "the list: the file has no column for it.")
    return FileSaved(saved, notes)


def adopt(
    backend: RentalBackend, store: Store, first: date, last: date, *, name: str = ""
) -> list[SavedPeriod]:
    """Take the prices the calendar shows for `first`..`last` over as saved periods of
    origin `calendar`, under `name`. Returns what was saved.

    The calendar is read once. Consecutive nights with the same minimum stay form a
    group; a group with one price from Sunday to Thursday and one for Friday and
    Saturday is one period (with a weekend price where the two differ), any other is
    split where one of the two changes (`prices.periods_from_nights`). Nights without
    a price are left out; a span without any gives an empty list. Saved periods that
    share nights with the new ones are cut, as with every saving. A calendar does not
    say how a period moves to another year, and without `name` it gives no name: a
    new period with exactly the nights of a saved one keeps these from it. The
    platform is only read.
    """
    name = clean_name(name)
    _span(first, last)
    calendar = backend.get_calendar(first, last)
    price_history.note_calendar(store, backend.name, calendar)
    nights = [Night(day.day, day.price, day.min_stay, name) for day in calendar
              if day.price is not None and first <= day.day <= last]
    return store.save_periods(prices.periods_from_nights(nights), origin="calendar",
                              keep=("moves",) if name else ("name", "moves"))


def save_other(store: Store, found: Check, *, name: str = "") -> list[SavedPeriod]:
    """Save the "other prices" of a check as periods of origin `calendar`, grouped like
    `adopt` groups the nights of a span: neighbouring runs that differ only by a price
    for Friday and Saturday become one period with a weekend price. Returns what was
    saved.

    Refused when the check knew no ordinary price: its list then holds every night
    outside the saved periods, the ordinary ones too.
    """
    name = clean_name(name)
    if found.nightly is None:
        raise RentalkitError(
            f"The ordinary price of {found.backend} is not known here, so its ordinary "
            "nights cannot be told from the others and all of them would become periods. "
            "Give it with --base (and --weekend-base, where the weekend costs more), or "
            "take over one span with --from and --to.")
    nights = [Night(day, run.price, run.min_stay, name)
              for run in found.other for day in daterange(run.start, run.end)]
    return store.save_periods(prices.periods_from_nights(nights), origin="calendar")


def adopt_other(
    backend: RentalBackend, store: Store, *, first: date, last: date,
    nightly: Decimal | None = None, weekend: Decimal | None = None, name: str = "",
) -> list[SavedPeriod]:
    """Do a `check` of `first`..`last` and save every run of its "other prices" as periods
    (`save_other`). Returns what was saved; the platform is only read."""
    found = check(backend, store, first=first, last=last, nightly=nightly, weekend=weekend)
    return save_other(store, found, name=name)


# ------------------------------------------------------------- choosing periods


def select(
    store: Store, *, name: str | None = None, ids: Iterable[int] = (), year: int | None = None
) -> list[SavedPeriod]:
    """The saved periods a command is about: those that carry `name` (compared without
    regard to case and surrounding blanks) or those with these `ids`, in both cases only
    the ones listed under `year` when one is given. By first night.

    Errors say what to do: a name that matches nothing lists the names there are, a
    name without periods in that year lists its years, an id that does not exist is
    named.
    """
    ids = list(ids)
    name = (name or "").strip()
    if bool(name) == bool(ids):
        raise RentalkitError(
            "Say which periods: either their name or --id with the numbers from the list "
            "(`rentalkit prices periods`).")
    if ids:
        found = store.periods(ids=ids)
        missing = sorted(set(ids) - {period.id for period in found})
        if missing:
            raise RentalkitError(
                f"There is no saved period with the id {', '.join(map(str, missing))}. "
                "`rentalkit prices periods` lists them with their ids.")
        other = [period for period in found if year is not None and period.year != year]
        if other:
            raise RentalkitError(
                f"The period with the id {other[0].id} is listed under {other[0].year}, "
                f"not under {year}. Leave the year out, or correct it.")
        return found
    named = store.periods(name=name)
    if not named:
        there = names_of(store.periods())
        raise RentalkitError(
            f"No saved period is named {name!r}. " + (
                f"The names there are: {', '.join(there)}." if there
                else "No saved period has a name; choose them with --id."))
    found = [period for period in named if year is None or period.year == year]
    if not found:
        raise RentalkitError(
            f"{name!r} has no period in {year}. It has periods in "
            f"{', '.join(map(str, years_of(named)))}.")
    return found


def change(
    store: Store, chosen: Iterable[SavedPeriod], *, name: str | None = None,
    moves: str | None = None,
) -> int:
    """Give these saved periods another name, another way to move to the next year
    (`date`, `easter`, `weekday`), or both. Returns how many were changed. Only the
    list changes."""
    if name is None and moves is None:
        raise RentalkitError(
            "Nothing to change: give a new name, or how the period moves "
            f"({', '.join(MOVES)}), or both.")
    if moves is not None and moves not in MOVES:
        raise RentalkitError(f"A period moves in one of these ways: {', '.join(MOVES)}.")
    return store.set_periods([period.id for period in chosen],
                             name=None if name is None else clean_name(name), moves=moves)


def forget(store: Store, chosen: Iterable[SavedPeriod]) -> int:
    """Take these periods off the list. Returns how many there were. The calendar of the
    platform is not touched: what it shows on their nights stays."""
    return store.delete_periods(period.id for period in chosen)


# ------------------------------------------------------------------- removing


def _by_hand(value: Decimal | int | str | None, what: str, low: Decimal,
             high: Decimal) -> Decimal | None:
    """A price given by hand: a number inside the guard rails."""
    if value is None:
        return None
    price = number(value, what)
    if not low <= price <= high:
        raise RentalkitError(
            f"{what} {plain(price)} is outside the guard rails {plain(low)}..{plain(high)} "
            "of [prices] in the configuration.")
    return price


def removal(
    backend: RentalBackend,
    store: Store,
    periods: Iterable[SavedPeriod],
    *,
    today: date,
    min_price: Decimal,
    max_price: Decimal,
    price: Decimal | int | str | None = None,
    weekend_price: Decimal | int | str | None = None,
    min_stay: int | None = None,
    keep_min_stay: bool = False,
) -> PricePlan:
    """The plan that takes these periods out of the calendar: the ordinary price written
    back over their nights from `today` on. Nothing is written here; the plan is
    applied with `apply_removal`.

    - The price of a night: `price` when given (and `weekend_price`, when given, for the
      nights of Friday and Saturday); else the nightly rate of the platform and, for
      Friday and Saturday, its weekend rate when it has one. Neither given nor known is
      an error that names `--price` and, when the reading of the rates failed, that
      reading (`CalendarDefaults.price_problem`; never the reading of the minimum
      stay, as the warning below never gives the reading of the rates). A price given
      by hand must be inside the guard rails `min_price`..`max_price`; what the
      platform says is not checked against them.
    - The minimum stay is written only on the nights of periods that had one, and not
      with `keep_min_stay`: `min_stay` when given, else the default of the platform for
      the weekday. Where that is not known, nothing is written for it and a warning
      says that it stays as it is.
    - Warnings, next to those of `prices.make_plan`: the channels that have a minimum
      stay of their own, when a default is written; and, when the weekend rate of the
      platform is used, that its calendar shows this rate on other nights than Friday
      and Saturday (or the nightly rate on those two).

    An error when all nights lie before `today`: nothing in the calendar can change
    then, and `forget` takes the periods off the list.
    """
    chosen = sorted(periods, key=lambda p: p.start)
    if not chosen:
        raise RentalkitError("No period was chosen.")
    if min_stay is not None and keep_min_stay:
        raise RentalkitError(
            "Give the minimum stay to write (--min-stay) or keep the one the calendar "
            "has (--keep-min-stay), not both.")
    low, high = prices.MIN_STAY_LIMITS
    if min_stay is not None and not low <= min_stay <= high:
        raise RentalkitError(f"The minimum stay {min_stay} is outside {low}..{high}.")
    given = _by_hand(price, "The price", min_price, max_price)
    given_weekend = _by_hand(weekend_price, "The weekend price", min_price, max_price)

    # Every night from today on, with whether its period had a minimum stay.
    nights: dict[date, bool] = {}
    for period in chosen:
        for day in daterange(max(period.start, today), period.end):
            nights[day] = nights.get(day, False) or period.min_stay is not None
    if not nights:
        raise RentalkitError(
            f"{'This period lies' if len(chosen) == 1 else 'These periods lie'} in the past "
            f"(the last night is {max(p.end for p in chosen)}), so there is nothing to "
            "change in the calendar. `rentalkit prices periods forget` takes "
            f"{'it' if len(chosen) == 1 else 'them'} off the list.")
    with_stay = not keep_min_stay and any(nights.values())

    defaults: CalendarDefaults | None = None
    if (given is None or (with_stay and min_stay is None)) \
            and backend.capabilities().calendar_defaults:
        defaults = backend.calendar_defaults()

    nightly = given if given is not None else (defaults.nightly if defaults else None)
    if nightly is None:
        why = (f"{backend.name} does not say what a night costs when no price is set for it."
               if defaults is None else defaults.price_problem
               or f"{backend.name} has no base price for this property.")
        raise RentalkitError(
            f"The ordinary price to write back is not known here. {why} Give it with "
            "--price (and --weekend-price for the nights of Friday and Saturday).")
    weekend = given_weekend
    platform_weekend = False
    if weekend is None and given is None and defaults is not None \
            and defaults.weekend is not None:
        weekend = defaults.weekend
        platform_weekend = weekend != nightly and any(weekend_night(day) for day in nights)

    stays = defaults.min_stay if defaults is not None and min_stay is None else None
    ranges: list[PriceRange] = []
    unknown_stay: list[date] = []
    default_written = False
    for day in sorted(nights):
        amount = weekend if weekend is not None and weekend_night(day) else nightly
        stay = None
        if with_stay and nights[day]:
            if min_stay is not None:
                stay = min_stay
            elif stays is not None:
                stay = stays[day.weekday()]
                default_written = True
            else:
                unknown_stay.append(day)
        last = ranges[-1] if ranges else None
        if (last is not None and last.end == day - timedelta(days=1)
                and last.price == amount and last.min_stay == stay):
            last.end = day
        else:
            ranges.append(PriceRange(start=day, end=day, price=amount, min_stay=stay))

    plan = prices.make_plan(backend, store, ranges, today=today)
    written = any(r.min_stay is not None for r in plan.ranges)
    if unknown_stay:
        count = len(unknown_stay)
        why = (f"{backend.name} does not say what its default is." if defaults is None
               else defaults.min_stay_problem
               or f"{backend.name} gave no default for it.")
        plan.warnings.append(
            f"the minimum stay of {count} night{'' if count == 1 else 's'} "
            f"({unknown_stay[0]}..{unknown_stay[-1]}) stays as it is: {why} Give the one "
            "to write with --min-stay")
    if default_written and written and defaults is not None and defaults.own_min_stay:
        own = defaults.own_min_stay
        plan.warnings.append(
            f"{', '.join(own)} {'has' if len(own) == 1 else 'have'} a minimum stay of "
            f"{'its' if len(own) == 1 else 'their'} own on {backend.name}: the value "
            f"written is the default; look at the calendar of {backend.name} afterwards")
    if platform_weekend and weekend is not None:
        doubt = _weekend_doubt(backend, store, today=today, nightly=nightly, weekend=weekend)
        if doubt:
            plan.warnings.append(doubt)
    return plan


def _weekend_doubt(
    backend: RentalBackend, store: Store, *, today: date, nightly: Decimal, weekend: Decimal
) -> str | None:
    """A warning when the calendar of the coming weeks shows that the platform asks its
    weekend rate on other nights than Friday and Saturday, or None.

    Looked at: the nights outside every saved period that cost the nightly or the
    weekend rate. The weekend rate on another weekday, or the nightly rate on a Friday
    or a Saturday, says that the weekend of this platform is not the one assumed here.
    """
    last = today + timedelta(days=WEEKEND_PROBE_DAYS - 1)
    saved = store.periods(first=today, last=last)
    odd: list[date] = []
    plain_weekend: list[date] = []
    for day in backend.get_calendar(today, last):
        if day.price is None or any(p.start <= day.day <= p.end for p in saved):
            continue
        if day.price == weekend and not weekend_night(day.day):
            odd.append(day.day)
        elif day.price == nightly and weekend_night(day.day):
            plain_weekend.append(day.day)
    if not odd and not plain_weekend:
        return None

    def some(days: list[date]) -> str:
        shown = ", ".join(f"{day:%a} {day}" for day in days[:3])
        return shown + (" ..." if len(days) > 3 else "")

    seen = []
    if odd:
        seen.append(f"the weekend rate {prices.money(weekend)} on other nights than Friday "
                    f"and Saturday ({some(odd)})")
    if plain_weekend:
        seen.append(f"the nightly rate {prices.money(nightly)} on nights of Friday or "
                    f"Saturday ({some(plain_weekend)})")
    return (f"the calendar of {backend.name} shows {' and '.join(seen)}: the weekend nights "
            "of this platform then differ from what is assumed here (Friday and Saturday). "
            "Give --price and --weekend-price, or look at the calendar afterwards")


def ranges_text(ranges: Iterable[PriceRange]) -> str:
    """The ranges of a plan as the price file they amount to: what is hashed into the
    audit record of a write that no file stands behind."""
    lines = ["start_date,end_date,price,min_stay"]
    lines += [f"{r.start},{r.end},{plain(r.price)},{'' if r.min_stay is None else r.min_stay}"
              for r in ranges]
    return "\n".join(lines) + "\n"


def apply_removal(
    backend: RentalBackend, store: Store, plan: PricePlan, periods: Iterable[SavedPeriod],
    *, sleep: Callable[[float], None] = time.sleep,
) -> Applied | None:
    """Write the plan of a `removal` and take the periods off the list.

    The write is `prices.apply_plan` with the origin `periods.remove` in the audit
    record. When the platform took it (verified, or taken and not shown yet), the saved
    periods are deleted, whole: their past nights too. When the write fails, the error
    of `apply_plan` is raised, with a sentence more that says so, and the saved periods
    stay.

    When the calendar already shows the ordinary price on every night
    (`plan.dates_changed == 0`), nothing is written: the periods are taken off the
    list and None is returned.
    """
    chosen = list(periods)
    done: Applied | None = None
    if plan.dates_changed:
        digest = hashlib.sha256(ranges_text(plan.ranges).encode()).hexdigest()
        try:
            done = prices.apply_plan(backend, store, plan, csv_sha256=digest, sleep=sleep,
                                     origin=REMOVE_ORIGIN)
        except WriteError as exc:
            # The same kind of error, so that a refusal before anything was sent stays one.
            raise type(exc)(f"{exc}. The periods stay on the list.") from None
    store.delete_periods(period.id for period in chosen)
    return done

