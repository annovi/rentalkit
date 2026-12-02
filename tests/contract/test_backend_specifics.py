"""Behaviour that only one backend has: token refresh, request signing, attachments."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import date
from decimal import Decimal

import httpx
import pytest
import respx

from rentalkit.backends import smoobu as smoobu_mod
from rentalkit.backends.beds24 import Beds24Backend
from rentalkit.config import Beds24Config
from rentalkit.errors import (
    AttachmentUnavailableError,
    AuthError,
    ConfigError,
    WriteError,
)
from rentalkit.models import Attachment, PriceRange, ReservationStatus
from rentalkit.secrets import BEDS24_REFRESH, BEDS24_TOKEN, HOSPITABLE_PAT

from .harness import Beds24Harness, HospitableHarness, SmoobuHarness, fixture, ok

B24 = Beds24Harness.base
HOSP = HospitableHarness.base
SMOOBU = SmoobuHarness.base
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


# ------------------------------------------------------------------------- Beds24


def test_beds24_login_exchanges_the_invite_code(router) -> None:
    h = Beds24Harness()
    h.secrets.data.clear()
    route = router.get(f"{B24}/authentication/setup").mock(return_value=httpx.Response(
        200, json={"token": "tok-1", "expiresIn": 86400, "refreshToken": "ref-1"}))
    h.backend().login({"invite_code": " invite-abc "})
    assert route.calls.last.request.headers["code"] == "invite-abc"
    assert h.secrets.get(BEDS24_REFRESH) == "ref-1"
    assert json.loads(h.secrets.get(BEDS24_TOKEN))["token"] == "tok-1"


def test_beds24_rejected_invite_code(router) -> None:
    h = Beds24Harness()
    router.get(f"{B24}/authentication/setup").mock(return_value=httpx.Response(
        400, json={"success": False, "error": "code not valid"}))
    with pytest.raises(AuthError, match="invite code"):
        h.backend().login({"invite_code": "old"})


def test_beds24_refreshes_an_expired_token_once(router) -> None:
    h = Beds24Harness()
    h.secrets.set(BEDS24_TOKEN, json.dumps({"token": "stale", "expires_at": time.time() - 10}))
    refresh = router.get(f"{B24}/authentication/token").mock(return_value=httpx.Response(
        200, json={"token": "fresh-token", "expiresIn": 86400}))
    props = h.units(router)
    backend = h.backend()
    backend.list_units()
    backend.list_units()
    assert refresh.call_count == 1, "the new token must be cached with its expiry"
    assert refresh.calls.last.request.headers["refreshToken"] == "synthetic-refresh-token"
    assert props.calls.last.request.headers["token"] == "fresh-token"
    assert "authorization" not in props.calls.last.request.headers


def test_beds24_expired_refresh_token_asks_for_a_new_invite_code(router) -> None:
    h = Beds24Harness()
    h.secrets.delete(BEDS24_TOKEN)
    router.get(f"{B24}/authentication/token").mock(return_value=httpx.Response(
        400, json={"success": False, "error": "refresh token expired"}))
    with pytest.raises(AuthError, match="new invite code"):
        h.backend().list_units()


def test_beds24_401_triggers_one_refresh_and_retry(router) -> None:
    h = Beds24Harness()
    refresh = router.get(f"{B24}/authentication/token").mock(return_value=httpx.Response(
        200, json={"token": "fresh-token", "expiresIn": 86400}))
    props = router.get(f"{B24}/properties").mock(side_effect=[
        httpx.Response(401, json={"success": False}), ok("beds24", "properties.json")])
    assert len(h.backend().list_units()) == 1
    assert refresh.call_count == 1 and props.call_count == 2


def test_beds24_partial_write_is_reported(router) -> None:
    h = Beds24Harness()
    router.post(f"{B24}/inventory/rooms/calendar").mock(return_value=httpx.Response(201, json=[
        {"success": True, "modified": {}},
        {"success": False, "errors": [{"action": "modify", "field": "price1",
                                       "message": "value too low"}]},
    ]))
    with pytest.raises(WriteError, match="1 of 2") as info:
        h.backend().set_prices(
            [PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 2), price=Decimal("160"))])
    assert "value too low" in str(info.value) and "re-read" in str(info.value)


def test_beds24_statuses_and_window(router) -> None:
    h = Beds24Harness()
    route = h.reservations(router)
    result = h.backend().list_reservations(date(2027, 1, 1), date(2027, 12, 31))
    blocked = [r for r in result if r.status is ReservationStatus.blocked]
    assert len(blocked) == 1 and blocked[0].airbnb_code is None
    assert blocked[0].key == "beds24:5550004"
    params = route.calls[0].request.url.params
    assert params["arrivalTo"] == "2027-12-31" and params["departureFrom"] == "2027-01-01"
    assert "cancelled" in params.get_list("status") and "black" in params.get_list("status")


def test_beds24_unknown_status_is_not_counted_as_confirmed(router) -> None:
    h = Beds24Harness()
    page = fixture("beds24", "bookings_p2.json")
    page["data"][0]["status"] = "somethingNew"
    h.reservations(router, [httpx.Response(200, json=page)])
    result = h.backend().list_reservations(date(2027, 1, 1), date(2027, 12, 31))
    assert result[0].status is ReservationStatus.request


def test_beds24_reads_the_configured_price_slot(router) -> None:
    h = Beds24Harness()
    h.calendar(router)
    backend = Beds24Backend(Beds24Config(room_id=2002, price_slot="price2"), currency="EUR",
                            secrets=h.secrets)
    days = backend.get_calendar(date(2027, 1, 1), date(2027, 1, 2))
    assert [d.price for d in days] == [Decimal("999"), Decimal("999")]


def test_beds24_needs_a_room_id(router) -> None:
    h = Beds24Harness()
    backend = Beds24Backend(Beds24Config(), currency="EUR", secrets=h.secrets)
    with pytest.raises(ConfigError, match="room_id"):
        backend.get_calendar(date(2027, 1, 1), date(2027, 1, 2))


def test_beds24_attachment_is_inline_and_kept_out_of_raw(router) -> None:
    h = Beds24Harness()
    h.messages(router)
    backend = h.backend()
    last = backend.list_messages(h.r1_id)[-1]
    assert last.read is False
    (attachment,) = last.attachments
    assert attachment.name == "id.png" and attachment.mime_type == "image/png"
    assert backend.fetch_attachment(attachment).startswith(PNG_MAGIC)
    encoded = fixture("beds24", "messages.json")["data"][2]["attachment"]
    assert encoded not in json.dumps(last.raw), "document content must not reach SQLite"
    assert encoded not in last.model_dump_json()


def test_beds24_attachment_is_refetched_or_reported_gone(router) -> None:
    h = Beds24Harness()
    backend = h.backend()
    route = h.messages(router)
    stored_row = Attachment(backend="beds24", message_id="9003", index=0)
    assert backend.fetch_attachment(stored_row).startswith(PNG_MAGIC)
    assert route.calls.last.request.url.params["id"] == "9003"

    gone = fixture("beds24", "messages.json")
    gone["data"] = [gone["data"][2] | {"attachment": None}]
    route.mock(return_value=httpx.Response(200, json=gone))
    with pytest.raises(AttachmentUnavailableError, match="9003"):
        backend.fetch_attachment(stored_row)


def test_beds24_mark_read_body(router) -> None:
    h = Beds24Harness()
    route = h.send(router)
    h.backend().mark_read(["9001", "9003"])
    assert json.loads(route.calls.last.request.content) == [
        {"id": 9001, "read": True}, {"id": 9003, "read": True}]


def test_beds24_rate_limit_budget_is_reported(router) -> None:
    h = Beds24Harness()
    h.auth(router)
    status = h.backend().check_auth()
    assert status.rate_limit and status.rate_limit.remaining == 93
    assert "all:inventory" in status.scopes and status.token_expires_in_seconds == 80000


def test_beds24_waits_for_the_credit_window(router) -> None:
    h = Beds24Harness()
    h.reservations(router, [
        httpx.Response(429, headers={"X-FiveMinCreditLimit-ResetsIn": "42"}),
        *h.reservation_pages(),
    ])
    h.backend().list_reservations(date(2027, 1, 1), date(2027, 12, 31))
    assert h.sleeps == [42.0]


# ------------------------------------------------------------------------- Smoobu

DOC_KEY = "usr_live_abc123"
DOC_SECRET = "your_api_secret"
DOC_TS = "2026-04-01T12:00:00Z"
EMPTY_SHA = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def test_smoobu_canonical_string_matches_the_documented_get_example() -> None:
    # Inputs from the docs' GET example: sent as ?to=...&from=..., signed sorted.
    canonical = smoobu_mod.canonical_string(
        "get", "/api/reservations", "to=2026-04-10&from=2026-04-01", DOC_TS,
        "6ba7b810-9dad-11d1-80b4-00c04fd430c8", b"", DOC_KEY)
    assert canonical == "\n".join([
        "GET", "/api/reservations", "from=2026-04-01&to=2026-04-10", DOC_TS,
        "6ba7b810-9dad-11d1-80b4-00c04fd430c8", EMPTY_SHA, DOC_KEY])
    # Signature computed independently with `openssl dgst -sha256 -hmac ... -binary | base64`,
    # the exact pipeline of the docs' script.
    assert smoobu_mod.sign(DOC_SECRET, canonical) == "Bu2/61pneyRyjQejH7PoCJC2P8iRm3NnC9R6CGFOQho="


def test_smoobu_canonical_string_matches_the_documented_post_example() -> None:
    body = b'{"apartmentId":123,"from":"2026-04-01","to":"2026-04-10"}'
    canonical = smoobu_mod.canonical_string(
        "POST", "/api/reservations", "", DOC_TS, "550e8400-e29b-41d4-a716-446655440000", body,
        DOC_KEY)
    lines = canonical.split("\n")
    assert lines[2] == "", "an absent query is an empty line"
    assert lines[5] == "c330d36eded5ba48a781e2f2cd95420b89d92e581d779aa86d9ef60a5a6ed53a"
    assert smoobu_mod.sign(DOC_SECRET, canonical) == "64zVmuaX7u9BPPU7J8ruvr5rzoaCcpZtYgFoKGJOdig="


def test_smoobu_query_encoding_rules() -> None:
    assert smoobu_mod.canonical_query("b=2&a=1") == "a=1&b=2"
    assert smoobu_mod.canonical_query("apartments[]=7&x=a b") == "apartments%5B%5D=7&x=a%20b"
    assert smoobu_mod.canonical_query("apartments%5B%5D=7") == "apartments%5B%5D=7"
    assert smoobu_mod.canonical_query("") == ""


def _verify_signature(request: httpx.Request, key: str, secret: str) -> None:
    """Recompute the signature from what was actually put on the wire."""
    path, _, query = request.url.raw_path.decode().partition("?")
    assert query == smoobu_mod.canonical_query(query), "the sent query must already be canonical"
    canonical = "\n".join([
        request.method, path, query, request.headers["X-Timestamp"], request.headers["X-Nonce"],
        hashlib.sha256(request.content).hexdigest(), key])
    expected = base64.b64encode(
        hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).digest()).decode()
    assert request.headers["X-Signature"] == expected
    assert request.headers["X-API-Key"] == key
    assert "api-key" not in request.headers, "the legacy header must not be used"


def test_smoobu_requests_are_signed_as_sent(router) -> None:
    h = SmoobuHarness()
    rates = h.calendar(router)
    write = h.price_write(router)
    backend = h.backend()
    backend.get_calendar(date(2027, 1, 1), date(2027, 1, 7))
    backend.set_prices(
        [PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 2), price=Decimal("160"))])
    get_request, post_request = rates.calls.last.request, write.calls.last.request
    assert "apartments%5B%5D=7007" in get_request.url.raw_path.decode()
    for request in (get_request, post_request):
        _verify_signature(request, "usr_test_synthetic", "synthetic-smoobu-secret")
    assert get_request.headers["X-Nonce"] != post_request.headers["X-Nonce"]
    assert get_request.headers["X-Timestamp"].endswith("Z")


def test_smoobu_blocked_and_cancelled(router) -> None:
    h = SmoobuHarness()
    h.reservations(router)
    result = h.backend().list_reservations(date(2027, 1, 1), date(2027, 12, 31))
    statuses = {r.backend_id: r.status for r in result}
    assert statuses["880004"] is ReservationStatus.blocked
    assert statuses["880002"] is ReservationStatus.cancelled


def test_smoobu_retry_after_is_a_unix_timestamp(router) -> None:
    h = SmoobuHarness()
    h.reservations(router, [
        httpx.Response(429, headers={"X-RateLimit-Retry-After": str(int(time.time()) + 30)}),
        *h.reservation_pages(),
    ])
    h.backend().list_reservations(date(2027, 1, 1), date(2027, 12, 31))
    assert len(h.sleeps) == 1 and 25 <= h.sleeps[0] <= 31


# --------------------------------------------------------------------- Hospitable

ATTACHMENT_URL = "https://files.example.invalid/synthetic/id.png"


def test_hospitable_sends_a_bearer_token(router) -> None:
    h = HospitableHarness()
    route = h.units(router)
    h.backend().list_units()
    assert route.calls.last.request.headers["Authorization"] == "Bearer synthetic-hospitable-pat"


def test_hospitable_login_drops_a_rejected_token(router) -> None:
    h = HospitableHarness()
    h.secrets.data.clear()
    h.auth(router, accepted=False)
    with pytest.raises(AuthError):
        h.backend().login({"pat": "wrong"})
    assert h.secrets.get(HOSPITABLE_PAT) is None


def test_hospitable_attachment_download_does_not_leak_the_token(router) -> None:
    h = HospitableHarness()
    h.messages(router)
    download = router.get(ATTACHMENT_URL).mock(
        return_value=httpx.Response(200, content=PNG_MAGIC + b"x"))
    backend = h.backend()
    (attachment,) = backend.list_messages(h.r1_id)[-1].attachments
    assert attachment.url == ATTACHMENT_URL
    assert backend.fetch_attachment(attachment).startswith(PNG_MAGIC)
    assert "authorization" not in download.calls.last.request.headers


def test_hospitable_expired_attachment_link(router) -> None:
    h = HospitableHarness()
    router.get(ATTACHMENT_URL).mock(return_value=httpx.Response(403))
    attachment = Attachment(backend="hospitable", message_id="m1", url=ATTACHMENT_URL)
    with pytest.raises(AttachmentUnavailableError, match="m1"):
        h.backend().fetch_attachment(attachment)


def test_hospitable_message_ids_are_stable(router) -> None:
    h = HospitableHarness()
    h.messages(router)
    backend = h.backend()
    first = [m.id for m in backend.list_messages(h.r1_id)]
    assert first == [m.id for m in backend.list_messages(h.r1_id)]


def test_hospitable_sends_are_throttled_per_reservation(router) -> None:
    h = HospitableHarness()
    h.send(router)
    backend = h.backend()
    backend.send_message(h.r1_id, "one")
    backend.send_message(h.r1_id, "two")
    assert len(h.sleeps) == 1 and 30 <= h.sleeps[0] <= 31
