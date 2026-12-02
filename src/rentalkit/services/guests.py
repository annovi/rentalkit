"""Guest register: who stays, read from their documents or typed in.

Guest records are personal data. They are stored encrypted (with the key that protects
the documents), never logged, and leave the machine only inside a file the owner exports
on purpose. Log lines and audit records carry ids and counts only.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta

from ..config import Config
from ..countries import to_alpha3
from ..errors import RentalkitError
from ..models import Guest, Reservation, ReservationStatus
from ..store import GuestRow, Store
from . import idscan
from .documents import Vault
from .idscan import Identity

log = logging.getLogger("rentalkit.guests")

Reader = Callable[[bytes, str], list[Identity]]


@dataclass
class GuestEntry:
    id: int
    res_key: str
    position: int
    source: str  # "scan" or "manual"
    confirmed: bool
    document_sha: str | None
    guest: Guest


@dataclass
class ScanSummary:
    documents: int = 0  # read in this run
    recognised: int = 0  # documents in which a person was found
    guests_added: int = 0
    guests_completed: int = 0  # existing guests that gained missing fields
    nothing_found: int = 0
    failed: int = 0
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        """Counts only, safe for a log file."""
        return (f"documents_read={self.documents} recognised={self.recognised} "
                f"guests_added={self.guests_added} guests_completed={self.guests_completed} "
                f"nothing_found={self.nothing_found} failed={self.failed}")


def default_reader(config: Config) -> Reader:
    """The local document reader with this configuration's language and model folder."""

    def read(data: bytes, ext: str) -> list[Identity]:
        return idscan.read_identity(data, ext, language=config.ocr_language,
                                    data_dir=config.ocr_data_dir)

    return read


# ------------------------------------------------------------------------ records


def _entry(vault: Vault, row: GuestRow) -> GuestEntry:
    guest = Guest.model_validate_json(vault.decrypt_text(row.data))
    return GuestEntry(id=row.id, res_key=row.res_key, position=row.position, source=row.source,
                      confirmed=row.confirmed, document_sha=row.document_sha, guest=guest)


def _sealed(vault: Vault, guest: Guest) -> str:
    return vault.encrypt_text(guest.model_dump_json())


def entries(store: Store, vault: Vault, res_key: str) -> list[GuestEntry]:
    """The guests of one reservation; the first is the lead guest."""
    return [_entry(vault, row) for row in store.guests(res_key)]


def _owned(store: Store, res_key: str, guest_id: int) -> GuestRow:
    row = store.guest(guest_id)
    if row is None or row.res_key != res_key:
        raise RentalkitError(f"reservation {res_key} has no guest with id {guest_id}")
    return row


def save_guest(
    store: Store,
    vault: Vault,
    res_key: str,
    guest: Guest,
    *,
    guest_id: int | None = None,
    confirmed: bool = True,
) -> int:
    """Add a guest, or replace the data of an existing one."""
    if guest_id is None:
        return store.add_guest(res_key, data=_sealed(vault, guest), source="manual",
                               confirmed=confirmed)
    _owned(store, res_key, guest_id)
    store.update_guest(guest_id, data=_sealed(vault, guest), confirmed=confirmed)
    return guest_id


def remove_guest(store: Store, res_key: str, guest_id: int) -> None:
    _owned(store, res_key, guest_id)
    store.delete_guest(guest_id)


def make_lead(store: Store, res_key: str, guest_id: int) -> None:
    """Put this guest first: the one whose document details an authority asks for."""
    _owned(store, res_key, guest_id)
    store.make_lead_guest(guest_id)


def confirm_all(store: Store, res_key: str) -> int:
    return store.confirm_guests(res_key)


# --------------------------------------------------------------------------- scan


def _fill_gaps(base: Guest, extra: Guest) -> Guest:
    """`base` with its empty fields taken from `extra`. Nothing already set is replaced."""
    update = {
        name: value
        for name, value in extra.model_dump().items()
        if value not in ("", None) and getattr(base, name) in ("", None)
    }
    return base.model_copy(update=update) if update else base


def scan_documents(
    store: Store,
    vault: Vault,
    reader: Reader,
    *,
    res_key: str | None = None,
    rescan: bool = False,
) -> ScanSummary:
    """Read every stored document not read yet and turn what is found into guests.

    A person already known in the reservation (same birth date) is not added twice: a
    second document only fills in what is still missing, and never changes a guest that
    was confirmed by hand.
    """
    summary = ScanSummary()
    for doc in store.documents(res_key):
        if not rescan and store.document_scan(doc.sha256) is not None:
            continue
        summary.documents += 1
        try:
            identities = reader(vault.read(doc.path), doc.ext)
        except RentalkitError as exc:
            summary.failed += 1
            if str(exc) not in summary.notes:
                summary.notes.append(str(exc))
            store.set_document_scan(doc.sha256, doc.res_key, "failed")
            continue
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the run
            log.warning("document %s could not be read: %s", doc.id, type(exc).__name__)
            summary.failed += 1
            store.set_document_scan(doc.sha256, doc.res_key, "failed")
            continue
        if not identities:
            summary.nothing_found += 1
            store.set_document_scan(doc.sha256, doc.res_key, "none")
            continue
        summary.recognised += 1
        for identity in identities:
            person = vault.fingerprint(f"{doc.res_key}|{identity.person_key}")
            known = next((row for row in store.guests(doc.res_key) if row.person == person),
                         None)
            if known is None:
                store.add_guest(doc.res_key, data=_sealed(vault, identity.guest), source="scan",
                                confirmed=False, person=person, document_sha=doc.sha256)
                summary.guests_added += 1
            elif not known.confirmed:
                current = _entry(vault, known).guest
                merged = _fill_gaps(current, identity.guest)
                if merged != current:
                    store.update_guest(known.id, data=_sealed(vault, merged), confirmed=False)
                    summary.guests_completed += 1
        store.set_document_scan(doc.sha256, doc.res_key, identities[0].kind)
        log.info("document %s read: %s person(s)", doc.id, len(identities))
    return summary


