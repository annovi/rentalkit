"""A price write that ends with an error nobody expected: a defect in an adapter, say an
answer of the platform in a shape it was not written for.

Part of the write may have gone out before the adapter stumbled, so it is read back and
recorded like any other write, under the kind of the error only (its words are not this
package's and may quote data). The error itself is raised again as it is: a defect must
stay visible as one.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest

from rentalkit.errors import BackendError
from rentalkit.models import PriceRange
from rentalkit.services import prices
from rentalkit.store import Store
from tests.fakes import FakeBackend

FIRST, LAST = date(2027, 1, 1), date(2027, 1, 4)
OLD_RUN = [["2027-01-01", "2027-01-04", "100", 2]]
NAMED = "the write ended with an unexpected error (RuntimeError)"


class Stumbles(FakeBackend):
    """The first two dates of a write go out, then the adapter fails on something of its
    own. With `blind`, the calendar cannot be read after that either."""

    def __init__(self, *, blind: bool = False, **caps) -> None:
        super().__init__(**caps)
        self.blind = blind
        self.defect = RuntimeError("the answer about Example Muller had no field 'status'")

    def set_prices(self, ranges):
        (wanted,) = ranges
        super().set_prices([wanted.model_copy(update={"end": date(2027, 1, 2)})])
        raise self.defect

    def get_calendar(self, start, end):
        if self.blind and self.price_writes:
            raise BackendError("fake API error: HTTP 502 on GET /calendar")
        return super().get_calendar(start, end)


@pytest.fixture
def store() -> Store:
    return Store(":memory:")


def planned(backend: FakeBackend, store: Store) -> prices.PricePlan:
    backend.set_calendar(FIRST, LAST, "100")
    return prices.make_plan(
        backend, store, [PriceRange(start=FIRST, end=LAST, price=Decimal("130"), min_stay=3)])


def test_a_write_that_ends_with_an_unexpected_error_is_read_back_and_recorded(store) -> None:
    backend = Stumbles()
    plan = planned(backend, store)
    with pytest.raises(RuntimeError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc")
    assert failed.value is backend.defect, "raised again as it is"
    (record,) = store.audit_log()
    detail = record["detail"]
    assert record["action"] == "prices.apply"
    assert detail["write_error"] == NAMED and detail["read_error"] is None
    assert detail["before"] == OLD_RUN
    assert detail["after"] == [["2027-01-01", "2027-01-02", "130", 3],
                               ["2027-01-03", "2027-01-04", "100", 2]]
    assert (detail["verified"], detail["pending"]) == (False, False)
    assert len(detail["mismatches"]) == 2
    assert "Example Muller" not in json.dumps(record), "the words of the error are not kept"


def test_after_an_unexpected_error_nothing_waits_on_a_background_platform(store) -> None:
    backend = Stumbles(write_settle_seconds=60)
    plan = planned(backend, store)
    pauses: list[float] = []
    with pytest.raises(RuntimeError):
        prices.apply_plan(backend, store, plan, csv_sha256="abc", sleep=pauses.append)
    assert pauses == [], "one reading for the record, no waiting for a write that failed"
    (record,) = store.audit_log()
    assert record["detail"]["write_error"] == NAMED
    assert (record["detail"]["verified"], record["detail"]["pending"]) == (False, False)


def test_the_record_is_stored_when_the_calendar_cannot_be_read_after_it_either(store) -> None:
    backend = Stumbles(blind=True)
    plan = planned(backend, store)
    with pytest.raises(RuntimeError) as failed:
        prices.apply_plan(backend, store, plan, csv_sha256="abc")
    assert failed.value is backend.defect
    (record,) = store.audit_log()
    detail = record["detail"]
    assert detail["write_error"] == NAMED
    assert detail["read_error"] == "fake API error: HTTP 502 on GET /calendar"
    assert detail["before"] == OLD_RUN and detail["after"] is None
