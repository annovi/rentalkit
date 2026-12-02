"""F4: sync and list reservations."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from ..backends.base import RentalBackend
from ..errors import RentalkitError
from ..models import Reservation, ReservationStatus
from ..store import Store

DEFAULT_SPAN_DAYS = 365
ACTIVE = (ReservationStatus.confirmed, ReservationStatus.request)


def default_window(today: date) -> tuple[date, date]:
    """12 months back, 12 months ahead."""
    return today - timedelta(days=DEFAULT_SPAN_DAYS), today + timedelta(days=DEFAULT_SPAN_DAYS)


def sync_reservations(
    backend: RentalBackend,
    store: Store,
    start: date,
    end: date,
    *,
    modified_since: datetime | None = None,
) -> int:
    items = backend.list_reservations(start, end, modified_since=modified_since)
    return store.upsert_reservations(items)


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
