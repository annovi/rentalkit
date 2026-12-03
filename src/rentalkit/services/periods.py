"""Price periods for another year: moving a period by whole years, a file for a span.

Pure functions: nothing here talks to a platform or to the store. What compares the saved
periods with the calendar of the platform is in `saved_periods`.
"""

from __future__ import annotations

import calendar
import csv
import io
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from ..errors import RentalkitError
from ..models import MIN_STAY_LIMITS, PricePeriod, name_key, weekend_night

# The header of the file `write_csv` makes: the field names the price reader knows best.
CSV_HEADER = ("start_date", "end_date", "price", "weekend_price", "min_stay", "name", "moves")
# Where two moved periods share nights, the one that follows Easter wins over the one
# that keeps its weekday, and that one over the one that keeps its dates.
_RANK = {"date": 0, "weekday": 1, "easter": 2}
_WHY = {
    "easter": "a period that moves with Easter comes first",
    "weekday": "a period that keeps its weekday comes before one that keeps its dates",
}
# A period that keeps its dates and holds Easter Sunday is taken for an Easter period,
# and the owner is told, when it is no longer than this.
EASTER_PERIOD_NIGHTS = 10
MAX_YEARS = 30
# How many runs of nights that are in no period any more a note names, and how many
# periods of weekend nights that lie on other weekdays.
NAMED_RUNS = 6
NAMED_WEEKENDS = 3
_DAY = timedelta(days=1)
_Span = tuple[date, date]  # a run of nights: the first and the last


