"""What Hospitable says about nights without a price of their own: the base and the
weekend nightly rate and the default minimum stay, against the mocked API.

Two readings, each on its own. One that fails leaves its part unknown and is named; it
never stops the other and never looks like credentials that are wrong. The answers are
invented, in the published shape.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
import pytest
import respx

from rentalkit.backends.base import CalendarDefaults
from rentalkit.config import HospitableConfig
from rentalkit.errors import ConfigError, NotSupportedError
from rentalkit.secrets import MemorySecrets
from tests.fakes import FakeBackend

from .harness import HARNESSES, HospitableHarness

HOSP = HospitableHarness.base
PRICING = f"{HOSP}/properties/{HospitableHarness.prop}/pricing"
AVAILABILITY = f"{HOSP}/properties/{HospitableHarness.prop}/availability-settings"
NO_OVERRIDES = {"airbnb": None, "vrbo": None, "booking": None, "direct": None, "agoda": None}


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def pricing(base: Any = 12000, weekend: Any = 15050, currency: Any = "EUR") -> httpx.Response:
    def money(amount: Any) -> Any:
        return None if amount is None else {"amount": amount, "formatted": "shown as text"}

    return httpx.Response(200, json={"data": {
        "currency": currency, "base_nightly_price": money(base),
        "weekend_nightly_price": money(weekend)}})


def availability(default: Any = 2, by_day: Any = None, overrides: Any = None,
                 day_overrides: Any = None) -> httpx.Response:
    data: dict[str, Any] = {
        "min_stay": {"default": default, "overrides": {**NO_OVERRIDES, **(overrides or {})}}}
    if by_day is not None:
        data["min_stay_by_day_of_week"] = {
            "default": by_day, "overrides": {**NO_OVERRIDES, **(day_overrides or {})}}
    return httpx.Response(200, json={"data": data})


def read(router, price: httpx.Response | Exception, stay: httpx.Response | Exception,
         harness: HospitableHarness | None = None) -> CalendarDefaults:
    for url, answer in ((PRICING, price), (AVAILABILITY, stay)):
        if isinstance(answer, Exception):
            router.get(url).mock(side_effect=answer)
        else:
            router.get(url).mock(return_value=answer)
    return (harness or HospitableHarness()).backend().calendar_defaults()


def test_both_readings_are_there(router) -> None:
    found = read(router, pricing(),
                 availability(by_day=[7, 1, 2, 3, 4, 5, 6], overrides={"airbnb": 3},
                              day_overrides={"vrbo": [2, 2, 2, 2, 2, 3, 3]}))
    assert found == CalendarDefaults(
        nightly=Decimal("120.00"), weekend=Decimal("150.50"),
        min_stay=(1, 2, 3, 4, 5, 6, 7), own_min_stay=("airbnb", "vrbo"), problems=())
    assert isinstance(found.nightly, Decimal) and str(found.weekend) == "150.50"


def test_the_seven_values_come_sunday_first_and_are_turned_to_monday_first(router) -> None:
    # Sunday 1, Monday 2, ... Friday 6, Saturday 7.
    found = read(router, pricing(), availability(by_day=[1, 2, 3, 4, 5, 6, 7]))
    assert found.min_stay == (2, 3, 4, 5, 6, 7, 1)
    monday, friday, saturday, sunday = 0, 4, 5, 6   # as date.weekday() counts
    assert (found.min_stay[monday], found.min_stay[friday], found.min_stay[saturday],
            found.min_stay[sunday]) == (2, 6, 7, 1)


@pytest.mark.parametrize("by_day", [None, [2, 2, 2], [2, 2, 2, 2, 2, 2, 2, 2], "2222222",
                                    [2, 2, 2, None, 2, 2, 2], [2, 2, 2, "3", 2, 2, 2],
                                    [2, 2, 2, 0, 2, 2, 2], [2, 2, 2, True, 2, 2, 2],
                                    {"sunday": 2}])
def test_without_seven_whole_numbers_the_one_default_holds_for_every_day(router, by_day) -> None:
    found = read(router, pricing(), availability(default=3, by_day=by_day))
    assert found.min_stay == (3,) * 7 and found.problems == ()


def test_values_that_are_null_are_unknown(router) -> None:
    found = read(router, pricing(base=None, weekend=None), availability(default=None))
    assert found == CalendarDefaults(), "nothing known, and nothing wrong with the readings"
    only_base = read(router, pricing(weekend=None), availability())
    assert (only_base.nightly, only_base.weekend) == (Decimal("120.00"), None)
    assert only_base.min_stay == (2,) * 7 and only_base.own_min_stay == ()


@pytest.mark.parametrize(("status", "body"), [
    (401, {"message": "Unauthenticated."}),
    (403, {"message": "This action is unauthorized."}),
    (404, {"message": "Not found"}),
    (422, {"reason_phrase": "Not available for this property."}),
])
def test_the_rates_failing_alone_leave_the_minimum_stay(router, status, body) -> None:
    found = read(router, httpx.Response(status, json=body),
                 availability(by_day=[2, 2, 2, 2, 2, 3, 3]))
    assert (found.nightly, found.weekend) == (None, None)
    assert found.min_stay == (2, 2, 2, 2, 3, 3, 2)
    assert found.problems == (
        f"hospitable did not give the nightly and the weekend rate (HTTP {status}).",)
    text = " ".join(found.problems).lower()
    for word in ("credential", "auth setup", "token", "unauth", "not found", "not available"):
        assert word not in text, "the status code and nothing else of the answer"


@pytest.mark.parametrize("status", [401, 403, 404])
def test_the_minimum_stay_failing_alone_leaves_the_rates(router, status) -> None:
    found = read(router, pricing(), httpx.Response(status, json={"message": "No."}))
    assert (found.nightly, found.weekend) == (Decimal("120.00"), Decimal("150.50"))
    assert found.min_stay is None and found.own_min_stay == ()
    assert found.problems == (
        f"hospitable did not give the default minimum stay (HTTP {status}).",)


def test_a_sentence_is_also_kept_under_the_part_it_is_about(router) -> None:
    """So that a message about the price does not give the minimum stay as its reason."""
    no = httpx.Response(403, json={"message": "This action is unauthorized."})
    rates = "hospitable did not give the nightly and the weekend rate (HTTP 403)."
    stay = "hospitable did not give the default minimum stay (HTTP 403)."
    found = read(router, pricing(), availability())
    assert (found.price_problem, found.min_stay_problem, found.problems) == ("", "", ())
    found = read(router, no, availability())
    assert (found.price_problem, found.min_stay_problem, found.problems) == (rates, "", (rates,))
    found = read(router, pricing(base=None), no)
    assert (found.price_problem, found.min_stay_problem, found.problems) == ("", stay, (stay,))
    assert found.nightly is None, "no base price, and no reading of the rates that failed"
    found = read(router, no, no)
    assert (found.price_problem, found.min_stay_problem) == (rates, stay)
    assert found.problems == (rates, stay)


def test_both_failing_is_two_sentences_and_no_error(router) -> None:
    harness = HospitableHarness()
    found = read(router, httpx.Response(500, json={"message": "Server Error"}),
                 httpx.ConnectError("no route"), harness)
    assert found == CalendarDefaults(problems=(
        "hospitable did not give the nightly and the weekend rate (HTTP 500).",
        "hospitable did not give the default minimum stay (no answer)."))
    assert harness.sleeps, "a reading that fails on the server side is tried again first"


@pytest.mark.parametrize(("answer", "reason"), [
    (httpx.Response(200, text="<html>down for maintenance</html>"),
     "an answer that is not JSON"),
    (httpx.Response(200, json={"currency": "EUR"}),
     "HTTP 200 with an answer in another shape than the published one"),
    (httpx.Response(200, json=[1, 2]),
     "HTTP 200 with an answer in another shape than the published one"),
    (httpx.Response(200, json={"data": [{"min_stay": 2}]}),
     "HTTP 200 with an answer in another shape than the published one"),
    (httpx.Response(204), "HTTP 204 with an answer in another shape than the published one"),
    (httpx.Response(429, headers={"retry-after": "1"}), "HTTP 429"),
    (httpx.ReadTimeout("slow"), "no answer"),
])
def test_an_answer_that_cannot_be_used_is_a_problem_not_a_crash(router, answer, reason) -> None:
    for first, second in ((answer, availability()), (pricing(), answer)):
        found = read(router, first, second)
        (problem,) = found.problems
        assert problem.endswith(f"({reason}).")
        assert (found.nightly is None) == (first is answer)
        assert (found.min_stay is None) == (second is answer)


@pytest.mark.parametrize("amount", ["12000", 0, -5, True, 120.5, [12000], {"amount": 1}])
def test_a_rate_in_another_shape_is_unknown(router, amount) -> None:
    found = read(router, pricing(base=amount), availability())
    assert found.nightly is None and found.weekend == Decimal("150.50")
    assert found.problems == ()


def test_a_rate_that_is_not_an_object_is_unknown_too(router) -> None:
    answer = httpx.Response(200, json={"data": {
        "currency": "EUR", "base_nightly_price": 12000, "weekend_nightly_price": "150"}})
    found = read(router, answer, availability())
    assert (found.nightly, found.weekend, found.problems) == (None, None, ())
    whole = read(router, pricing(base=12000.0), availability())
    assert whole.nightly == Decimal("120.00")


@pytest.mark.parametrize(("currency", "amount", "rate"), [
    ("EUR", 12050, "120.50"), ("JPY", 16000, "16000"), ("KWD", 45505, "45.505"),
    (None, 12050, "120.50"),   # no currency named: the one of the configuration
])
def test_the_amounts_are_in_the_minor_unit_of_the_currency(router, currency, amount, rate):
    found = read(router, pricing(base=amount, weekend=None, currency=currency), availability())
    assert str(found.nightly) == rate


@pytest.mark.parametrize(("stay", "own"), [
    (availability(overrides={"airbnb": 3, "direct": 1}), ("airbnb", "direct")),
    (availability(by_day=[2] * 7, day_overrides={"booking": [3] * 7}), ("booking",)),
    (availability(by_day=[2] * 7, overrides={"agoda": 2}, day_overrides={"agoda": [2] * 7}),
     ("agoda",)),
    (availability(), ()),
    (httpx.Response(200, json={"data": {"min_stay": {"default": 2, "overrides": None}}}), ()),
    (httpx.Response(200, json={"data": {"min_stay": {"default": 2, "overrides": ["airbnb"]}}}),
     ()),
    (httpx.Response(200, json={"data": {"min_stay": {"default": 2}}}), ()),
])
def test_channels_with_an_override_have_a_minimum_stay_of_their_own(router, stay, own) -> None:
    found = read(router, pricing(), stay)
    assert found.own_min_stay == own and found.min_stay == (2,) * 7


@pytest.mark.parametrize("data", [{}, {"min_stay": 2}, {"min_stay": None},
                                  {"min_stay": {"default": "2"}}, {"min_stay": {"default": 0}},
                                  {"min_stay_by_day_of_week": [2] * 7}])
def test_a_minimum_stay_in_another_shape_is_unknown(router, data) -> None:
    found = read(router, pricing(), httpx.Response(200, json={"data": data}))
    assert found.min_stay is None and found.problems == ()
    assert found.nightly == Decimal("120.00")


def test_each_reading_is_made_once_and_carries_the_token(router) -> None:
    harness = HospitableHarness()
    price = router.get(PRICING).mock(return_value=pricing())
    stay = router.get(AVAILABILITY).mock(return_value=availability())
    harness.backend().calendar_defaults()
    assert price.call_count == 1 and stay.call_count == 1
    assert price.calls.last.request.headers["authorization"] == \
        f"Bearer {harness.secret_values[0]}"


def test_without_a_token_or_a_property_nothing_is_guessed(router) -> None:
    from rentalkit.backends.hospitable import HospitableBackend

    empty = HospitableBackend(HospitableConfig(property_uuid=HospitableHarness.prop),
                              currency="EUR", secrets=MemorySecrets())
    assert empty.calendar_defaults() == CalendarDefaults(problems=(
        "hospitable did not give the nightly and the weekend rate (no token is stored).",
        "hospitable did not give the default minimum stay (no token is stored)."))
    unset = HospitableBackend(HospitableConfig(), currency="EUR", secrets=MemorySecrets())
    with pytest.raises(ConfigError, match="property_uuid is not set"):
        unset.calendar_defaults()


def test_which_platforms_have_defaults() -> None:
    has = {name: HARNESSES[name]().backend().capabilities().calendar_defaults
           for name in HARNESSES}
    assert has == {"beds24": False, "hospitable": True, "hostex": False, "smoobu": False}
    for name in ("beds24", "hostex", "smoobu"):
        with pytest.raises(NotSupportedError, match=f"default prices.*not supported by {name}"):
            HARNESSES[name]().backend().calendar_defaults()
    note = HARNESSES["hospitable"]().backend().capabilities().notes["calendar_defaults"]
    assert "beta" in note


def test_the_fake_backend_has_settable_defaults_that_are_off_by_default() -> None:
    plain = FakeBackend()
    assert plain.capabilities().calendar_defaults is False
    with pytest.raises(NotSupportedError, match="not supported by fake"):
        plain.calendar_defaults()
    backend = FakeBackend(calendar_defaults=True)
    assert backend.calendar_defaults() == CalendarDefaults()
    backend.defaults = CalendarDefaults(nightly=Decimal("100"), weekend=Decimal("120"),
                                        min_stay=(2,) * 7, own_min_stay=("airbnb",))
    assert backend.calendar_defaults().weekend == Decimal("120")
