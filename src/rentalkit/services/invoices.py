"""F3: invoice / financial data per booking, exported as CSV or JSON."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TextIO

from ..backends.base import RentalBackend, require
from ..models import InvoiceKind, InvoiceLine, Reservation, ReservationStatus
from ..store import Store

COLUMNS = ("reservation_code", "backend_id", "guest_name", "arrival", "departure", "kind",
           "description", "amount", "currency")


@dataclass
class InvoiceRecord:
    reservation: Reservation
    lines: list[InvoiceLine]

    @property
    def total(self) -> Decimal:
        """Sum of the charge lines. A payout line is the result, so it is left out."""
        return sum(
            (line.amount for line in self.lines if line.kind is not InvoiceKind.payout),
            Decimal("0"),
        )

    @property
    def currency(self) -> str:
        return self.lines[0].currency if self.lines else self.reservation.currency


def collect(
    backend: RentalBackend, store: Store, start: date, end: date, *, by: str = "arrival"
) -> list[InvoiceRecord]:
    """Fetch the invoice of every confirmed reservation whose arrival (or departure) is in
    [start, end]. Lines are cached in SQLite."""
    require(backend, "invoices", "reading invoice data")
    records: list[InvoiceRecord] = []
    reservations = store.reservations(
        start=start, end=end, by=by, statuses=[ReservationStatus.confirmed], dedupe=False
    )
    for reservation in reservations:
        if reservation.backend != backend.name:
            continue
        lines = backend.get_invoice(reservation.backend_id)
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
    """One row per invoice line, then a total row per reservation."""
    rows: list[dict[str, str]] = []
    for record in records:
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
            "total": str(r.total),
            "currency": r.currency,
        }
        for r in records
    ]
    return json.dumps(payload, indent=2, ensure_ascii=False)
