"""Read the booking transactions in an Airbnb paid earnings CSV."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TextIO

from ..errors import RentalkitError

HEADERS = {"Type", "Confirmation Code", "Currency", "Amount", "Paid out", "Reference code"}


@dataclass(frozen=True)
class Earnings:
    payout: Decimal = Decimal(0)
    withholding: Decimal | None = None
    transactions: tuple[tuple[str, Decimal], ...] = ()


def read(path: Path) -> dict[tuple[str, str], Earnings]:
    try:
        with path.open(encoding="utf-8-sig", newline="") as file:
            return _read(file)
    except (OSError, UnicodeError, csv.Error) as exc:
        raise RentalkitError(f"cannot read the Airbnb paid earnings CSV ({type(exc).__name__})") from exc


def _amount(value: str, line: int) -> Decimal:
    try:
        amount = Decimal(value.strip())
    except InvalidOperation:
        amount = Decimal("NaN")
    if not amount.is_finite():
        raise RentalkitError(f"Airbnb paid earnings CSV line {line}: invalid amount")
    return amount


def _read(file: TextIO) -> dict[tuple[str, str], Earnings]:
    rows = csv.DictReader(file, strict=True)
    if not HEADERS.issubset(rows.fieldnames or ()):
        raise RentalkitError("expected an Airbnb paid earnings CSV with English column headers")
    earnings: dict[tuple[str, str], Earnings] = {}
    references: set[str] = set()
    payout_line = 0
    outstanding = Decimal(0)
    payout_currency = ""
    for row in rows:
        line = rows.line_num
        if None in row or any(row[name] is None for name in HEADERS):
            raise RentalkitError(f"Airbnb paid earnings CSV line {line}: wrong number of columns")
        kind = row["Type"].strip().casefold()
        currency = row["Currency"].strip().upper()
        if kind == "payout":
            if outstanding:
                raise RentalkitError(f"Airbnb payout on line {payout_line} does not match its transactions")
            reference = row["Reference code"].strip()
            if not reference or reference in references:
                raise RentalkitError(f"Airbnb paid earnings CSV line {line}: missing or repeated payout reference")
            references.add(reference)
            payout_line, payout_currency = line, currency
            outstanding = _amount(row["Paid out"], line)
            continue
        if not payout_line or not currency or currency != payout_currency:
            raise RentalkitError(f"Airbnb paid earnings CSV line {line}: missing payout or currency mismatch")
        amount = _amount(row["Amount"], line)
        outstanding -= amount
        code = "".join(row["Confirmation Code"].split()).upper()
        if code:
            key = (code, currency)
            previous = earnings.get(key, Earnings())
            withholding = previous.withholding
            if "withholding" in kind:
                withholding = (withholding or Decimal(0)) + amount
            earnings[key] = Earnings(previous.payout + amount, withholding,
                                     (*previous.transactions, (row["Type"].strip(), amount)))
    if outstanding:
        raise RentalkitError(f"Airbnb payout on line {payout_line} does not match its transactions")
    return earnings
