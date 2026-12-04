"""The ledger: one row for each stay with its income, its guests, its documents and what
the cleaner charged for it, and totals for each month and for the period.

Everything is read from the local store. `refresh` alone asks the channel manager, and
only for stays whose money is not stored.

Unknown is never zero. A number that is not known is `None` here, an empty cell in the
CSV file and a dash on the page and in the terminal, and every sum says how many rows
it covers. Amounts of different currencies are never added: every total is for one
currency.

The log and the audit records hold booking codes, periods and counts: never a guest's
name and never an amount.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from ..backends.base import (
    ListsInvoices,
    RentalBackend,
    guest_total,
    invoice_from_listing,
    require,
)
from ..config import Config
from ..errors import RentalkitError
from ..models import InvoiceKind, InvoiceLine, Reservation, ReservationStatus
from ..store import CleaningLineRow, Store
from . import airbnb_earnings, cleaning, invoices
from .exports import month_window
from .prices import money

log = logging.getLogger("rentalkit.ledger")

BY = ("arrival", "departure")
# How many stays one `refresh` asks the platform about.
MAX_REFRESH = 50
MAX_CODES_NAMED = 10
EXPORT_ACTION = "ledger.export"
REFRESH_ACTION = "ledger.refresh"
FILL_ACTION = "ledger.fill"
# Meta, for each backend: that the stays stored before the ledger existed got the money
# lines their stored listing data holds.
FILLED = "ledger_filled"
# Meta, for each backend: the stays `refresh` asked about without getting money lines,
# as JSON {code: NONE or FAILED}, in the order they were asked.
ASKED = "ledger_asked"
NONE, FAILED = "none", "failed"

# The remarks of a row.
NOT_READ = "money not read yet"
NOTHING_GIVEN = "the platform gave no money lines when it was asked"
WORKED_OUT = "payout worked out from the lines"
NO_PAYOUT = "the stored lines hold no payout and no charge"
MIXED = "money lines in more than one currency: not added"
CANCELLED_PAID = "cancelled, paid out"
NOT_ENDED = "not ended yet"

# The money columns of a row and of a total, and what each is called in a sentence.
LABELS = {
    "guest_paid": "guest paid", "accommodation": "accommodation",
    "cleaning_fee": "cleaning fee", "other": "other", "taxes": "taxes",
    "platform_fee": "platform fee", "payout": "payout", "cleaning_cost": "cleaning cost",
    "left": "left",
}
MONEY_COLUMNS = tuple(LABELS)
# The columns that are filled from the cleaner's statements.
CLEANING_COLUMNS = ("cleaning_cost", "left")
# The sum of the lines of one kind, for each column that is such a sum.
_KINDS = {
    "accommodation": InvoiceKind.accommodation, "cleaning_fee": InvoiceKind.cleaning,
    "other": InvoiceKind.other, "taxes": InvoiceKind.tax,
    "platform_fee": InvoiceKind.host_fee,
}
# The header of the CSV file. Without names it is the same less `guest_name`.
CSV_HEADER = (
    "code", "channel", "arrival", "departure", "nights", "guest_name", "country", "adults",
    "children", "infants", "guests", "registered", "documents", "guest_paid",
    "accommodation", "cleaning_fee", "other", "taxes", "platform_fee", "payout",
    "cleaning_cost", "left", "currency", "remarks")


# --------------------------------------------------------------------------- period


@dataclass(frozen=True)
class Period:
    first: date
    last: date  # inclusive
    label: str  # "2026", "2026-08" or "2026-01-01 to 2026-06-30"
    option: str  # the same period as options of `rentalkit ledger`
    words: str  # the period in a sentence: "in 2026", "from 2026-01-01 to 2026-06-30"


def year_period(year: int) -> Period:
    if not 1 <= year <= 9999:
        raise RentalkitError(f"{year} is not a year: write it with four digits, as 2026")
    name = f"{year:04d}"
    return Period(date(year, 1, 1), date(year, 12, 31), name, f"--year {name}", f"in {name}")


def month_period(text: str) -> Period:
    first, last = month_window(text)
    name = f"{first.year:04d}-{first.month:02d}"
    return Period(first, last, name, f"--month {name}", f"in {name}")


def dates_period(first: date, last: date) -> Period:
    if last < first:
        raise RentalkitError(f"the period ends on {last}, before it begins on {first}")
    return Period(first, last, f"{first} to {last}", f"--from {first} --to {last}",
                  f"from {first} to {last}")


def no_stay(period: Period, by: str) -> str:
    """What is said of a period that has no row."""
    return (f"No confirmed stay {'arrives' if by == 'arrival' else 'ends'} "
            f"{period.words}: the ledger of that period is empty.")


def default_period(config: Config) -> Period:
    """The current year at the property."""
    return year_period(config.today().year)


def _month(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


# ------------------------------------------------------------------- rows and totals


@dataclass(frozen=True)
class PayoutCalculation:
    source: str
    lines: tuple[tuple[str, Decimal], ...]
    channel_amount: Decimal | None = None


@dataclass(frozen=True)
class LedgerRow:
    """A stay. A money field that is not known is None, never 0."""

    code: str
    channel: str
    arrival: date
    departure: date
    nights: int
    guest_name: str  # the booking's name, as the reservation list shows it
    country: str  # blank when unknown
    adults: int
    children: int
    infants: int | None  # None where the platform does not say
    guests: int  # adults + children
    registered: int  # rows of the guest register for the stay: the count only
    documents: int  # documents on file for the stay: the count only
    guest_paid: Decimal | None
    accommodation: Decimal | None
    cleaning_fee: Decimal | None  # what the guest was charged for cleaning
    other: Decimal | None  # discounts and adjustments, with their sign
    taxes: Decimal | None
    platform_fee: Decimal | None  # with its sign as stored
    payout: Decimal | None
    cleaning_cost: Decimal | None  # what the cleaner charged for the stay
    left: Decimal | None  # payout minus cleaning cost, when both are known
    currency: str  # of the money lines, else of the reservation
    remarks: tuple[str, ...] = ()
    month: str = ""  # the month the row falls in, YYYY-MM: by arrival or by departure
    cancelled: bool = False  # a cancelled booking that still paid out
    money_stored: bool = True  # False for a stay without stored money lines
    payout_calculation: PayoutCalculation | None = None


@dataclass(frozen=True)
class Sum:
    """The sum of a money column: over the rows that have a number, and how many."""

    amount: Decimal | None  # None when no row has a number
    rows: int


@dataclass(frozen=True)
class LedgerTotal:
    """The rows of one currency: of a month, or of the whole period."""

    label: str  # the month as YYYY-MM, or the period's label
    currency: str
    stays: int  # a cancelled booking that paid out is a row and not a stay
    nights: int
    guests: int
    rows: int  # what a sum can cover: the stays and the cancelled bookings that paid out
    guest_paid: Sum
    accommodation: Sum
    cleaning_fee: Sum
    other: Sum
    taxes: Sum
    platform_fee: Sum
    payout: Sum
    cleaning_cost: Sum
    left: Sum
    # The statement lines of these days that belong to no stay. None when there are none.
    cleaning_unassigned: Decimal | None = None
    unassigned_lines: int = 0
    # Whether `left` has them taken off: only when the owner asked for it.
    unassigned_subtracted: bool = False


@dataclass(frozen=True)
class Ledger:
    period: Period
    by: str
    rows: tuple[LedgerRow, ...]
    # A total for each month that has a row, in order; two for a month with two currencies.
    months: tuple[LedgerTotal, ...]
    total: tuple[LedgerTotal, ...]  # the whole period: one total for each currency
    currency_notes: tuple[str, ...]
    notes: tuple[str, ...]  # what is to be said about the whole
    cleaning: bool  # whether a cleaner's statement is stored at all
    unread: int  # stays without stored money lines that the platform was not asked about

    @property
    def stays(self) -> int:
        return sum(total.stays for total in self.total)

    @property
    def nights(self) -> int:
        return sum(total.nights for total in self.total)

    @property
    def money_columns(self) -> tuple[str, ...]:
        """The money columns that are shown: without a stored statement, not the ones
        that come from it."""
        return tuple(name for name in MONEY_COLUMNS
                     if self.cleaning or name not in CLEANING_COLUMNS)

    def of_month(self, month: str) -> tuple[LedgerRow, ...]:
        return tuple(row for row in self.rows if row.month == month)


def _asked(store: Store, backend_name: str) -> dict[str, str]:
    try:
        found = json.loads(store.get_meta(ASKED, backend_name) or "{}")
    except ValueError:
        return {}
    if not isinstance(found, dict):
        return {}
    return {str(code): str(answer) for code, answer in found.items()}


def _siblings(store: Store, period: Period, by: str) -> dict[str, list[Reservation]]:
    """Every stored row of the stays of the period: a booking that was read through two
    channel managers has two."""
    found: dict[str, list[Reservation]] = {}
    for item in store.reservations(start=period.first, end=period.last, by=by, dedupe=False):
        found.setdefault(item.key, []).append(item)
    return found


def _lines(store: Store, stay: Reservation,
           siblings: dict[str, list[Reservation]]) -> list[InvoiceLine]:
    """The stored money lines of a stay: those of the row the reservation list shows,
    else those stored for the same booking as another channel manager listed it."""
    lines = store.invoice(stay)
    if lines:
        return lines
    for other in siblings.get(stay.key, []):
        if (other.backend, other.backend_id) != (stay.backend, stay.backend_id):
            lines = store.invoice(other)
            if lines:
                return lines
    return []


def _sum(amounts: Iterable[Decimal | None]) -> Sum:
    known = [amount for amount in amounts if amount is not None]
    return Sum(sum(known, Decimal("0")) if known else None, len(known))


def _money_of(stay: Reservation, lines: list[InvoiceLine], remarks: list[str], *,
              asked: str | None) -> tuple[dict[str, Decimal | None], str]:
    """The money columns that come from the stored lines, and their currency."""
    blank: dict[str, Decimal | None] = {name: None for name in (*_KINDS, "payout")}
    if not lines:
        remarks.append(NOTHING_GIVEN if asked == NONE else NOT_READ)
        return blank, stay.currency
    if len({line.currency for line in lines}) > 1:
        remarks.append(MIXED)
        return blank, stay.currency
    found: dict[str, Decimal | None] = {
        name: _sum(line.amount for line in lines if line.kind == kind).amount
        for name, kind in _KINDS.items()}
    payout = _sum(line.amount for line in lines if line.kind == InvoiceKind.payout).amount
    if payout is None:
        # A backend that gives no payout line: what the charges add up to.
        payout = _sum(line.amount for line in lines
                      if line.kind not in invoices.NOT_CHARGES).amount
        remarks.append(NO_PAYOUT if payout is None else WORKED_OUT)
    found["payout"] = payout
    return found, lines[0].currency


def _cleaning_of(stay: Reservation, tied: tuple[CleaningLineRow, ...], currency: str,
                 statements: dict[str, str], today: date, remarks: list[str],
                 absent: set[str]) -> Decimal | None:
    """What the cleaner charged for a stay, or None with the remark that says why it is
    not known. The ledger never decides that a cleaning cost nothing. A month whose
    statement would have to be stored for it is added to `absent`."""
    if stay.departure > today:
        remarks.append(NOT_ENDED)
        return None
    if not tied:
        month = _month(stay.departure)
        if month in statements:
            remarks.append(f"no cleaning on the statement of {month}")
        else:
            remarks.append(f"cleaning statement of {month} not stored yet")
            absent.add(month)
        return None
    others = sorted({statements.get(row.month, "") for row in tied} - {currency})
    if others:
        remarks.append(f"cleaning charged in {', '.join(others)}, not in {currency}: "
                       "not counted")
        return None
    if len(tied) > 1:
        remarks.append(f"{len(tied)} cleaning lines")
    return sum((row.line.amount for row in tied), Decimal("0"))


def _total(label: str, currency: str, rows: list[LedgerRow], loose: list[Decimal], *,
           all_cleaning: bool) -> LedgerTotal:
    stays = [row for row in rows if not row.cancelled]
    sums = {name: _sum(getattr(row, name) for row in rows) for name in MONEY_COLUMNS}
    unassigned = sum(loose, Decimal("0")) if loose else None
    left = sums["left"]
    # Taken off only when the owner asked for it, and only from a sum that is known.
    subtracted = all_cleaning and unassigned is not None and left.amount is not None
    if subtracted and left.amount is not None and unassigned is not None:
        sums["left"] = Sum(left.amount - unassigned, left.rows)
    return LedgerTotal(
        label=label, currency=currency, stays=len(stays),
        nights=sum(row.nights for row in stays), guests=sum(row.guests for row in stays),
        rows=len(rows), cleaning_unassigned=unassigned, unassigned_lines=len(loose),
        unassigned_subtracted=subtracted, **sums)


def build(store: Store, config: Config, period: Period, *, by: str = "arrival",
          all_cleaning: bool = False, backend: RentalBackend | None = None,
          today: date | None = None) -> Ledger:
    """The ledger of a period, from what is stored. No platform is asked.

    `backend` is the active one: it is only asked what the stored listing data of its
    own reservations says the guest paid (`guest_total`), which needs no call.
    """
    if by not in BY:
        raise RentalkitError(f"by is one of {', '.join(BY)}, not {by!r}")
    today = today or config.today()
    earnings = airbnb_earnings.read(config.airbnb_earnings_csv) if config.airbnb_earnings_csv else {}
    listed = store.reservations(start=period.first, end=period.last, by=by)
    siblings = _siblings(store, period, by)
    statements = {found.month: found.currency for found in store.cleaning_statements()}
    in_use = bool(statements)
    confirmed = [item for item in listed if item.status == ReservationStatus.confirmed]
    tied: dict[str, tuple[CleaningLineRow, ...]] = {}
    loose: tuple[CleaningLineRow, ...] = ()
    if in_use:
        ends = [stay.departure for stay in confirmed]
        tied, loose = cleaning.costs(store, min([period.first, *ends]),
                                     max([period.last, *ends]))
    asked: dict[str, dict[str, str]] = {}
    absent: set[str] = set()

    rows: list[LedgerRow] = []
    for item in listed:
        cancelled = item.status == ReservationStatus.cancelled
        if not cancelled and item.status != ReservationStatus.confirmed:
            continue
        lines = _lines(store, item, siblings)
        if item.backend not in asked:
            asked[item.backend] = _asked(store, item.backend)
        remarks: list[str] = [CANCELLED_PAID] if cancelled else []
        found, currency = _money_of(item, lines, remarks,
                                    asked=asked[item.backend].get(item.key))
        actual = (earnings.get((item.key.upper(), currency))
                  if item.channel.strip().lower().startswith("airbnb") else None)
        if cancelled:
            paid_out = (actual.payout if actual is not None else
                        _sum(line.amount for line in lines if line.kind == InvoiceKind.payout).amount)
            if not paid_out:
                continue
        calculation = None
        if actual is not None:
            calculation = PayoutCalculation("Airbnb paid earnings", actual.transactions,
                                            found["payout"])
            found["payout"] = actual.payout
            remarks = [note for note in remarks
                       if note not in (WORKED_OUT, NO_PAYOUT, NOT_READ, NOTHING_GIVEN)]
            source = "Airbnb paid earnings"
            if actual.withholding is not None:
                source += f", tax withholding {money(actual.withholding)} {currency}"
            remarks.append(source)
        elif found["payout"] is not None:
            estimated = WORKED_OUT in remarks
            calculation = PayoutCalculation(
                "Estimate from booking charges" if estimated else "Channel manager payout",
                tuple((line.description, line.amount) for line in lines
                      if (line.kind not in invoices.NOT_CHARGES if estimated
                          else line.kind == InvoiceKind.payout)))
        # What the guest paid: where the adapter's listing data says so. Today that is
        # Hospitable (`financials.guest.total_price`). Beds24 and Smoobu fill
        # `Reservation.total_price` with the booking's `price`, of which the platform
        # does not say that it is the guest's total, so it stays blank for them.
        paid = guest_total(backend, item) if item.currency == currency else None
        cost = None
        if in_use and not cancelled:
            cost = _cleaning_of(item, tied.get(item.key, ()), currency, statements, today,
                                remarks, absent)
        payout = found["payout"]
        rows.append(LedgerRow(
            code=item.key, channel=item.channel, arrival=item.arrival,
            departure=item.departure, nights=item.nights, guest_name=item.guest_name,
            country=item.guest_country or "", adults=item.adults, children=item.children,
            infants=item.infants, guests=item.guests,
            registered=len(store.guests(item.key)), documents=len(store.documents(item.key)),
            guest_paid=paid, accommodation=found["accommodation"],
            cleaning_fee=found["cleaning_fee"], other=found["other"], taxes=found["taxes"],
            platform_fee=found["platform_fee"], payout=payout, cleaning_cost=cost,
            left=payout - cost if payout is not None and cost is not None else None,
            currency=currency, remarks=tuple(remarks), month=_month(getattr(item, by)),
            cancelled=cancelled, money_stored=bool(lines) or actual is not None,
            payout_calculation=calculation))
    # The confirmed stays of a month first, then its cancelled bookings that paid out.
    rows.sort(key=lambda row: (row.month, row.cancelled, getattr(row, by), row.code))

    # The lines of the days of the period that belong to no stay, by month and currency.
    unassigned: dict[tuple[str, str], list[Decimal]] = {}
    for line in loose:
        if period.first <= line.line.day <= period.last:
            unassigned.setdefault(
                (_month(line.line.day), statements.get(line.month, "")), []
            ).append(line.line.amount)

    grouped: dict[tuple[str, str], list[LedgerRow]] = {}
    for row in rows:
        grouped.setdefault((row.month, row.currency), []).append(row)
    months = tuple(
        _total(month, currency, grouped[month, currency],
               unassigned.get((month, currency), []), all_cleaning=all_cleaning)
        for month, currency in sorted(grouped))
    currencies = sorted({row.currency for row in rows})
    total = tuple(
        _total(period.label, currency, [row for row in rows if row.currency == currency],
               [amount for (_, unit), amounts in sorted(unassigned.items())
                if unit == currency for amount in amounts], all_cleaning=all_cleaning)
        for currency in currencies)

    unread = sum(1 for row in rows if not row.money_stored and NOT_READ in row.remarks)
    return Ledger(
        period=period, by=by, rows=tuple(rows), months=months, total=total,
        currency_notes=_currency_notes(period, currencies),
        notes=_notes(period, rows, unread, sorted(absent), unassigned, set(grouped),
                     all_cleaning),
        cleaning=in_use, unread=unread)


def _currency_notes(period: Period, currencies: list[str]) -> tuple[str, ...]:
    if len(currencies) < 2:
        return ()
    return (f"The stays of {period.label} are in {' and '.join(currencies)}. Amounts of "
            "different currencies are never added: each currency has its own totals.",)


def _notes(period: Period, rows: list[LedgerRow], unread: int, absent: list[str],
           unassigned: dict[tuple[str, str], list[Decimal]], shown: set[tuple[str, str]],
           all_cleaning: bool) -> tuple[str, ...]:
    notes: list[str] = []
    if unread:
        notes.append(
            f"{unread} stay(s) have no money lines stored: their money fields are blank, "
            f"not zero. `rentalkit ledger {period.option} --refresh` reads them from the "
            f"platform, at most {MAX_REFRESH} stays in one run.")
    nothing = sum(1 for row in rows if NOTHING_GIVEN in row.remarks)
    if nothing:
        notes.append(
            f"For {nothing} stay(s) the platform gave no money lines when it was asked, "
            "and --refresh does not ask about them again. `rentalkit invoices export` "
            "reads every stay of a period again.")
    paid_out = sum(1 for row in rows if row.cancelled)
    if paid_out:
        notes.append(
            f"{paid_out} cancelled booking(s) have a payout stored and are listed: they "
            "count in the money totals, not in the stays, nights and guests. A sync "
            "replaces their money lines with what the platform's listing says after the "
            "cancellation, where the listing carries money; otherwise they are the ones "
            "read while the booking stood. Check with the platform that the payout was "
            "not taken back.")
    if absent:
        notes.append(
            f"No cleaning statement is stored for {', '.join(absent)}: the stays that "
            "ended then have no cleaning cost, and nothing is taken off their payout.")
    for (month, currency), amounts in sorted(unassigned.items()):
        if (month, currency) not in shown:
            notes.append(
                f"{len(amounts)} cleaning line(s) of {month} belong to no stay "
                f"({money(sum(amounts, Decimal('0')))} {currency}) and no stay in "
                f"{currency} falls in that month: they are on no month's total line.")
    if unassigned:
        notes.append(
            "The cleaning lines that belong to no stay are taken off what is left in "
            "the totals, as asked." if all_cleaning else
            "The cleaning lines that belong to no stay are shown with the totals and "
            "are not taken off what is left. `rentalkit ledger --all-cleaning` takes "
            "them off.")
    return tuple(notes)


def years(store: Store, *, by: str = "arrival") -> list[int]:
    """The years that have a confirmed stay, by its arrival or by its departure."""
    if by not in BY:
        raise RentalkitError(f"by is one of {', '.join(BY)}, not {by!r}")
    stays = store.reservations(statuses=[ReservationStatus.confirmed])
    return sorted({getattr(stay, by).year for stay in stays})


# ------------------------------------------------------------------------ sentences


def coverage(total: LedgerTotal, columns: Iterable[str]) -> list[str]:
    """Which of these sums leave rows out, as "payout: 12 of 14 stays"."""
    unit = "stays" if total.rows == total.stays else "rows"
    return [f"{LABELS[name]}: {getattr(total, name).rows} of {total.rows} {unit}"
            for name in columns if getattr(total, name).rows < total.rows]


def unassigned_sentence(total: LedgerTotal) -> str | None:
    """What a total says about the cleaning lines that belong to no stay."""
    if total.cleaning_unassigned is None:
        return None
    return (f"{total.unassigned_lines} cleaning line(s) belong to no stay: "
            f"{money(total.cleaning_unassigned)} {total.currency}, "
            f"{'taken off' if total.unassigned_subtracted else 'not taken off'} "
            "what is left")


# -------------------------------------------------------------------- CSV and JSON


def csv_header(*, names: bool = True) -> tuple[str, ...]:
    return tuple(name for name in CSV_HEADER if names or name != "guest_name")


def to_csv(ledger: Ledger, *, names: bool = True) -> str:
    """One row for each stay under one fixed header, and no total row. Dates as
    YYYY-MM-DD, amounts with a dot, what is not known as an empty cell. A text cell
    that a spreadsheet would run as a formula is written as text (`cleaning.csv_cell`)."""
    header = csv_header(names=names)
    table: list[tuple[object, ...]] = [header]
    for row in ledger.rows:
        cells: dict[str, object] = {
            name: "" if getattr(row, name) is None else getattr(row, name)
            for name in header}
        cells.update({name: money(getattr(row, name)) for name in MONEY_COLUMNS})
        cells["remarks"] = "; ".join(row.remarks)
        table.append(tuple(cells[name] for name in header))
    return cleaning.csv_text(table)


def _amount(value: Decimal | None) -> str | None:
    return None if value is None else money(value)


def _total_dict(total: LedgerTotal) -> dict[str, Any]:
    return {
        "label": total.label, "currency": total.currency, "stays": total.stays,
        "nights": total.nights, "guests": total.guests, "rows": total.rows,
        **{name: {"amount": _amount(getattr(total, name).amount),
                  "rows": getattr(total, name).rows} for name in MONEY_COLUMNS},
        "cleaning_unassigned": None if total.cleaning_unassigned is None else {
            "amount": money(total.cleaning_unassigned), "lines": total.unassigned_lines,
            "taken_off_left": total.unassigned_subtracted},
    }


def to_json(ledger: Ledger, *, names: bool = True) -> str:
    """The ledger as JSON: rows, months, total, notes. Amounts are strings, and what is
    not known is null."""
    rows = []
    for row in ledger.rows:
        item: dict[str, Any] = {}
        for name in csv_header(names=names):
            value = getattr(row, name)
            if name in MONEY_COLUMNS:
                value = _amount(value)
            elif isinstance(value, date):
                value = value.isoformat()
            elif name == "remarks":
                value = list(value)
            item[name] = value
        item["month"] = row.month
        item["cancelled"] = row.cancelled
        rows.append(item)
    payload = {
        "period": {"label": ledger.period.label, "from": ledger.period.first.isoformat(),
                   "to": ledger.period.last.isoformat(), "by": ledger.by},
        "cleaning_statements_stored": ledger.cleaning,
        "rows": rows,
        "months": [_total_dict(total) for total in ledger.months],
        "total": [_total_dict(total) for total in ledger.total],
        "currency_notes": list(ledger.currency_notes),
        "notes": list(ledger.notes),
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


def record_export(store: Store, backend_name: str, ledger: Ledger, *, names: bool,
                  where: str) -> None:
    """Write to the audit log that the ledger left as a CSV file: the period, the number
    of rows, whether the names were in it, and whether it was written to a file or
    downloaded. No name of a file or of a folder."""
    store.audit(backend_name, EXPORT_ACTION, {
        "period": ledger.period.label, "by": ledger.by, "rows": len(ledger.rows),
        "names": names, "where": where})


# ------------------------------------------------- keeping the money lines current


def fill_from_stored(backend: RentalBackend, store: Store) -> int:
    """Once for a backend: give the confirmed stays that have no money lines the lines
    their stored listing data holds. Says for how many. No platform is asked.

    A database from before the ledger has the listing data of every reservation and no
    money lines. This runs where the ledger is first read (the command, the page, the
    download) and not in the sync: the ledger may be opened before the next sync, and a
    sync lists the stays of its window only, so an older stay would never get its lines.
    A backend whose listing carries no money has nothing to give and is not marked as
    done, so that it is done once its adapter learns to.
    """
    if not isinstance(backend, ListsInvoices) or store.get_meta(FILLED, backend.name):
        return 0
    filled = 0
    for stay in store.reservations(statuses=[ReservationStatus.confirmed], dedupe=False):
        if stay.backend != backend.name or store.invoice(stay):
            continue
        lines = invoice_from_listing(backend, stay)
        if lines:
            store.save_invoice(stay, lines)
            filled += 1
    store.set_meta(FILLED, "1", backend.name)
    if filled:
        store.audit(backend.name, FILL_ACTION, {"stays": filled})
        log.info("money lines of %d stay(s) taken from the stored listing data", filled)
    return filled


def pending(store: Store, backend_name: str, period: Period, *, by: str = "arrival"
            ) -> tuple[list[Reservation], int]:
    """The confirmed stays of the period without stored money lines that this backend
    can be asked about, in the order they are asked: those never asked first, then those
    that could not be read, the one tried longest ago first. A stay for which the
    platform gave no lines is not asked again. Second: how many such stays another
    channel manager listed, which this one cannot be asked about."""
    if by not in BY:
        raise RentalkitError(f"by is one of {', '.join(BY)}, not {by!r}")
    asked = _asked(store, backend_name)
    order = {code: place for place, code in enumerate(asked)}
    siblings = _siblings(store, period, by)
    ask: list[Reservation] = []
    elsewhere = 0
    for stay in store.reservations(start=period.first, end=period.last, by=by,
                                   statuses=[ReservationStatus.confirmed]):
        if _lines(store, stay, siblings):
            continue
        own = next((item for item in [stay, *siblings.get(stay.key, [])]
                    if item.backend == backend_name), None)
        if own is None:
            elsewhere += 1
        elif asked.get(stay.key) != NONE:
            ask.append(own)
    ask.sort(key=lambda item: order.get(item.key, -1))
    return ask, elsewhere


@dataclass(frozen=True)
class Refresh:
    """What a run of `refresh` did."""

    read: int  # stays whose money lines are stored now
    empty: tuple[str, ...]  # codes of the stays for which the platform gave no lines
    failed: tuple[str, ...]  # codes of the stays that could not be read
    left: int  # stays that were not asked about in this run
    elsewhere: int  # stays another channel manager listed

    def sentences(self) -> list[str]:
        if not (self.read or self.empty or self.failed or self.left):
            said = ["No stay of the period is waiting for its money to be read."]
        else:
            said = [f"Read the money of {self.read} stay(s)."]
        if self.empty:
            said.append(f"The platform gave no money lines for {len(self.empty)} stay(s): "
                        f"{_codes(self.empty)}.")
        if self.failed:
            said.append(f"{len(self.failed)} stay(s) could not be read: "
                        f"{_codes(self.failed)}.")
        if self.left:
            said.append(f"{self.left} stay(s) are left: one run reads at most "
                        f"{MAX_REFRESH}, so run it again.")
        if self.elsewhere:
            said.append(f"{self.elsewhere} stay(s) without money lines were listed by "
                        "another channel manager and cannot be asked about here.")
        return said


def _codes(codes: tuple[str, ...]) -> str:
    named = ", ".join(codes[:MAX_CODES_NAMED])
    more = len(codes) - MAX_CODES_NAMED
    return f"{named} and {more} more" if more > 0 else named


def refresh(backend: RentalBackend, store: Store, period: Period, *, by: str = "arrival",
            limit: int = MAX_REFRESH) -> Refresh:
    """Ask the platform for the money of the stays of the period that have no stored
    lines, at most `limit` of them, the way `invoices.collect` reads a stay.

    A stay that answers an error is counted and named, and the others are still read.
    A refused login and a rate limit that holds stop the run with their own error; what
    was read before stays stored.
    """
    require(backend, "invoices", "reading the money of the stays")
    ask, elsewhere = pending(store, backend.name, period, by=by)
    asked = _asked(store, backend.name)
    read = 0
    empty: list[str] = []
    failed: list[str] = []
    try:
        for stay in ask[:limit]:
            record = invoices.read(backend, store, [stay])[0]
            asked.pop(stay.key, None)
            if record.problem:
                failed.append(stay.key)
                asked[stay.key] = FAILED
            elif not record.lines:
                empty.append(stay.key)
                asked[stay.key] = NONE
            else:
                read += 1
    finally:
        store.set_meta(ASKED, json.dumps(asked), backend.name)
    result = Refresh(read=read, empty=tuple(empty), failed=tuple(failed),
                     left=len(ask) - read - len(empty) - len(failed), elsewhere=elsewhere)
    store.audit(backend.name, REFRESH_ACTION, {
        "period": period.label, "read": read, "empty": len(empty), "failed": len(failed),
        "left": result.left})
    if failed:
        log.warning("the money of %d stay(s) could not be read: %s", len(failed),
                    ", ".join(failed[:MAX_CODES_NAMED]))
    return result
