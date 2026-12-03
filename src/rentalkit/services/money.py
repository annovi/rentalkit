"""The money of one stay, as the page *Money* of the stay shows it: what the guest was
charged and what is left for the host, each with its parts.

Nothing here asks a platform. The breakdown is what the reservation listing gave
(`backends.base.money_details`, today Hospitable); where a backend gives none, the host
side is put together from the stored money lines of the stay, and the guest side is left
out with a sentence that says so.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ..backends.base import (
    MoneyGroup,
    MoneySide,
    RentalBackend,
    invoice_from_listing,
    money_details,
)
from ..models import InvoiceKind, InvoiceLine, Reservation
from ..store import Store
from .invoices import NOT_CHARGES

NOT_STORED = ("No money is stored for this stay yet. The button \"Read the money of N "
              "stays\" on the page Ledger reads it, and so does the command "
              "rentalkit ledger --refresh.")
NO_GUEST_SIDE = "{backend} does not say what the guest was charged, so only your side is shown."
MIXED = "The money lines of this stay are in more than one currency, so nothing is added up."
WORKED_OUT = "Payout (worked out from the lines)"
FROM_LINES = "From the money lines stored for the stay."

# The stored lines by kind, in the order they are shown. A line of the kind `other` is
# a charge or a deduction by its sign.
_TITLES: tuple[tuple[str, InvoiceKind, int], ...] = (
    ("Accommodation", InvoiceKind.accommodation, 0),
    ("Cleaning fee", InvoiceKind.cleaning, 0),
    ("Other charges", InvoiceKind.other, 1),
    ("Discounts and deductions", InvoiceKind.other, -1),
    ("Platform fees", InvoiceKind.host_fee, 0),
    ("Taxes", InvoiceKind.tax, 0),
)


@dataclass(frozen=True)
class StayMoney:
    currency: str
    host: MoneySide | None  # what is left for the host
    guest: MoneySide | None  # what the guest was charged
    # Money received against the charges (a card payment, a transfer): shown apart.
    payments: MoneyGroup | None = None
    notes: tuple[str, ...] = ()
    nights: int = 0

    @property
    def per_night(self) -> Decimal | None:
        """What is left for the host for each night of the stay."""
        if self.host is None or self.host.total is None or self.nights < 1:
            return None
        return (self.host.total / self.nights).quantize(Decimal("0.01"))


def _group(title: str, lines: list[InvoiceLine]) -> MoneyGroup | None:
    if not lines:
        return None
    return MoneyGroup(title, sum((line.amount for line in lines), Decimal(0)),
                      tuple((line.description, line.amount) for line in lines))


def _side_of(lines: list[InvoiceLine]) -> MoneySide:
    """The host side from stored money lines: a heading for each kind, and the payout
    the platform named, or what the charges add up to."""
    groups = []
    for title, kind, sign in _TITLES:
        chosen = [line for line in lines if line.kind is kind
                  and (sign == 0 or (line.amount < 0) == (sign < 0))]
        group = _group(title, chosen)
        if group is not None:
            groups.append(group)
    paid_out = [line.amount for line in lines if line.kind is InvoiceKind.payout]
    if paid_out:
        return MoneySide("Payout", sum(paid_out, Decimal(0)), tuple(groups))
    charges = [line.amount for line in lines if line.kind not in NOT_CHARGES]
    return MoneySide(WORKED_OUT, sum(charges, Decimal(0)) if charges else None, tuple(groups))


def stay_money(store: Store, backend: RentalBackend | None, stay: Reservation) -> StayMoney:
    """The money of a stay from what is stored. No platform is asked."""
    details = money_details(backend, stay)
    host = details.host if details else None
    guest = details.guest if details else None
    currency = details.currency if details else stay.currency
    notes: list[str] = []
    lines = store.invoice(stay)
    if not lines and backend is not None:
        lines = invoice_from_listing(backend, stay)
    payments = _group("Payments received",
                      [line for line in lines if line.kind is InvoiceKind.payment])
    if host is None and lines:
        if len({line.currency for line in lines}) > 1:
            notes.append(MIXED)
        else:
            host, currency = _side_of(lines), lines[0].currency
            notes.append(FROM_LINES)
    if host is None and guest is None:
        if MIXED not in notes:
            notes.append(NOT_STORED)
    elif guest is None:
        notes.append(NO_GUEST_SIDE.format(backend=stay.backend))
    return StayMoney(currency=currency, host=host, guest=guest, payments=payments,
                     notes=tuple(notes), nights=stay.nights)