def easter(year: int) -> date:
    """Easter Sunday of the western churches in this year (Gregorian calendar)."""
    # The reckoning known as the anonymous Gregorian algorithm (Meeus, Jones, Butcher).
    golden = year % 19
    century, of_century = divmod(year, 100)
    leap_centuries, century_rest = divmod(century, 4)
    moon = (century - (century + 8) // 25 + 1) // 3
    epact = (19 * golden + century - leap_centuries - moon + 15) % 30
    leaps, rest = divmod(of_century, 4)
    weekday = (32 + 2 * century_rest + 2 * leaps - epact - rest) % 7
    late = (golden + 11 * epact + 22 * weekday) // 451
    month, day = divmod(epact + weekday - 7 * late + 114, 31)
    return date(year, month, day + 1)


def _same_day(day: date, year: int) -> date:
    """The same day and month in another year; 29 February becomes 28 February in a year
    that has none."""
    try:
        return day.replace(year=year)
    except ValueError:
        return day.replace(year=year, day=28)


def move(period: PricePeriod, years: int) -> PricePeriod:
    """The period as it lies `years` whole years later, moved the way its `moves` says.

    - `date`: the first and the last night keep their day and month. 29 February becomes
      28 February in a year without it, so the length can change by a night.
    - `easter`: the first night keeps its distance in days from Easter Sunday of its
      year; the length stays.
    - `weekday`: the first night goes to the same day and month and from there to the
      nearest day with the weekday it had, at most three days away; the length stays.

    Prices, minimum stay, name and `moves` stay as they are. The result is a plain
    period: what the store added to a saved one is left behind.
    """
    year = period.start.year + years
    length = period.end - period.start
    if period.moves == "easter":
        start = easter(year) + (period.start - easter(period.start.year))
        end = start + length
    elif period.moves == "weekday":
        start = _same_day(period.start, year)
        # The way to the weekday the first night had: -3 .. 3 days.
        start += timedelta(days=(period.start.weekday() - start.weekday() + 3) % 7 - 3)
        end = start + length
    else:
        start = _same_day(period.start, year)
        end = _same_day(period.end, period.end.year + years)
    return PricePeriod(start=start, end=end, price=period.price,
                       weekend_price=period.weekend_price, min_stay=period.min_stay,
                       name=period.name, moves=period.moves)


def label(period: PricePeriod) -> str:
    """A period as it is named in a note or an error: its name, if it has one, and its
    nights."""
    span = f"{period.start}..{period.end}"
    return f"'{period.name.strip()}' ({span})" if period.name.strip() else f"the period {span}"


def names_of(periods: Iterable[PricePeriod]) -> list[str]:
    """The names these periods carry, each once, as first written, in the order of the
    alphabet. The periods without a name are not in the list."""
    found: dict[str, str] = {}
    for period in sorted(periods, key=lambda p: p.start):
        if period.name.strip():
            found.setdefault(name_key(period.name), period.name.strip())
    return [found[key] for key in sorted(found)]


def years_of(periods: Iterable[PricePeriod]) -> list[int]:
    """The years these periods are listed under (the year of the first night), in order."""
    return sorted({period.year for period in periods})


def by_name_and_year[P: PricePeriod](periods: Iterable[P]) -> list[tuple[str, int, list[P]]]:
    """The periods as they are listed: grouped by name (without regard to case and
    surrounding blanks; in the order of the alphabet, the ones without a name last), then
    by year, and by first night inside a group. Each group comes as (name as first
    written, year, periods)."""
    groups: dict[tuple[str, int], list[P]] = {}
    for period in sorted(periods, key=lambda p: p.start):
        groups.setdefault((name_key(period.name), period.year), []).append(period)
    order = sorted(groups, key=lambda key: (not key[0], key[0], key[1]))
    shown: dict[str, str] = {}
    for key in order:
        shown.setdefault(key[0], groups[key][0].name.strip())
    return [(shown[key[0]], key[1], groups[key]) for key in order]


def number(value: Decimal | int | str | float, what: str) -> Decimal:
    """A number given by a caller, as a Decimal; `what` names it in the error for one that
    is none. A float is taken by its shortest written form (what was typed), never by
    its binary value."""
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation:
        raise RentalkitError(f"{what} {value!r} is not a number. Use a decimal point.") from None
    if not number.is_finite():
        raise RentalkitError(f"{what} {value!r} is not a number. Use a decimal point.")
    return number


def plain(value: Decimal) -> str:
    """An amount as it stands, without padding and without an exponent."""
    return format(value, "f")


def raised(price: Decimal, raise_pct: Decimal, round_to: Decimal) -> Decimal:
    """The price times (100 + raise_pct) / 100, rounded half up to a whole multiple of
    `round_to`. A price this does not change comes back as it was written.

    A raise or a step that leaves no number to reckon with (a step of 1e-30, a raise of
    1e30 per cent) is an error that says so.
    """
    try:
        value = price * (100 + raise_pct) / 100
        result = (value / round_to).quantize(Decimal(1), rounding=ROUND_HALF_UP) * round_to
        exponent = result.as_tuple().exponent
        if isinstance(exponent, int) and exponent > 0:
            result = result.quantize(Decimal(1))  # 130, not 1.3E+2
    except ArithmeticError:  # more digits than a Decimal reckons with
        raise RentalkitError(
            f"The price {price} cannot be raised by {raise_pct} per cent and rounded to a "
            f"multiple of {round_to}: the result has too many digits. Choose a smaller raise "
            "or a larger rounding step.") from None
    return price if result == price else result


@dataclass(frozen=True)
class Reuse:
    """The periods for a span, made of saved ones, and what the owner should know."""

    periods: list[PricePeriod]  # by first night; no two share a night
    notes: list[str]


@dataclass
class _Moved:
    saved: PricePeriod  # as it was saved
    moved: PricePeriod  # where it lies after the move
    inside: PricePeriod  # its nights inside the span
    # Not a saved period, but the nights between two halves of one (`_between_halves`):
    # the periods that lay there.
    lay_there: tuple[PricePeriod, ...] = ()


def _without(spans: list[_Span], low: date, high: date) -> list[_Span]:
    """These runs of nights without the nights low..high."""
    left: list[_Span] = []
    for start, end in spans:
        if start < low:
            left.append((start, min(end, low - _DAY)))
        if end > high:
            left.append((max(start, high + _DAY), end))
    return left


def _follows(one: date, other: date) -> bool:
    """Whether `other` is the night after `one`."""
    return one.toordinal() + 1 == other.toordinal()


def _run(start: date, end: date) -> str:
    return str(start) if start == end else f"{start}..{end}"


def _ago(years: int) -> str:
    return "a year before" if years == 1 else f"{years} years before"


def _same(one: PricePeriod, other: PricePeriod) -> bool:
    """Whether two periods differ by their nights only: the same name (as names are
    compared), prices, minimum stay and way to move."""
    return (name_key(one.name) == name_key(other.name) and one.price == other.price
            and one.weekend_price == other.weekend_price and one.min_stay == other.min_stay
            and one.moves == other.moves)


def _weekend_only(period: PricePeriod) -> bool:
    """Whether every night of the period is one of Friday or Saturday."""
    return period.nights <= 2 and weekend_night(period.start) and weekend_night(period.end)


def _between_halves(
    saved: Iterable[PricePeriod],
) -> list[tuple[PricePeriod, tuple[PricePeriod, ...]]]:
    """The nights between two halves of one period, each with the periods that lay there.

    The saved periods share no night: a period that moves with Easter, or keeps its
    weekday, has cut the period it lay in into two. When it moves away, the nights it
    leaves would be in no period, in the middle of one. So where two periods that keep
    their dates and differ by their nights only (`_same`) have nothing between them but
    periods that move another way, one after the other without a gap, the nights
    between them come as a period like the two. `reuse` gives it the nights nobody else
    has.
    """
    found: list[tuple[PricePeriod, tuple[PricePeriod, ...]]] = []
    left: PricePeriod | None = None  # the last period that keeps its dates
    between: list[PricePeriod] = []  # the others that follow it, without a gap
    for period in sorted(saved, key=lambda p: p.start):
        before = between[-1] if between else left
        follows = before is not None and _follows(before.end, period.start)
        if period.moves != "date":
            if follows:
                between.append(period)
            else:
                left, between = None, []
            continue
        if left is not None and between and follows and _same(left, period):
            found.append((PricePeriod(
                start=between[0].start, end=between[-1].end, price=left.price,
                weekend_price=left.weekend_price, min_stay=left.min_stay, name=left.name,
            ), tuple(between)))
        left, between = period, []
    return found


def _left_behind(
    saved: list[PricePeriod], kept: list[tuple[PricePeriod, list[_Moved]]], years: int,
    low: date, last: date,
) -> str | None:
    """A note about the nights low..last that lay in a saved period `years` before and
    are in none of the result, although a period that lay next to them then still does;
    None when there are none.

    These are the nights a period that moves with Easter, or keeps its weekday, lay on
    (where it would lie had it kept its dates), when a period that followed it or that
    it followed, without a gap, still ends or begins next to them; and a 29 February
    between two periods that followed each other in a year without one. A period that
    stood alone leaves its old nights as a matter of course: nothing is said of them.
    """
    if not years or low > last:
        return None
    taken = [(piece.start, piece.end) for piece, _origins in kept]

    def free(start: date, end: date) -> list[_Span]:
        spans = [(max(start, low), min(end, last))] if start <= last and end >= low else []
        for one, other in taken:
            spans = _without(spans, one, other)
        return spans

    holes: list[tuple[date, date, PricePeriod | None]] = []
    for period in saved:
        if period.moves != "date":
            holes.extend((start, end, period) for start, end in free(
                _same_day(period.start, period.start.year + years),
                _same_day(period.end, period.end.year + years)))
    for number in range(low.year, last.year + 1):
        if calendar.isleap(number) and not calendar.isleap(number - years):
            around = (date(number - years, 2, 28), date(number - years, 3, 1))
            if all(any(p.start <= day <= p.end for p in saved) for day in around):
                holes.extend((start, end, None) for start, end in free(
                    date(number, 2, 29), date(number, 2, 29)))

    runs: list[tuple[date, date, list[PricePeriod]]] = []
    for start, end, period in sorted(holes, key=lambda hole: hole[:2]):
        if runs and start.toordinal() <= runs[-1][1].toordinal() + 1:
            first, so_far, who = runs[-1]
            runs[-1] = (first, max(so_far, end), who)
        else:
            who = []
            runs.append((start, end, who))
        if period is not None and all(period is not other for other in who):
            who.append(period)

    def neighbour(period: PricePeriod, who: list[PricePeriod]) -> bool:
        """Whether this saved period followed one of `who`, or was followed by it."""
        return not who or any(_follows(period.end, other.start)
                              or _follows(other.end, period.start) for other in who)

    def still_beside(start: date, end: date, who: list[PricePeriod]) -> bool:
        return any(
            (_follows(piece.end, start) or _follows(end, piece.start))
            and any(neighbour(origin.saved, who) for origin in origins)
            for piece, origins in kept)

    runs = [run for run in runs if still_beside(*run)]
    if not runs:
        return None
    named = []
    for start, end, who in runs[:NAMED_RUNS]:
        why = (f"where {' and '.join(label(period) for period in who)} lay {_ago(years)}"
               if who else "29 February: the periods on both sides of it followed each other "
                           f"{_ago(years)}")
        named.append(f"{_run(start, end)} ({why})")
    count = sum((end - start).days + 1 for start, end, _who in runs)
    more = len(runs) - NAMED_RUNS
    one = count == 1
    return (f"{count} night{'' if one else 's'} next to periods of this file "
            f"{'is' if one else 'are'} in no period now: {', '.join(named)}"
            f"{f' and {more} more' if more > 0 else ''}. A push of this file leaves "
            f"{'it' if one else 'them'} as the calendar has {'it' if one else 'them'}: add a "
            "row to the file where a period price is wanted.")


def _saved_already(saved: list[PricePeriod], periods: list[PricePeriod]) -> str | None:
    """A note about the nights of these periods that lie in a saved period, as it is
    saved, at another price; None when there are none.

    A file for a whole year takes its first nights from the end of a period that began
    the year before (a Christmas across the turn of the year). When that period is
    saved for these very nights, the file would write an older price over them.
    """
    runs: list[tuple[date, date, PricePeriod]] = []
    for period in periods:
        for other in saved:
            day = max(period.start, other.start)
            while day <= min(period.end, other.end):
                if period.price_on(day) != other.price_on(day):
                    if runs and runs[-1][2] is other and _follows(runs[-1][1], day):
                        runs[-1] = (runs[-1][0], day, other)
                    else:
                        runs.append((day, day, other))
                day += _DAY
    if not runs:
        return None
    count = sum((end - start).days + 1 for start, end, _other in runs)
    one = count == 1
    named = ", ".join(f"{_run(start, end)} in {label(other)}"
                      for start, end, other in runs[:NAMED_RUNS])
    more = len(runs) - NAMED_RUNS
    return (f"{count} night{'' if one else 's'} of this file lie{'s' if one else ''} in a "
            f"saved period already, at another price: {named}"
            f"{f' and {more} more' if more > 0 else ''}. A push of this file writes the new "
            f"price over {'it' if one else 'them'}.")


def reuse(
    saved: Iterable[PricePeriod],
    first: date,
    last: date,
    *,
    years: int = 1,
    raise_pct: Decimal | int | str = 0,
    round_to: Decimal | int | str = 1,
    today: date,
    min_price: Decimal,
    max_price: Decimal,
) -> Reuse:
    """The periods for the nights `first`..`last`, made of the saved ones `years` years
    before, and notes for the owner.

    1. Every saved period is moved by `years` (see `move`); those that have nights in
       the span are kept, cut to it. A note names the nights from `today` on that the
       span cuts off a period. A period that cannot be moved, because it would end in
       the last year of the calendar or after it (a year typed wrongly, or 9999 for
       "from now on"), is left out, and a note names it.
    2. Where two moved periods share nights, `easter` wins over `weekday`, which wins
       over `date`; of two that move the same way, the one that starts later wins. The
       other keeps its remaining nights. Every such cut is a note.
       Nights that such a period leaves between two halves of one period that keeps its
       dates go back to that one (`_between_halves`), with a note.
    3. Nights before `today` are dropped; a note says how many. One more note names the
       nights next to a period of the result that lay in a saved period before and are
       in none now (`_left_behind`): the file has no row for them.
    4. Each price is raised by `raise_pct` per cent and rounded half up to a whole
       multiple of `round_to` (see `raised`). This rounding is also done without a
       raise; a note says so when it changed a price.
    5. A period of at most ten nights that keeps its dates and holds Easter Sunday of
       its own year gets a note: with `moves` = `easter` it would follow Easter.

    One more note names the nights of the result that lie in a saved period, as it is
    saved, at another price (`_saved_already`; not for 0 years).

    A minimum stay that a price file cannot say (outside 1..30: `adopt` saves what a
    calendar shows) is left out, with a note: what this function gives can always be
    written with `write_csv` and read back.

    A price that leaves the guard rails `min_price`..`max_price` is an error that names
    the period, the price and the guard rail. A span with nothing in it is not an
    error: the periods are an empty list, and the caller says which years have saved
    periods (`years_of`). Nothing is written anywhere.
    """
    saved = list(saved)
    step = number(round_to, "The rounding step")
    pct = number(raise_pct, "The raise")
    if last < first:
        raise RentalkitError(f"The last night {last} is before the first night {first}.")
    if not 0 <= years <= MAX_YEARS:
        raise RentalkitError(f"The number of years must be between 0 and {MAX_YEARS}.")
    if step <= 0:
        raise RentalkitError("The rounding step must be greater than 0, for example 1 or 0.5.")
    if pct <= -100:
        raise RentalkitError("The raise must be more than -100 per cent.")

    found: list[_Moved] = []
    notes: list[str] = []
    beyond = [period for period in saved if years and period.end.year + years >= date.max.year]
    if beyond:
        saved = [period for period in saved if period.end.year + years < date.max.year]
        one = len(beyond) == 1
        more = len(beyond) - NAMED_RUNS
        notes.append(
            f"{len(beyond)} saved period{' lies' if one else 's lie'} too near the end of the "
            f"calendar (the year {date.max.year}) to be moved by {years} "
            f"year{'' if years == 1 else 's'} and {'is' if one else 'are'} left out: "
            f"{', '.join(label(period) for period in beyond[:NAMED_RUNS])}"
            f"{f' and {more} more' if more > 0 else ''}. If such a year is a slip, `rentalkit "
            "prices periods forget` takes the period off the list.")
    for period, lay_there in [*((period, ()) for period in saved), *_between_halves(saved)]:
        moved = move(period, years)
        if moved.end >= first and moved.start <= last:
            found.append(_Moved(period, moved, moved.model_copy(update={
                "start": max(moved.start, first), "end": min(moved.end, last),
                "name": moved.name.strip()}), lay_there))
            cut = [(max(start, today), end)
                   for start, end in _without([(moved.start, moved.end)], first, last)
                   if end >= today]
            if cut and not lay_there:
                one = cut[0][0] == cut[-1][1]
                notes.append(
                    f"{label(moved)} reaches over the edge of the span {first}..{last}: its "
                    f"night{'' if one else 's'} "
                    f"{' and '.join(_run(start, end) for start, end in cut)} "
                    f"{'is' if one else 'are'} not in this file.")
    # The strongest first: whoever comes later gets the nights that are still free. The
    # nights between two halves come last of all: they are what is left there.
    found.sort(key=lambda m: (not m.lay_there, _RANK[m.moved.moves], m.moved.start,
                              m.saved.start), reverse=True)
    placed: list[tuple[PricePeriod, _Moved]] = []
    said: list[tuple[date, str]] = []
    for weaker in found:
        free = [(weaker.inside.start, weaker.inside.end)]
        for piece, winner in sorted(placed, key=lambda item: item[0].start):
            low = max(piece.start, weaker.inside.start)
            high = min(piece.end, weaker.inside.end)
            if low > high:
                continue
            free = _without(free, low, high)
            if weaker.lay_there:
                continue  # nobody takes these nights from anybody
            why = (_WHY[winner.moved.moves] if winner.moved.moves != weaker.moved.moves
                   else "of two periods that move the same way the one that starts later "
                        "comes first")
            said.append((low, f"{label(winner.inside)} takes the night{'' if low == high else 's'} "
                              f"{_run(low, high)} from {label(weaker.inside)}: {why}."))
        placed.extend((weaker.inside.model_copy(update={"start": start, "end": end}), weaker)
                      for start, end in free)
        back = [(max(start, today), end) for start, end in free if end >= today]
        if weaker.lay_there and back:
            one = back[0][0] == back[-1][1]
            whose = (f"'{weaker.inside.name}'" if weaker.inside.name
                     else f"the period next to {'it' if one else 'them'}")
            said.append((back[0][0], (
                f"The night{'' if one else 's'} "
                f"{' and '.join(_run(start, end) for start, end in back)}, where "
                f"{' and '.join(label(period) for period in weaker.lay_there)} lay "
                f"{_ago(years)}, {'is a night' if one else 'are nights'} of {whose} again: "
                f"it lies on both sides of {'it' if one else 'them'}.")))
    notes.extend(text for _, text in sorted(said))

    # What was given back is one period with the half it follows, or the one it is
    # followed by: the pieces of a period do not pile up year after year.
    pieces: list[tuple[PricePeriod, list[_Moved]]] = []
    for piece, origin in sorted(placed, key=lambda item: item[0].start):
        if pieces:
            before, origins = pieces[-1]
            if ((origin.lay_there or origins[-1].lay_there)
                    and _follows(before.end, piece.start) and _same(before, piece)):
                pieces[-1] = (before.model_copy(update={"end": piece.end}), [*origins, origin])
                continue
        pieces.append((piece, [origin]))

    past = 0
    kept: list[tuple[PricePeriod, list[_Moved]]] = []
    for piece, origins in pieces:
        if piece.start < today:
            past += min(piece.nights, (today - piece.start).days)
            if piece.end < today:
                continue
            piece = piece.model_copy(update={"start": today})
        kept.append((piece, origins))
    if past:
        notes.append(f"{past} night{'' if past == 1 else 's'} before today ({today}) "
                     f"{'was' if past == 1 else 'were'} left out.")
    behind = _left_behind(saved, kept, years, max(first, today), last)
    if behind:
        notes.append(behind)

    periods: list[PricePeriod] = []
    outside: list[str] = []
    rounded: list[str] = []
    stays: list[str] = []
    low, high = MIN_STAY_LIMITS
    for piece, _origins in kept:
        new = {"price": raised(piece.price, pct, step),
               "weekend_price": None if piece.weekend_price is None
               else raised(piece.weekend_price, pct, step)}
        if piece.min_stay is not None and not low <= piece.min_stay <= high:
            # Taken over from a calendar that shows more than a price file can say.
            stays.append(f"{label(piece)} had {piece.min_stay}")
            new["min_stay"] = None
        for old, price in ((piece.price, new["price"]),
                           (piece.weekend_price, new["weekend_price"])):
            if price is None or old is None:
                continue
            if not min_price <= price <= max_price:
                side = (f"above the guard rail {plain(max_price)}" if price > max_price
                        else f"below the guard rail {plain(min_price)}")
                was = "" if price == old else f" (from {plain(old)})"
                outside.append(f"{label(piece)}: the price {plain(price)}{was} is {side}")
            elif not pct and price != old:
                rounded.append(f"{plain(old)} became {plain(price)}")
        if new["weekend_price"] == new["price"]:
            new["weekend_price"] = None
        periods.append(piece.model_copy(update=new))
    if outside:
        raise RentalkitError(
            f"{'; '.join(outside[:8])}{' ...' if len(outside) > 8 else ''}. Choose a smaller "
            "raise, or change min_price and max_price under [prices] in the configuration.")
    already = _saved_already(saved, periods) if years else None
    if already:
        notes.append(already)
    if stays:
        one = len(stays) == 1
        more = len(stays) - NAMED_RUNS
        notes.append(
            f"The minimum stay of {len(stays)} period{'' if one else 's'} is left out, "
            f"because a price file takes {low} to {high} nights: "
            f"{', '.join(stays[:NAMED_RUNS])}{f' and {more} more' if more > 0 else ''}. A push "
            f"of this file leaves the minimum stay of {'its' if one else 'their'} nights as "
            "the calendar has it.")
    if rounded:
        examples = ", ".join(list(dict.fromkeys(rounded))[:5])
        notes.append(
            f"The prices are rounded to whole multiples of {plain(step)}, also without a "
            f"raise: {examples}. With a rounding step of 0.01 they stay as they are.")

    if years:
        left = {id(origin) for _piece, origins in kept for origin in origins}
        for origin in sorted(found, key=lambda m: m.saved.start):
            period = origin.saved
            sunday = easter(period.start.year)
            if (id(origin) not in left or origin.lay_there or period.moves != "date"
                    or period.nights > EASTER_PERIOD_NIGHTS
                    or not period.start <= sunday <= period.end):
                continue
            notes.append(
                f"{label(period)} holds Easter Sunday of {sunday.year} ({sunday}) and keeps "
                f"its dates, while Easter Sunday of {sunday.year + years} is "
                f"{easter(sunday.year + years)}. With moves = easter it would follow Easter.")
        # A price for Friday and Saturday that was saved as a period of these two dates
        # (and not as the weekend price of a longer one) lies on other weekdays now.
        off = [label(origin.moved) for origin in sorted(found, key=lambda m: m.moved.start)
               if id(origin) in left and not origin.lay_there and origin.saved.moves == "date"
               and origin.saved.weekend_price is None
               and _weekend_only(origin.saved) and not _weekend_only(origin.moved)]
        if off:
            one = len(off) == 1
            notes.append(
                (f"{off[0]} had" if one else f"{len(off)} periods had")
                + " only nights of Friday and Saturday and "
                + ("lies" if one else "lie") + " on other weekdays now, because "
                + ("it keeps its dates" if one else "they keep their dates: "
                   + ", ".join(off[:NAMED_WEEKENDS])
                   + (f" and {len(off) - NAMED_WEEKENDS} more" if len(off) > NAMED_WEEKENDS
                      else ""))
                + f". With moves = weekday {'it' if one else 'they'} would keep "
                + f"{'its' if one else 'their'} weekdays.")
    return Reuse(periods=periods, notes=notes)


def nothing_to_reuse(saved: Iterable[PricePeriod], first: date, last: date, years: int) -> str:
    """What to tell the owner when `reuse` gave no period for a span: the years the saved
    periods are listed under, so that the span or the number of years can be chosen to
    match."""
    listed = years_of(saved)
    if not listed:
        return "Nothing to reuse: no period is saved yet."
    return (f"Nothing to reuse for {first}..{last}: moved by {years} "
            f"year{'' if years == 1 else 's'}, no saved period has a night there (nights "
            "before today are left out). There are saved periods under "
            f"{', '.join(map(str, listed))}.")


def write_csv(periods: Iterable[PricePeriod]) -> str:
    """The periods as a price file that `prices.read_price_file` reads back as the same
    periods: the header `start_date,end_date,price,weekend_price,min_stay,name,moves`,
    one row for each period, `\\n` at the end of a line, and every amount as it stands
    (120.5 is written 120.5, not 120.50)."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for period in periods:
        writer.writerow([
            period.start.isoformat(), period.end.isoformat(), plain(period.price),
            "" if period.weekend_price is None else plain(period.weekend_price),
            "" if period.min_stay is None else period.min_stay,
            period.name.strip(), period.moves,
        ])
    return out.getvalue()

