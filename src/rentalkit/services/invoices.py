"""F3: invoice / financial data per booking, exported as CSV or JSON."""

from __future__ import annotations

import csv
import json
import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TextIO

from ..backends.base import RentalBackend, require
from ..errors import AuthError, BackendError, NotSupportedError, RateLimitError
from ..models import InvoiceKind, InvoiceLine, Reservation, ReservationStatus
from ..store import Store

log = logging.getLogger("rentalkit.invoices")

COLUMNS = ("reservation_code", "backend_id", "guest_name", "arrival", "departure", "kind",
           "description", "amount", "currency")
# Lines that are not charges: what was paid out, and what was paid in.
NOT_CHARGES = (InvoiceKind.payout, InvoiceKind.payment)
UNAVAILABLE = "the invoice data of this reservation could not be read from the platform"


@dataclass
class InvoiceRecord:
    reservation: Reservation
    lines: list[InvoiceLine]
    # Why there are no lines, when the platform could not be asked: such a reservation
    # is listed as unavailable instead of with a total of zero.
    problem: str | None = None

    @property
    def total(self) -> Decimal:
        """Sum of the charge lines. A payout line is the result, and a payment is money
        received against the charges, so both are left out."""
        return sum(
            (line.amount for line in self.lines if line.kind not in NOT_CHARGES),
            Decimal("0"),
        )

    @property
    def currency(self) -> str:
        return self.lines[0].currency if self.lines else self.reservation.currency


def collect(
    backend: RentalBackend, store: Store, start: date, end: date, *, by: str = "arrival"
) -> list[InvoiceRecord]:
    """Fetch the invoice of every confirmed reservation whose arrival (or departure) is in
    [start, end]. Lines are cached in SQLite.

    A reservation whose invoice cannot be read (it no longer exists on the platform, the
    answer was an error) does not stop the others: it comes back with `problem` set and
    what was cached for it earlier is left alone.
    """
    require(backend, "invoices", "reading invoice data")
    reservations = store.reservations(
        start=start, end=end, by=by, statuses=[ReservationStatus.confirmed], dedupe=False
    )
    return read(backend, store, reservations)


def read(
    backend: RentalBackend, store: Store, reservations: list[Reservation]
) -> list[InvoiceRecord]:
    """Ask the platform for the invoice of each of these reservations and store the lines:
    what `collect` does for a period, for the reservations the caller picked. One that
    another channel manager listed is left out; one that cannot be read comes back with
    `problem` set, and the others are still read."""
    require(backend, "invoices", "reading invoice data")
    records: list[InvoiceRecord] = []
    for reservation in reservations:
        if reservation.backend != backend.name:
            continue
        try:
            lines = backend.get_invoice(reservation.backend_id)
        except (AuthError, RateLimitError, NotSupportedError):
            raise
        except BackendError as exc:
            log.warning("invoice of reservation %s could not be read: %s",
                        reservation.backend_id, type(exc).__name__)
            records.append(InvoiceRecord(reservation, [], problem=UNAVAILABLE))
            continue
        store.save_invoice(reservation, lines)
        records.append(InvoiceRecord(reservation, lines))
    return records


def _row(record: InvoiceRecord, kind: str, description: str, amount: Decimal,
         currency: str) -> dict[str, str]:
    res = record.reservation
    return {
        "reservation_code": res.airbnb_code or "",
        "backend_id": res.backend_id,
        "guest_name": res.guest_name,
        "arrival": res.arrival.isoformat(),
        "departure": res.departure.isoformat(),
        "kind": kind,
        "description": description,
        "amount": str(amount),
        "currency": currency,
    }


def to_rows(records: list[InvoiceRecord]) -> list[dict[str, str]]:
    """One row per invoice line, then a total row per reservation. A reservation whose
    invoice could not be read gets one `unavailable` row and no total."""
    rows: list[dict[str, str]] = []
    for record in records:
        if record.problem:
            row = _row(record, "unavailable", record.problem, Decimal(0), record.currency)
            rows.append({**row, "amount": ""})
            continue
        for line in record.lines:
            rows.append(_row(record, line.kind.value, line.description, line.amount,
                             line.currency))
        rows.append(_row(record, "total", "Total", record.total, record.currency))
    return rows


def write_csv(records: list[InvoiceRecord], handle: TextIO) -> None:
    writer = csv.DictWriter(handle, fieldnames=COLUMNS)
    writer.writeheader()
    writer.writerows(to_rows(records))


def to_json(records: list[InvoiceRecord]) -> str:
    payload = [
        {
            "reservation_code": r.reservation.airbnb_code,
            "backend": r.reservation.backend,
            "backend_id": r.reservation.backend_id,
            "guest_name": r.reservation.guest_name,
            "arrival": r.reservation.arrival.isoformat(),
            "departure": r.reservation.departure.isoformat(),
            "lines": [
                {"kind": line.kind.value, "description": line.description,
                 "amount": str(line.amount), "currency": line.currency}
                for line in r.lines
            ],
            "total": None if r.problem else str(r.total),
            "currency": r.currency,
            **({"unavailable": r.problem} if r.problem else {}),
        }
        for r in records
    ]
    return json.dumps(payload, indent=2, ensure_ascii=False)
