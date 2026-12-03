"""Guest register: who stays, read from their documents or typed in.

Guest records are personal data. They are stored encrypted (with the key that protects
the documents), never logged, and leave the machine only inside a file the owner exports
on purpose. Log lines and audit records carry ids and counts only.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta

from ..config import Config
from ..countries import to_alpha3
from ..errors import RentalkitError
from ..models import Guest, Reservation, ReservationStatus
from ..store import DocumentRow, GuestRow, Store
from . import idscan
from .documents import Vault
from .idscan import Identity

log = logging.getLogger("rentalkit.guests")

Reader = Callable[[bytes, str], list[Identity]]
# How long a reading that nobody watches may take: the one inside a sync, and the one a
# web page waits for. Reading one document takes seconds, and a run that brings a year
# of pictures would otherwise sit for minutes without a word. What is left is read by
# the next run.
READ_BUDGET_SECONDS = 120.0


def _clock() -> float:
    """Seconds, to measure how long a reading has taken. Tests put their own here."""
    return time.monotonic()


@dataclass
class GuestEntry:
    id: int
    res_key: str
    position: int
    source: str  # "scan" or "manual"
    confirmed: bool
    document_sha: str | None
    guest: Guest
    # The purge emptied this entry. One without personal data that was never erased is
    # a head count: somebody of whom only the origin was entered. `entries` sets it.
    erased: bool = False


@dataclass
class ScanSummary:
    documents: int = 0  # read in this run
    recognised: int = 0  # documents in which a person was found
    guests_added: int = 0
    guests_completed: int = 0  # existing guests that gained missing fields
    nothing_found: int = 0
    failed: int = 0
    left: int = 0  # documents still to be read: the time this run was given ran out
    # documents not read because every stay they belong to is one whose guests the
    # retention has erased
    beyond_retention: int = 0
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


PURGE_ACTION = "guests.purge"


def erased_ids(store: Store) -> set[int]:
    """The ids of the guests whose personal data a purge erased.

    Nothing in an entry tells an erased guest from a head count: both are a nationality
    and perhaps a region. The audit log does. Every purge leaves a record with the ids
    it emptied, and an id is given only once.
    """
    ids: set[int] = set()
    for record in store.audit_actions(PURGE_ACTION, limit=None):
        detail = record["detail"]
        found = detail.get("guest_ids") if isinstance(detail, dict) else None
        if isinstance(found, list):
            ids.update(item for item in found if isinstance(item, int))
    return ids


def entries(store: Store, vault: Vault, res_key: str) -> list[GuestEntry]:
    """The guests of one reservation; the first is the lead guest."""
    found = [_entry(vault, row) for row in store.guests(res_key)]
    # Only an entry without personal data can be an erased one, so the audit log is
    # read only when there is such an entry.
    if any(entry.guest.anonymous for entry in found):
        erased = erased_ids(store)
        for entry in found:
            entry.erased = entry.guest.anonymous and entry.id in erased
    return found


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


def retention_cutoff(config: Config) -> date | None:
    """The day before which a stay must have ended for the retention to erase its guest
    data, or None when `retention_days` is 0 and nothing is erased by itself. It is the
    day the purge inside a sync works with (see `purge`)."""
    if config.retention_days < 1:
        return None
    return config.today() - timedelta(days=config.retention_days)


def past_retention(config: Config, reservation: Reservation) -> bool:
    """Whether this stay ended so long ago that the retention erases its guest data."""
    kept_from = retention_cutoff(config)
    return kept_from is not None and reservation.departure < kept_from


def _to_read(
    store: Store, res_key: str | None, rescan: bool, kept_from: date | None = None
) -> list[tuple[DocumentRow, list[str]]]:
    """Each stored document with the stays it still has to be read for.

    A document belongs to the stay it was filed under and to every stay one of whose
    messages carried the same file again (a guest who comes back): each of them gets its
    own guests from it. With `res_key` only that stay is looked at; with `rescan` also
    what was read before. The stays that began last come first, so that a run with
    limited time reads what matters now; within one stay the documents keep the order
    in which they came, which is the order of its guests.

    `kept_from` is `retention_cutoff`: a reading of all documents leaves out the stays
    that ended before that day. Their guests were erased, down to the nationality, so
    the person in a document cannot be told from them any more: a reading would add
    that person a second time, with all the personal data, and the next purge would
    leave one guest too many in the head count. This matters when pictures of earlier
    stays arrive only now. A stay that is asked for by its key is always read.
    """
    known: dict[str, Reservation | None] = {}

    def reservation(stay: str) -> Reservation | None:
        if stay not in known:
            known[stay] = store.find_reservation(stay)
        return known[stay]

    def erased(stay: str) -> bool:
        if kept_from is None:
            return False  # no retention: nothing to look up
        found = reservation(stay)
        return found is not None and found.departure < kept_from

    work: list[tuple[DocumentRow, list[str]]] = []
    for doc in store.documents(res_key):
        stays = [res_key] if res_key else [stay for stay in store.document_keys(doc.id)
                                           if not erased(stay)]
        stays = [stay for stay in stays
                 if rescan or store.document_scan(doc.sha256, stay) is None]
        if stays:
            work.append((doc, stays))

    def arrival(stay: str) -> date:
        found = reservation(stay)
        return found.arrival if found else date.min

    work.sort(key=lambda item: max(arrival(stay) for stay in item[1]), reverse=True)
    return work


def unread(store: Store, kept_from: date | None = None) -> int:
    """How many stored documents have not been read for guest data yet. With
    `kept_from`, those of stays the retention has erased are not counted: no run reads
    them by itself (see `_to_read`)."""
    return len(_to_read(store, None, False, kept_from))


def _identities(
    doc: DocumentRow, vault: Vault, reader: Reader, summary: ScanSummary
) -> list[Identity] | None:
    """What the reader finds in one document, or None when it could not be read."""
    try:
        return reader(vault.read(doc.path), doc.ext)
    except RentalkitError as exc:
        summary.failed += 1
        if str(exc) not in summary.notes:
            summary.notes.append(str(exc))
    except Exception as exc:  # noqa: BLE001 - one bad file must not stop the run
        log.warning("document %s could not be read: %s", doc.id, type(exc).__name__)
        summary.failed += 1
    return None


def _typed_in(vault: Vault, rows: list[GuestRow], identity: Identity) -> bool:
    """Whether the person a document shows was typed in by hand for this stay already:
    a guest that no reading produced, with the same date of birth."""
    born = identity.guest.birth_date
    if born is None:
        return False
    return any(row.person is None and _entry(vault, row).guest.birth_date == born
               for row in rows)


def _propose(
    store: Store, vault: Vault, stay: str, doc: DocumentRow, identity: Identity,
    summary: ScanSummary,
) -> None:
    """Make the person read from a document a guest of this stay, unless already one."""
    person = vault.fingerprint(f"{stay}|{identity.person_key}")
    rows = store.guests(stay)
    known = next((row for row in rows if row.person == person), None)
    if known is None:
        if _typed_in(vault, rows, identity):
            return  # the owner's own entry stands as it is
        store.add_guest(stay, data=_sealed(vault, identity.guest), source="scan",
                        confirmed=False, person=person, document_sha=doc.sha256)
        summary.guests_added += 1
    elif not known.confirmed:
        current = _entry(vault, known).guest
        merged = _fill_gaps(current, identity.guest)
        if merged != current:
            store.update_guest(known.id, data=_sealed(vault, merged), confirmed=False)
            summary.guests_completed += 1


def scan_documents(
    store: Store,
    vault: Vault,
    reader: Reader,
    *,
    res_key: str | None = None,
    rescan: bool = False,
    budget: float | None = None,
    clock: Callable[[], float] | None = None,
    progress: Callable[[int, int], None] | None = None,
    kept_from: date | None = None,
) -> ScanSummary:
    """Read every stored document not read yet and turn what is found into guests.

    What a document shows is filed under the stay the document belongs to, or under
    `res_key` when one is asked for. A person already known in the reservation (same
    birth date) is not added twice: a second document only fills in what is still
    missing, and never changes a guest that was confirmed by hand. A guest typed in by
    hand with that birth date is that person: nothing is added and nothing is changed.

    Reading takes seconds for each document. `budget` is how many seconds this run may
    spend: when they are used up the rest waits for the next run and is counted in
    `left`. At least one document is read, so every run gets somewhere. `progress` is
    told after each document how many of how many are done.

    With `kept_from` (`retention_cutoff`) and no `res_key`, the stays whose guests the
    retention has erased are left out, and `beyond_retention` says how many documents
    were not read for that reason.
    """
    summary = ScanSummary()
    work = _to_read(store, res_key, rescan, kept_from)
    if res_key is None and kept_from is not None:
        summary.beyond_retention = len(_to_read(store, None, rescan)) - len(work)
    clock = clock or _clock
    started = clock()
    for done, (doc, stays) in enumerate(work):
        if budget is not None and done and clock() - started >= budget:
            summary.left = len(work) - done
            break
        summary.documents += 1
        identities = _identities(doc, vault, reader, summary)
        if identities is None:
            outcome = "failed"
        elif not identities:
            summary.nothing_found += 1
            outcome = "none"
        else:
            summary.recognised += 1
            outcome = identities[0].kind
            log.info("document %s read: %s person(s)", doc.id, len(identities))
        for stay in stays:
            for identity in identities or []:
                _propose(store, vault, stay, doc, identity, summary)
            store.set_document_scan(doc.sha256, stay, outcome)
        if progress is not None:
            progress(done + 1, len(work))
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
    emptied: list[int] = []
    try:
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
                emptied.append(row.id)
    finally:
        # The ids are also how an erased guest is told from a head count (`erased_ids`),
        # so they are noted even when the run stopped at an entry it could not read:
        # the guests before it are erased all the same.
        if emptied:
            store.audit("", PURGE_ACTION,
                        {"older_than_days": older_than_days, "guest_ids": emptied})
    return old