# ------------------------------------------------------------------------ origins


@dataclass
class OriginGroup:
    """Guests of one stay who come from the same place."""

    country: str  # ISO 3166-1 alpha-3
    region: str  # sub-national code, only for the property's own country
    persons: int

    @property
    def code(self) -> str:
        return self.region or self.country


@dataclass
class Stay:
    reservation: Reservation
    entries: list[GuestEntry]
    origins: list[OriginGroup]
    assumed: int  # persons whose origin was inferred rather than read or entered
    problems: list[str]

    @property
    def expected(self) -> int:
        return self.reservation.guests

    @property
    def unconfirmed(self) -> int:
        return sum(1 for entry in self.entries if not entry.confirmed)


def _booking_country(reservation: Reservation) -> str:
    try:
        return to_alpha3(reservation.guest_country)
    except ValueError:
        return ""


def origin_groups(
    reservation: Reservation, guests: list[Guest], home_country: str = ""
) -> tuple[list[OriginGroup], int, list[str]]:
    """Head count by origin for one stay: (groups, persons assumed, problems).

    The origin of a guest is the nationality, or for the property's own country the
    residence region. Guests the booking counts but who are not registered are assumed to
    come from the same place as the others when those all agree. With nobody registered,
    the country on the booking is used. Anything else is reported as a problem instead of
    being guessed.
    """
    expected = reservation.guests
    problems: list[str] = []
    counts: Counter[tuple[str, str]] = Counter()
    unknown = 0
    region_missing = False
    for guest in guests:
        if not guest.nationality:
            unknown += 1
            continue
        home = bool(home_country) and guest.nationality == home_country
        region = guest.residence_region if home else ""
        region_missing = region_missing or (home and not region)
        counts[(guest.nationality, region)] += 1
    if unknown:
        problems.append(f"{unknown} guest(s) without a nationality")
    if region_missing:
        problems.append(f"a guest from {home_country} has no residence region")
    assumed = 0
    missing = max(expected - len(guests), 0)
    if not guests:
        country = _booking_country(reservation)
        if not expected:
            problems.append("no guest registered and the booking has no guest count")
        elif not country:
            problems.append("no guest registered and the booking carries no country")
        elif home_country and country == home_country:
            problems.append(f"no guest registered; the booking is from {home_country}, "
                            "so the residence region is needed")
        else:
            counts[(country, "")] = expected
            assumed = expected
    elif missing and not unknown:
        if len(counts) == 1:
            counts[next(iter(counts))] += missing
            assumed = missing
        else:
            problems.append(f"{len(guests)} of {expected} guests registered, with different "
                            "origins: add the others")
    groups = [OriginGroup(country, region, persons)
              for (country, region), persons in sorted(counts.items())]
    return groups, assumed, problems


def stay(store: Store, vault: Vault, reservation: Reservation, home_country: str = "") -> Stay:
    found = entries(store, vault, reservation.key)
    groups, assumed, problems = origin_groups(
        reservation, [entry.guest for entry in found], home_country)
    return Stay(reservation=reservation, entries=found, origins=groups, assumed=assumed,
                problems=problems)


def stays(
    store: Store, vault: Vault, start: date, end: date, home_country: str = ""
) -> list[Stay]:
    """Confirmed reservations arriving in [start, end], each with its guests and origins."""
    reservations = store.reservations(start=start, end=end, by="arrival",
                                      statuses=[ReservationStatus.confirmed])
    return [stay(store, vault, reservation, home_country) for reservation in reservations]


# -------------------------------------------------------------------------- purge


def purge(
    store: Store, vault: Vault, *, older_than_days: int, apply: bool, today: date
) -> list[GuestEntry]:
    """Guests whose stay ended more than `older_than_days` ago and still hold personal data.

    With apply, every identifying field is erased. Nationality and residence region stay,
    so head counts by origin can still be produced.
    """
    if older_than_days < 1:
        raise RentalkitError("--older-than must be at least 1 day")
    cutoff = today - timedelta(days=older_than_days)
    old: list[GuestEntry] = []
    for row in store.guests():
        reservation = store.find_reservation(row.res_key)
        ended = reservation.departure if reservation else row.updated_at.date()
        if ended >= cutoff:
            continue
        entry = _entry(vault, row)
        if entry.guest.anonymous:
            continue
        old.append(entry)
        if apply:
            store.update_guest(row.id, data=_sealed(vault, entry.guest.statistics_only()),
                               confirmed=row.confirmed, clear_links=True)
    if apply and old:
        store.audit("", "guests.purge",
                    {"older_than_days": older_than_days, "guest_ids": [e.id for e in old]})
    return old
