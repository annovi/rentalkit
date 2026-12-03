"""Every backend answers the question for its smallest price step: an amount, or nothing
where the platform names none. The dry run of a price push asks it, so that a price the
write would refuse is refused before anything is confirmed.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
import respx

from rentalkit.errors import RentalkitError
from rentalkit.models import PriceRange
from rentalkit.services import prices
from rentalkit.store import Store

from .harness import HARNESSES, Harness

FIRST, LAST = date(2027, 1, 1), date(2027, 1, 7)
THIRDS = [PriceRange(start=FIRST, end=LAST, price=Decimal("133.333"))]


@pytest.fixture(params=sorted(HARNESSES))
def h(request: pytest.FixtureRequest) -> Harness:
    return HARNESSES[request.param]()


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def test_the_smallest_price_step_is_an_amount_or_nothing(h: Harness, router) -> None:
    h.calendar(router)
    backend = h.backend()
    backend.get_calendar(FIRST, LAST)
    asked = len(router.calls)
    step = backend.price_step()
    assert step is None or (isinstance(step, Decimal) and step > 0)
    # Hospitable's published description names one (the minor unit of the currency),
    # and so does Hostex's (a price is a whole number).
    assert step == {"hospitable": Decimal("0.01"), "hostex": Decimal(1)}.get(h.name)
    assert len(router.calls) == asked, "known from the reading of the calendar"


def test_the_dry_run_refuses_only_what_the_backend_cannot_write(h: Harness, router) -> None:
    h.calendar(router)
    backend = h.backend()
    store = Store(":memory:")
    if h.name not in ("hospitable", "hostex"):
        plan = prices.make_plan(backend, store, THIRDS, today=date(2026, 12, 2))
        assert plan.dates_changed == 7 and plan.rows[0].new_price == Decimal("133.333")
        return
    with pytest.raises(RentalkitError, match=r"133\.333 \(2027-01-01\.\.2027-01-07\) cannot"):
        prices.make_plan(backend, store, THIRDS, today=date(2026, 12, 2))
