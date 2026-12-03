"""F4: sync and list reservations."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from ..backends.base import RentalBackend, invoice_from_listing
from ..errors import RentalkitError
from ..models import Reservation, ReservationStatus
from ..store import Store
from .messages import unread_count

DEFAULT_BACK_DAYS = 365
# Two years, as for the conversations (messages.AHEAD_DAYS): a booking whose dates are
# moved to more than a year ahead has to be listed again, or it would keep its old dates
# in the list, in the monthly report and among the next arrivals.
DEFAULT_AHEAD_DAYS = 730
ACTIVE = (ReservationStatus.confirmed, ReservationStatus.request)
# The small calendar of the overview shows this many weeks, from the Monday of this week.
OCCUPANCY_WEEKS = 6


def default_window(today: date) -> tuple[date, date]:
    """12 months back, 24 months ahead."""
    return today - timedelta(days=DEFAULT_BACK_DAYS), today + timedelta(days=DEFAULT_AHEAD_DAYS)


def sync_reservations(
    backend: RentalBackend,
    store: Store,
    start: date,
    end: date,
    *,
    modified_since: datetime | None = None,
) -> int:
    items = backend.list_reservations(start, end, modified_since=modified_since)
    count = store.upsert_reservations(items)
    store_listed_invoices(backend, store, items)
    return count


def store_listed_invoices(
    backend: RentalBackend, store: Store, items: list[Reservation]
) -> int:
    """Store the money lines a listing already carries, for the confirmed stays among
    these reservations; says for how many they were stored. No platform is asked: a
    backend whose listing carries no money gives nothing here (`invoice_from_listing`).

    The lines of a stay are replaced as a whole, and only when the listing gave some
    that differ from the stored ones. A booking that was cancelled after its money was
    read gets the lines the listing gives for it now, so that a payout that was taken
    back does not stay on record; when the listing gives none, it keeps what it had.
    Nothing is stored for a booking that was never confirmed while its money was read.
    """
    stored = 0
    for item in items:
        if item.status is ReservationStatus.cancelled:
            if not store.invoice(item):
                continue
        elif item.status is not ReservationStatus.confirmed:
            continue
        lines = invoice_from_listing(backend, item)
        if lines and lines != store.invoice(item):
            store.save_invoice(item, lines)
            stored += 1
    return stored


def list_reservations(
    store: Store,
    start: date | None,
    end: date | None,
    *,
    statuses: tuple[ReservationStatus, ...] | None = ACTIVE,
) -> list[Reservation]:
    return store.reservations(start=start, end=end, by="arrival", statuses=statuses)


def upcoming(store: Store, today: date, limit: int = 10) -> list[Reservation]:
    rows = store.reservations(start=today, by="arrival", statuses=[ReservationStatus.confirmed])
    return rows[:limit]


def in_house(store: Store, today: date) -> list[Reservation]:
    rows = store.reservations(
        start=today, end=today, by="overlap", statuses=[ReservationStatus.confirmed]
    )
    return [r for r in rows if r.arrival <= today < r.departure]


def resolve(store: Store, ref: str, backend_name: str | None = None) -> Reservation:
    """Find a reservation by backend id or Airbnb confirmation code."""
    found = store.find_reservation(ref.strip(), backend_name)
    if found is None:
        raise RentalkitError(
            f"no reservation matches {ref!r} in the local cache; "
            "run `rentalkit reservations sync` first"
        )
    return found


# ------------------------------------------------- what is on file for a list of stays


@dataclass(frozen=True)
class StayCounts:
    """What is stored for one stay: the numbers on its three buttons in a list."""

    messages: int = 0  # stored messages of its conversation
    unread: int = 0  # guest messages among them not read yet, counted as the inbox does
    documents: int = 0  # documents on file
    registered: int = 0  # guests in the register


def stay_counts(
    store: Store, stays: Iterable[Reservation], backend_name: str | None = None
) -> dict[str, StayCounts]:
    """The counts of every stay in a list, by reservation key. Three queries for the
    whole list, not three for each stay; a stay with nothing stored has zeros."""
    keys = [stay.key for stay in stays]
    threads = store.threads(keys, backend_name)
    documents = store.document_counts(keys)
    registered = store.guest_counts(keys)
    return {
        key: StayCounts(messages=len(thread), unread=unread_count(thread),
                        documents=documents[key], registered=registered[key])
        for key, thread in threads.items()
    }


# ------------------------------------------------------------- the weeks ahead


@dataclass(frozen=True)
class Night:
    """One day of the small calendar and what the confirmed stays say about it."""

    day: date
    taken: bool = False  # a confirmed stay sleeps here in the night that follows
    arrival: bool = False  # a confirmed stay arrives on this day
    departure: bool = False  # a confirmed stay leaves on this day
    today: bool = False
    past: bool = False  # before today (the first days of the week that is shown)

    @property
    def about(self) -> str:
        """The same in words, for a reader who does not see the colours."""
        said = [name for name, on in (("departure", self.departure),
                                      ("arrival", self.arrival)) if on]
        said.append("night taken" if self.taken else "night free")
        return ("today, " if self.today else "") + ", ".join(said)


def occupancy(store: Store, today: date, weeks: int = OCCUPANCY_WEEKS) -> list[list[Night]]:
    """The coming weeks as rows of seven days, Monday first, beginning with the week
    today is in. Only confirmed stays count, and only what the store holds is read. A
    stay that began before the first day shown takes its nights from that day on; the
    day a stay leaves is not a night of it."""
    first = today - timedelta(days=today.weekday())
    last = first + timedelta(days=7 * weeks - 1)
    stays = store.reservations(start=first, end=last, by="overlap",
                               statuses=[ReservationStatus.confirmed])
    taken: set[date] = set()
    arrivals: set[date] = set()
    departures: set[date] = set()
    for stay in stays:
        if stay.departure <= stay.arrival:
            continue  # no night at all: nothing to show
        arrivals.add(stay.arrival)
        departures.add(stay.departure)
        night = max(stay.arrival, first)
        while night < min(stay.departure, last + timedelta(days=1)):
            taken.add(night)
            night += timedelta(days=1)
    days = [first + timedelta(days=offset) for offset in range(7 * weeks)]
    nights = [Night(day=day, taken=day in taken, arrival=day in arrivals,
                    departure=day in departures, today=day == today, past=day < today)
              for day in days]
    return [nights[start:start + 7] for start in range(0, len(nights), 7)]
