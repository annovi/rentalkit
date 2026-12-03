"""One harness per backend: builds the adapter and mocks its HTTP API with synthetic data.

The contract tests only talk to the harness, so the same assertions run against every
adapter.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import respx

from rentalkit.config import Beds24Config, HospitableConfig, HostexConfig, SmoobuConfig
from rentalkit.secrets import (
    BEDS24_REFRESH,
    BEDS24_TOKEN,
    HOSPITABLE_PAT,
    HOSTEX_TOKEN,
    SMOOBU_KEY,
    SMOOBU_SECRET,
    MemorySecrets,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def fixture(backend: str, name: str) -> Any:
    return json.loads((FIXTURES / backend / name).read_text())


def ok(backend: str, name: str, **kwargs: Any) -> httpx.Response:
    return httpx.Response(200, json=fixture(backend, name), **kwargs)


class Harness:
    name: str
    r1_id: str  # backend id of the synthetic reservation HMSYNTH001
    secret_values: list[str]  # must never show up in logs
    whole_prices = False  # the platform takes whole amounts only

    def __init__(self) -> None:
        self.sleeps: list[float] = []
        self.secrets = MemorySecrets()
        self.seed_credentials()

    def seed_credentials(self) -> None: ...
    def backend(self) -> Any: ...
    def auth(self, router: respx.MockRouter, *, accepted: bool = True) -> respx.Route: ...
    def units(self, router: respx.MockRouter) -> respx.Route: ...
    def reservations(self, router: respx.MockRouter, responses: list | None = None) -> respx.Route:
        ...
    def reservation_pages(self) -> list[httpx.Response]: ...
    def calendar(self, router: respx.MockRouter) -> respx.Route: ...
    def price_write(self, router: respx.MockRouter, *, fail: bool = False) -> respx.Route: ...
    def sent_prices(self, route: respx.Route) -> dict[str, float]:
        """{date: price in euros} as actually sent, expanded per date."""
        ...
    def messages(self, router: respx.MockRouter) -> respx.Route: ...
    def send(self, router: respx.MockRouter) -> respx.Route: ...
    def sent_body(self, route: respx.Route) -> str: ...
    def invoice(self, router: respx.MockRouter) -> respx.Route: ...


def _expand(start: str, end: str, value: float) -> dict[str, float]:
    from datetime import date

    from rentalkit.backends.util import daterange

    return {d.isoformat(): value
            for d in daterange(date.fromisoformat(start), date.fromisoformat(end))}


class Beds24Harness(Harness):
    name = "beds24"
    r1_id = "5550001"
    base = "https://api.beds24.com/v2"
    secret_values = ["synthetic-access-token", "synthetic-refresh-token"]

    def seed_credentials(self) -> None:
        self.secrets.set(BEDS24_REFRESH, "synthetic-refresh-token")
        self.secrets.set(BEDS24_TOKEN, json.dumps(
            {"token": "synthetic-access-token", "expires_at": time.time() + 3600}))

    def backend(self) -> Any:
        from rentalkit.backends.beds24 import Beds24Backend

        return Beds24Backend(Beds24Config(property_id=1001, room_id=2002), currency="EUR",
                             secrets=self.secrets, sleep=self.sleeps.append)

    def auth(self, router, *, accepted=True):
        if accepted:
            return router.get(f"{self.base}/authentication/details").mock(
                return_value=ok("beds24", "auth_details.json",
                                headers={"x-five-min-limit-remaining": "93"}))
        router.get(f"{self.base}/authentication/token").mock(
            return_value=httpx.Response(400, json={"success": False, "error": "invalid token"}))
        return router.get(f"{self.base}/authentication/details").mock(
            return_value=httpx.Response(401, json={"success": False, "error": "unauthorized"}))

    def units(self, router):
        return router.get(f"{self.base}/properties").mock(
            return_value=ok("beds24", "properties.json"))

    def reservation_pages(self):
        return [ok("beds24", "bookings_p1.json"), ok("beds24", "bookings_p2.json")]

    def reservations(self, router, responses=None):
        return router.get(f"{self.base}/bookings").mock(
            side_effect=responses or self.reservation_pages())

    def calendar(self, router):
        return router.get(f"{self.base}/inventory/rooms/calendar").mock(
            return_value=ok("beds24", "calendar.json"))

    def price_write(self, router, *, fail=False):
        body: list[dict[str, Any]] = [{"success": True, "modified": {"roomId": 2002}}]
        if fail:
            body = [{"success": False,
                     "errors": [{"action": "modify", "field": "price1", "message": "not allowed"}]}]
        return router.post(f"{self.base}/inventory/rooms/calendar").mock(
            return_value=httpx.Response(201, json=body))

    def sent_prices(self, route):
        sent: dict[str, float] = {}
        for call in route.calls:
            for room in json.loads(call.request.content):
                assert room["roomId"] == 2002
                for entry in room["calendar"]:
                    sent.update(_expand(entry["from"], entry["to"], entry["price1"]))
        return sent

    def messages(self, router):
        return router.get(f"{self.base}/bookings/messages").mock(
            return_value=ok("beds24", "messages.json"))

    def send(self, router):
        return router.post(f"{self.base}/bookings/messages").mock(
            return_value=httpx.Response(201, json=[{"success": True, "new": {"id": 9004}}]))

    def sent_body(self, route):
        payload = json.loads(route.calls.last.request.content)
        assert payload[0]["bookingId"] == 5550001
        return payload[0]["message"]

    def invoice(self, router):
        return router.get(f"{self.base}/bookings").mock(
            return_value=ok("beds24", "booking_invoice.json"))


class HospitableHarness(Harness):
    name = "hospitable"
    r1_id = "11111111-1111-4111-8111-111111111111"
    base = "https://public.api.hospitable.com/v2"
    prop = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    secret_values = ["synthetic-hospitable-pat"]

    def seed_credentials(self) -> None:
        self.secrets.set(HOSPITABLE_PAT, "synthetic-hospitable-pat")

    def backend(self, **kwargs: Any) -> Any:
        from datetime import date

        from rentalkit.backends.hospitable import HospitableBackend

        kwargs.setdefault("today", lambda: date(2026, 12, 2))
        return HospitableBackend(HospitableConfig(property_uuid=self.prop), currency="EUR",
                                 secrets=self.secrets, sleep=self.sleeps.append, **kwargs)

    def auth(self, router, *, accepted=True):
        response = ok("hospitable", "properties.json") if accepted else httpx.Response(
            401, json={"message": "Unauthenticated."})
        return router.get(f"{self.base}/properties").mock(return_value=response)

    def units(self, router):
        return router.get(f"{self.base}/properties").mock(
            return_value=ok("hospitable", "properties.json"))

    def reservation_pages(self):
        return [ok("hospitable", "reservations_p1.json"), ok("hospitable", "reservations_p2.json")]

    def reservations(self, router, responses=None):
        return router.get(f"{self.base}/reservations").mock(
            side_effect=responses or self.reservation_pages())

    def calendar(self, router):
        return router.get(f"{self.base}/properties/{self.prop}/calendar").mock(
            return_value=ok("hospitable", "calendar.json"))

    def price_write(self, router, *, fail=False):
        # As published: 202 for a write that was taken, 422 with a reason for a refusal.
        response = httpx.Response(422, json={
            "status_code": "422",
            "reason_phrase": "Hospitable Dynamic Pricing is enabled, therefore prices cannot "
                             "be updated via the API.",
        }) if fail else httpx.Response(202, json={"status": "accepted"})
        # A write names no currency: the property is asked for the one it is priced in
        # when no reading of the calendar has shown it. Published without an envelope.
        router.get(f"{self.base}/properties/{self.prop}").mock(
            return_value=httpx.Response(200, json={"id": self.prop, "currency": "EUR"}))
        return router.put(f"{self.base}/properties/{self.prop}/calendar").mock(
            return_value=response)

    def sent_prices(self, route):
        sent: dict[str, float] = {}
        for call in route.calls:
            for entry in json.loads(call.request.content)["dates"]:
                assert "available" not in entry  # must never reopen blocked dates
                assert isinstance(entry["price"]["amount"], int)  # minor units
                sent[entry["date"]] = entry["price"]["amount"] / 100
        return sent

    def messages(self, router):
        return router.get(f"{self.base}/reservations/{self.r1_id}/messages").mock(
            return_value=ok("hospitable", "messages.json"))

    def send(self, router):
        return router.post(f"{self.base}/reservations/{self.r1_id}/messages").mock(
            return_value=httpx.Response(202, json={"data": {
                "sent_reference_id": "2d637b98-2e20-470e-a582-83c4304d48a8"}}))

    def sent_body(self, route):
        return json.loads(route.calls.last.request.content)["body"]

    def invoice(self, router):
        return router.get(f"{self.base}/reservations/{self.r1_id}").mock(
            return_value=ok("hospitable", "reservation_financials.json"))


def envelope(data: Any = None, *, code: int = 200, msg: str = "Done.") -> httpx.Response:
    """A Hostex answer: always HTTP 200, the outcome in `error_code`."""
    body: dict[str, Any] = {"request_id": "RTSYNTHETIC0001", "error_code": code, "error_msg": msg}
    if data is not None:
        body["data"] = data
    return httpx.Response(200, json=body)


class HostexHarness(Harness):
    name = "hostex"
    r1_id = "0-7700001-synth1"
    base = "https://api.hostex.io/v3"
    prop = 4004
    listing = "900100"
    conversation = "conv-synth-1"
    secret_values = ["synthetic-hostex-token"]
    whole_prices = True

    def seed_credentials(self) -> None:
        self.secrets.set(HOSTEX_TOKEN, "synthetic-hostex-token")

    def backend(self, **kwargs: Any) -> Any:
        from datetime import date

        from rentalkit.backends.hostex import HostexBackend

        kwargs.setdefault("today", lambda: date(2026, 12, 2))
        config = kwargs.pop("config", None) or HostexConfig(property_id=self.prop)
        backend = HostexBackend(config, currency="EUR", secrets=self.secrets,
                                sleep=self.sleeps.append, **kwargs)
        backend.page_size = 2  # the fixtures hold two reservations a page
        return backend

    def auth(self, router, *, accepted=True):
        response = ok("hostex", "properties.json") if accepted else envelope(
            code=401, msg="Invalid access token")
        return router.get(f"{self.base}/properties").mock(return_value=response)

    def units(self, router):
        return router.get(f"{self.base}/properties").mock(
            return_value=ok("hostex", "properties.json"))

    def reservation_pages(self):
        return [ok("hostex", "reservations_p1.json"), ok("hostex", "reservations_p2.json")]

    def reservations(self, router, responses=None):
        return router.get(f"{self.base}/reservations").mock(
            side_effect=responses or self.reservation_pages())

    def calendar(self, router):
        self.units(router)  # the listing whose calendar it is
        return router.post(f"{self.base}/listings/calendar").mock(
            return_value=ok("hostex", "calendar.json"))

    def price_write(self, router, *, fail=False):
        self.units(router)
        router.post(f"{self.base}/listings/restrictions").mock(return_value=envelope())
        response = envelope(code=422, msg="The prices.0.price field must be an integer.") \
            if fail else envelope()
        return router.post(f"{self.base}/listings/prices").mock(return_value=response)

    def sent_prices(self, route):
        sent: dict[str, float] = {}
        for call in route.calls:
            payload = json.loads(call.request.content)
            assert (payload["channel_type"], payload["listing_id"]) == ("airbnb", self.listing)
            for entry in payload["prices"]:
                assert isinstance(entry["price"], int)  # whole units, not cents
                sent.update(_expand(entry["start_date"], entry["end_date"], entry["price"]))
        return sent

    def one_reservation(self, router):
        """The reservation asked for by its code: where its conversation is named."""
        return router.get(f"{self.base}/reservations").mock(
            return_value=ok("hostex", "reservation.json"))

    def messages(self, router):
        self.one_reservation(router)
        return router.get(f"{self.base}/conversations/{self.conversation}").mock(
            return_value=ok("hostex", "conversation.json"))

    def send(self, router):
        self.one_reservation(router)
        return router.post(f"{self.base}/conversations/{self.conversation}").mock(
            return_value=envelope())

    def sent_body(self, route):
        return json.loads(route.calls.last.request.content)["message"]

    def invoice(self, router):
        return self.one_reservation(router)


class SmoobuHarness(Harness):
    name = "smoobu"
    r1_id = "880001"
    base = "https://login.smoobu.com"
    secret_values = ["synthetic-smoobu-secret"]

    def seed_credentials(self) -> None:
        self.secrets.set(SMOOBU_KEY, "usr_test_synthetic")
        self.secrets.set(SMOOBU_SECRET, "synthetic-smoobu-secret")

    def backend(self) -> Any:
        from rentalkit.backends.smoobu import SmoobuBackend

        return SmoobuBackend(SmoobuConfig(apartment_id=7007), currency="EUR",
                             secrets=self.secrets, sleep=self.sleeps.append)

    def auth(self, router, *, accepted=True):
        response = ok("smoobu", "me.json", headers={"x-ratelimit-remaining": "690",
                                                    "x-ratelimit-limit": "700"}) \
            if accepted else httpx.Response(401, json={"status": 401, "title": "Unauthorized",
                                                       "detail": "Invalid signature"})
        return router.get(f"{self.base}/api/me").mock(return_value=response)

    def units(self, router):
        return router.get(f"{self.base}/api/apartments").mock(
            return_value=ok("smoobu", "apartments.json"))

    def reservation_pages(self):
        return [ok("smoobu", "reservations_p1.json"), ok("smoobu", "reservations_p2.json")]

    def reservations(self, router, responses=None):
        return router.get(f"{self.base}/api/reservations").mock(
            side_effect=responses or self.reservation_pages())

    def calendar(self, router):
        return router.get(f"{self.base}/api/rates").mock(return_value=ok("smoobu", "rates.json"))

    def price_write(self, router, *, fail=False):
        response = httpx.Response(400, json={"status": 400, "title": "Bad Request",
                                             "detail": "Validation failed"}) \
            if fail else httpx.Response(200, json={"success": True})
        return router.post(f"{self.base}/api/rates").mock(return_value=response)

    def sent_prices(self, route):
        sent: dict[str, float] = {}
        for call in route.calls:
            payload = json.loads(call.request.content)
            assert payload["apartments"] == [7007]
            for operation in payload["operations"]:
                for span in operation["dates"]:
                    start, end = span.split(":")
                    sent.update(_expand(start, end, operation["daily_price"]))
        return sent

    def messages(self, router):
        return router.get(f"{self.base}/api/reservations/{self.r1_id}/messages").mock(
            return_value=ok("smoobu", "messages.json"))

    def send(self, router):
        return router.post(
            f"{self.base}/api/reservations/{self.r1_id}/messages/send-message-to-guest"
        ).mock(return_value=httpx.Response(200, json={}))

    def sent_body(self, route):
        return json.loads(route.calls.last.request.content)["messageBody"]

    def invoice(self, router):
        return router.get(f"{self.base}/api/reservations/{self.r1_id}/price-elements").mock(
            return_value=ok("smoobu", "price_elements.json"))


HARNESSES: dict[str, type[Harness]] = {
    "beds24": Beds24Harness,
    "hospitable": HospitableHarness,
    "hostex": HostexHarness,
    "smoobu": SmoobuHarness,
}
