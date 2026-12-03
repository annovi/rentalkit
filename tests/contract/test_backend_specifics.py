"""Behaviour that only one backend has: token refresh, request signing, attachments."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import date, timedelta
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
    BackendError,
    ConfigError,
    RateLimitError,
    WriteError,
    own_words,
)
from rentalkit.models import Attachment, PriceRange, ReservationStatus, Sender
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


def test_beds24_an_answer_that_says_no_is_marked_as_the_platforms_own_words(router) -> None:
    """Beds24 can answer HTTP 200 with `success: false` and a text of its own. A command
    run by hand prints the text; the lines of the scheduled job leave it out."""
    h = Beds24Harness()
    words = "Booking of Example Muller is locked"
    router.get(f"{B24}/bookings").mock(return_value=httpx.Response(
        200, json={"success": False, "error": words}))
    with pytest.raises(BackendError) as failed:
        h.backend().list_reservations(date(2027, 1, 1), date(2027, 1, 31))
    assert str(failed.value) == f"beds24 API error on GET /bookings: {words}"
    assert own_words(failed.value) == "beds24 API error on GET /bookings"


def test_beds24_rejected_invite_code(router) -> None:
    h = Beds24Harness()
    router.get(f"{B24}/authentication/setup").mock(return_value=httpx.Response(
        400, json={"success": False, "error": "code not valid"}))
    with pytest.raises(AuthError, match="invite code"):
        h.backend().login({"invite_code": "old"})


@pytest.mark.parametrize("status", [500, 503])
def test_beds24_a_fault_at_the_login_is_not_a_rejected_invite_code(router, status) -> None:
    """Beds24 being down says nothing about the code: the owner must not be sent to
    create a new one for an answer that is no judgement of the one typed."""
    h = Beds24Harness()
    h.secrets.data.clear()
    router.get(f"{B24}/authentication/setup").mock(return_value=httpx.Response(
        status, json={"success": False, "error": "service unavailable"}))
    with pytest.raises(BackendError) as failed:
        h.backend().login({"invite_code": "typed-invite-code"})
    assert not isinstance(failed.value, AuthError)
    text = str(failed.value)
    assert own_words(failed.value) == (
        f"beds24 API error: HTTP {status} on GET /authentication/setup")
    assert "invite code" not in text and "rejected" not in text
    assert "typed-invite-code" not in text
    assert h.secrets.get(BEDS24_REFRESH) is None and h.secrets.get(BEDS24_TOKEN) is None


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
    # One day wider on each side: the description does not say whether the day counts.
    assert params["arrivalTo"] == "2028-01-01" and params["departureFrom"] == "2026-12-31"
    assert "cancelled" in params.get_list("status") and "black" in params.get_list("status")


def beds24_booking(**change) -> dict:
    return {**fixture("beds24", "booking_invoice.json")["data"][0], **change}


def beds24_bookings(router, data: list) -> respx.Route:
    return router.get(f"{B24}/bookings").mock(return_value=httpx.Response(200, json={
        "success": True, "type": "booking", "count": len(data),
        "pages": {"nextPageExists": False, "nextPageLink": None}, "data": data}))


def test_beds24_stays_outside_the_window_are_dropped_and_a_title_is_not_a_name(router) -> None:
    h = Beds24Harness()
    beds24_bookings(router, [
        beds24_booking(id=1, apiReference="EDGE", arrival="2027-03-28", departure="2027-04-01"),
        beds24_booking(id=2, apiReference="BEFORE", arrival="2027-03-25",
                       departure="2027-03-31"),
        beds24_booking(id=3, apiReference="AFTER", arrival="2027-05-01", departure="2027-05-03"),
        beds24_booking(id=4, apiReference="TITLE", arrival="2027-04-10", departure="2027-04-12",
                       title="Mr", firstName="", lastName=""),
    ])
    found = {r.airbnb_code: r for r in h.backend().list_reservations(
        date(2027, 4, 1), date(2027, 4, 30))}
    assert sorted(found) == ["EDGE", "TITLE"]
    assert found["TITLE"].guest_name == "" and found["TITLE"].first_name == ""


def test_beds24_modified_since_is_sent_in_utc(router) -> None:
    from datetime import UTC, datetime, timezone

    h = Beds24Harness()
    route = beds24_bookings(router, [])
    plus_two = timezone(timedelta(hours=2))
    h.backend().list_reservations(date(2027, 4, 1), date(2027, 4, 30),
                                  modified_since=datetime(2026, 6, 1, 12, 0, tzinfo=plus_two))
    assert route.calls.last.request.url.params["modifiedFrom"] == "2026-06-01T10:00:00Z"
    h.backend().list_reservations(date(2027, 4, 1), date(2027, 4, 30),
                                  modified_since=datetime(2026, 6, 1, 12, 0, tzinfo=UTC))
    assert route.calls.last.request.url.params["modifiedFrom"] == "2026-06-01T12:00:00Z"
    h.backend().list_reservations(date(2027, 4, 1), date(2027, 4, 30),
                                  modified_since=datetime(2026, 6, 1, 12, 0))
    assert route.calls.last.request.url.params["modifiedFrom"] == "2026-06-01T12:00:00Z"


def test_beds24_invoice_tells_charges_from_payments_by_their_type(router) -> None:
    h = Beds24Harness()

    def item(kind: str, description: str, amount: float, **more) -> dict:
        return {"type": kind, "description": description, "amount": amount, **more}

    route = beds24_bookings(router, [
        beds24_booking(id=7, invoiceItems=[item("charge", "wrong booking", 1, lineTotal=1)]),
        beds24_booking(invoiceItems=[
            item("charge", "Accommodation 2 nights", 200, qty=2),
            item("charge", "Late check-out", 30, qty=0),
            item("charge", "Credit note", 20, qty=-1),
            item("charge", "Extra bed", 15),                      # no qty: counted once
            item("charge", "Host payout correction", 5, qty=1),   # a charge, whatever it says
            item("payment", "Card", 150, lineTotal=150),
            item("payment", "Airbnb expected payout", 280, lineTotal=280),
        ]),
    ])
    lines = h.backend().get_invoice(h.r1_id)
    assert [(line.kind.value, line.amount) for line in lines] == [
        ("accommodation", Decimal("400")), ("other", Decimal("0")), ("other", Decimal("-20")),
        ("other", Decimal("15")), ("other", Decimal("5")),
        ("payment", Decimal("150")), ("payout", Decimal("280")),
    ]
    params = route.calls.last.request.url.params
    assert params["id"] == h.r1_id and params["departureFrom"] == "2000-01-01"


def test_beds24_a_booking_that_is_not_returned_is_an_error_not_an_empty_invoice(router) -> None:
    h = Beds24Harness()
    beds24_bookings(router, [])
    with pytest.raises(BackendError, match="did not return booking 5550001"):
        h.backend().get_invoice(h.r1_id)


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


FILE_LINK = "https://files.example.invalid/synthetic/attachment-9003"


def beds24_messages(router, change) -> respx.Route:
    """The synthetic conversation, with the last message (the one with a picture) changed."""
    data = fixture("beds24", "messages.json")
    data["data"][2] = data["data"][2] | change
    return router.get(f"{B24}/bookings/messages").mock(
        return_value=httpx.Response(200, json=data))


def test_beds24_attachment_content_is_decoded_strictly() -> None:
    from rentalkit.backends.beds24 import _decode_content

    picture = PNG_MAGIC + b"synthetic"
    encoded = base64.b64encode(picture).decode()
    assert _decode_content(encoded) == picture
    assert _decode_content("data:image/png;base64," + encoded) == picture
    assert _decode_content(encoded.rstrip("=")) == picture, "padding left out"
    assert _decode_content(encoded[:12] + "\r\n" + encoded[12:]) == picture, "line breaks"
    odd = b"\xfb\xff\xfe" * 5
    assert _decode_content(base64.urlsafe_b64encode(odd).decode()) == odd
    for junk in ("/files/attachment.jpg", "not available!", "data:image/png,raw", "", "   "):
        assert _decode_content(junk) is None, f"{junk!r} is not file content"


def test_beds24_attachment_given_as_a_link_is_downloaded_without_the_token(router) -> None:
    h = Beds24Harness()
    backend = h.backend()
    beds24_messages(router, {"attachment": FILE_LINK})
    download = router.get(FILE_LINK).mock(
        return_value=httpx.Response(200, content=PNG_MAGIC + b"y"))
    last = backend.list_messages(h.r1_id)[-1]
    (attachment,) = last.attachments
    assert attachment.url == FILE_LINK and attachment.inline_data is None
    assert last.raw["attachment"] == "<stripped: a link>", "a link can carry a signature"
    assert backend.fetch_attachment(attachment) == PNG_MAGIC + b"y"
    assert "token" not in download.calls.last.request.headers

    router.get(FILE_LINK).mock(return_value=httpx.Response(403))
    with pytest.raises(AttachmentUnavailableError, match="HTTP 403"):
        backend.fetch_attachment(attachment)
    router.get(FILE_LINK).mock(return_value=httpx.Response(500))
    with pytest.raises(BackendError, match="HTTP 500") as failed:
        backend.fetch_attachment(attachment)
    assert type(failed.value) is BackendError, "a server error is worth another try"


def test_beds24_unreadable_attachment_content_is_not_filed(router) -> None:
    h = Beds24Harness()
    backend = h.backend()
    beds24_messages(router, {"attachment": "/files/attachment.jpg"})
    last = backend.list_messages(h.r1_id)[-1]
    (attachment,) = last.attachments
    assert attachment.inline_data is None and attachment.url is None
    assert last.raw["attachment"] == "<stripped: 21 base64 characters, not readable>"
    with pytest.raises(AttachmentUnavailableError, match="no readable content"):
        backend.fetch_attachment(attachment)

    beds24_messages(router, {"attachment": {"unexpected": "shape"}})
    last = backend.list_messages(h.r1_id)[-1]
    assert last.raw["attachment"] == "<stripped: dict>" and len(last.attachments) == 1


def test_beds24_reads_messages_of_any_age_and_never_files_another_messages_picture(
    router,
) -> None:
    h = Beds24Harness()
    backend = h.backend()
    route = h.messages(router)
    backend.list_messages(h.r1_id)
    params = route.calls.last.request.url.params
    assert params["bookingId"] == h.r1_id and params["maxAge"] == "999"

    route = beds24_messages(router, {"id": 9999})  # the answer is about another message
    with pytest.raises(AttachmentUnavailableError, match="9003"):
        backend.fetch_attachment(Attachment(backend="beds24", message_id="9003", index=0))
    params = route.calls.last.request.url.params
    assert params["id"] == "9003" and params["maxAge"] == "999"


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


def hospitable_messages(router, h: HospitableHarness, data: list) -> respx.Route:
    return router.get(f"{HOSP}/reservations/{h.r1_id}/messages").mock(
        return_value=httpx.Response(200, json={"data": data}))


def test_hospitable_message_ids_come_from_the_platform_id(router) -> None:
    h = HospitableHarness()
    base = {"platform": "airbnb", "reservation_id": h.r1_id, "sender_type": "guest",
            "attachments": []}
    hospitable_messages(router, h, [  # newest first, as the platform lists them
        base | {"body": "no platform id at all", "created_at": "2027-03-01T10:10:00Z"},
        base | {"platform_id": "0", "body": "typed in the channel manager",
                "created_at": "2027-03-01T10:09:00Z"},
        base | {"platform_id": "30771", "body": "second", "created_at": "2027-03-01T10:05:00Z"},
        base | {"platform_id": 30770, "body": "first", "created_at": "2027-03-01T10:00:00Z"},
    ])
    listed = h.backend().list_messages(h.r1_id)
    assert [m.body for m in listed] == ["first", "second", "typed in the channel manager",
                                        "no platform id at all"], "oldest first"
    assert [m.id for m in listed[:2]] == ["airbnb-30770", "airbnb-30771"]
    for derived in listed[2:]:
        assert derived.id == "m" + derived.previous_ids[0] and len(derived.id) == 17
        assert len(derived.previous_ids) == 1
    # A message that has the booking site's id also names the id it had before it got
    # one, so that what was stored under that id stays with it (see
    # test_hospitable_message_ids.py).
    for named in listed[:2]:
        legacy, before = named.previous_ids
        assert len(legacy) == 16 and before == "m" + legacy
    assert not any(m.previous_shared for m in listed)


def test_hospitable_two_pictures_sent_in_the_same_second_stay_two_messages(router) -> None:
    """A picture message has no text. Two of them in one second used to get one id, and
    the second picture was lost."""
    h = HospitableHarness()
    picture = {"platform": "airbnb", "reservation_id": h.r1_id, "sender_type": "guest",
               "body": "", "created_at": "2027-03-01T10:07:00Z"}
    links = [f"https://files.example.invalid/synthetic/{name}.jpg" for name in ("a", "b")]
    hospitable_messages(router, h, [
        picture | {"attachments": [{"type": "image", "url": link}]} for link in links])
    now = [1000.0]
    backend = h.backend(clock=lambda: now[0])
    first = backend.list_messages(h.r1_id)
    assert len({m.id for m in first}) == 2 and first[1].id == first[0].id + "-2"
    now[0] += 40
    assert [m.id for m in backend.list_messages(h.r1_id)] == [m.id for m in first], "stable"
    assert first[0].previous_ids == first[1].previous_ids
    assert all(m.previous_shared for m in first), "what was stored under that id is rechecked"
    assert [a.url for m in first for a in m.attachments] == links
    assert [a.message_id for m in first for a in m.attachments] == [m.id for m in first]

    hospitable_messages(router, h, [
        picture | {"platform_id": str(7000 + n), "attachments": [{"type": "image", "url": link}]}
        for n, link in enumerate(links)])
    now[0] += 40
    named = backend.list_messages(h.r1_id)
    assert [m.id for m in named] == ["airbnb-7000", "airbnb-7001"]
    assert all(m.previous_shared for m in named)


def test_hospitable_attachments_follow_the_published_shape(router) -> None:
    h = HospitableHarness()
    one, two = (f"https://files.example.invalid/synthetic/{n}" for n in (1, 2))
    hospitable_messages(router, h, [{
        "platform": "airbnb", "platform_id": "9", "reservation_id": h.r1_id, "body": "",
        "sender_type": "guest", "created_at": "2027-03-01T10:07:00Z",
        "attachments": [{"type": "image", "url": one}, "junk",
                        {"type": "video", "url": ""},
                        {"type": "image", "url": two, "name": 5}],
    }])
    (message,) = h.backend().list_messages(h.r1_id)
    assert [(a.index, a.url, a.name) for a in message.attachments] == [
        (0, one, None), (2, None, None), (3, two, None)]
    assert [a.mime_type for a in message.attachments] == [None, "video/mp4", None], (
        "a video is announced as one, so that it is not downloaded")


def test_hospitable_a_third_message_to_one_reservation_in_a_minute_waits(router) -> None:
    h = HospitableHarness()
    h.send(router)
    backend = h.backend(clock=lambda: 1000.0)
    backend.send_message(h.r1_id, "one")
    backend.send_message(h.r1_id, "two")
    assert h.sleeps == [], "two a minute are allowed"
    backend.send_message(h.r1_id, "three")
    assert h.sleeps == [60.0]


def test_hospitable_a_conversation_read_seconds_ago_is_not_asked_for_again(router) -> None:
    """Two readings a minute are allowed for one conversation: the second and third
    within half a minute are answered from the first, and nothing waits."""
    h = HospitableHarness()
    route = h.messages(router)
    other = router.get(f"{HOSP}/reservations/other/messages").mock(
        return_value=httpx.Response(200, json={"data": []}))
    now = [1000.0]
    backend = h.backend(clock=lambda: now[0])
    first = backend.list_messages(h.r1_id)
    now[0] += 20
    again = backend.list_messages(h.r1_id)
    assert route.call_count == 1 and h.sleeps == []
    assert [m.id for m in again] == [m.id for m in first]
    again[0].body = "changed by the caller"
    assert backend.list_messages(h.r1_id)[0].body == first[0].body, "a copy is handed out"
    backend.list_messages("other")
    assert other.call_count == 1, "each conversation is kept by itself"
    now[0] += 11.5  # 31.5 s after the first reading
    backend.list_messages(h.r1_id)
    assert route.call_count == 2 and h.sleeps == []


def test_hospitable_a_sent_message_and_a_dead_link_end_the_reuse_of_a_reading(router) -> None:
    h = HospitableHarness()
    route = h.messages(router)
    h.send(router)
    router.get(ATTACHMENT_URL).mock(return_value=httpx.Response(403))
    now = [1000.0]
    backend = h.backend(clock=lambda: now[0])
    (attachment,) = backend.list_messages(h.r1_id)[-1].attachments
    with pytest.raises(AttachmentUnavailableError):
        backend.fetch_attachment(attachment)
    backend.list_messages(h.r1_id)
    assert route.call_count == 2, "a link that did not work is not handed out again"
    # A minute later: a third reading inside the minute is not sent at all (see
    # test_hospitable_conversation_limit.py).
    now[0] += 61
    backend.list_messages(h.r1_id)
    backend.list_messages(h.r1_id)
    assert route.call_count == 3, "used again"
    backend.send_message(h.r1_id, "See you soon")
    backend.list_messages(h.r1_id)
    assert route.call_count == 4, "the conversation changed"


def test_hospitable_waits_after_a_refusal_that_names_no_time(router) -> None:
    h = HospitableHarness()
    router.get(f"{HOSP}/reservations/{h.r1_id}/messages").mock(
        side_effect=[httpx.Response(429), ok("hospitable", "messages.json")])
    assert len(h.backend().list_messages(h.r1_id)) == 3
    assert h.sleeps == [16.0]


def test_hospitable_a_refusal_right_after_its_own_reading_is_not_waited_for(router) -> None:
    """Read from here within the last minute, so it is the limit of this one
    conversation: an error for it, and no waiting that would hold up the others."""
    h = HospitableHarness()
    router.get(f"{HOSP}/reservations/{h.r1_id}/messages").mock(side_effect=[
        ok("hospitable", "messages.json"),
        httpx.Response(429, json={"message": "Too Many Attempts."}),
        ok("hospitable", "messages.json"),
    ])
    now = [1000.0]
    backend = h.backend(clock=lambda: now[0])
    backend.list_messages(h.r1_id)
    now[0] += 40
    with pytest.raises(BackendError, match="Too Many Attempts.*try again in a minute") as caught:
        backend.list_messages(h.r1_id)
    assert not isinstance(caught.value, RateLimitError) and h.sleeps == []
    now[0] += 61
    assert len(backend.list_messages(h.r1_id)) == 3


def test_hospitable_a_sent_message_comes_back_as_it_was_sent(router) -> None:
    """The answer to a send is 202 with a reference: the message is delivered in the
    background, and the conversation names that reference when it holds the message."""
    h = HospitableHarness()
    h.send(router)
    reference = "2d637b98-2e20-470e-a582-83c4304d48a8"
    sent = h.backend().send_message(h.r1_id, "See you soon")
    assert sent is not None and sent.pending and not sent.unconfirmed
    assert (sent.id, sent.sender, sent.body) == (f"sent-{reference}", Sender.host, "See you soon")
    assert sent.sent_at is not None and sent.reservation_id == h.r1_id

    hospitable_messages(router, h, [{
        "platform": "airbnb", "platform_id": "8100", "reservation_id": h.r1_id,
        "sender_type": "host", "source": "public_api", "body": "See you soon",
        "created_at": "2027-03-01T10:07:00Z", "attachments": [],
        "sent_reference_id": reference,
    }])
    (listed,) = h.backend().list_messages(h.r1_id)
    assert listed.id == "airbnb-8100" and sent.id in listed.previous_ids

    router.post(f"{HOSP}/reservations/{h.r1_id}/messages").mock(
        return_value=httpx.Response(202, json={}))
    assert h.backend().send_message(h.r1_id, "no reference came back") is None


def test_hospitable_a_refused_message_names_the_field_that_is_wrong(router) -> None:
    h = HospitableHarness()
    router.post(f"{HOSP}/reservations/{h.r1_id}/messages").mock(
        return_value=httpx.Response(422, json={
            "message": "The given data was invalid.",
            "errors": {"body": ["The body field is required.", 7], "images": "junk"}}))
    with pytest.raises(BackendError, match="The body field is required") as caught:
        h.backend().send_message(h.r1_id, "x")
    assert "given data was invalid" not in str(caught.value), "the precise reason wins"


def hospitable_reservation(**change) -> dict:
    return {**fixture("hospitable", "reservations_p1.json")["data"][0], **change}


def hospitable_reservations(router, data: list) -> respx.Route:
    return router.get(f"{HOSP}/reservations").mock(
        return_value=httpx.Response(200, json={"data": data}))


@pytest.mark.parametrize(("category", "sub", "stay", "expected"), [
    ("accepted", "accepted", "guest_stay", ReservationStatus.confirmed),
    ("request", "awaiting approval", "guest_stay", ReservationStatus.request),
    ("checkpoint", "checkpoint", "guest_stay", ReservationStatus.request),
    ("checkpoint", "voided", "guest_stay", ReservationStatus.cancelled),
    ("not accepted", "declined", "guest_stay", ReservationStatus.cancelled),
    ("not_accepted", "expired", "guest_stay", ReservationStatus.cancelled),
    ("cancelled", None, "guest_stay", ReservationStatus.cancelled),
    ("unknown", None, "guest_stay", ReservationStatus.request),
    ("something new", None, "guest_stay", ReservationStatus.request),
    ("accepted", "accepted", "owner_stay", ReservationStatus.blocked),
    ("unknown", None, "owner_stay", ReservationStatus.blocked),
    ("cancelled", None, "owner_stay", ReservationStatus.cancelled),
])
def test_hospitable_statuses_follow_the_published_categories(
        router, category, sub, stay, expected) -> None:
    h = HospitableHarness()
    hospitable_reservations(router, [hospitable_reservation(
        reservation_status={"current": {"category": category, "sub_category": sub}},
        stay_type=stay)])
    (found,) = h.backend().list_reservations(date(2027, 3, 1), date(2027, 3, 31))
    assert found.status is expected


def test_hospitable_asks_by_check_in_and_starts_a_year_earlier(router) -> None:
    """The platform compares the dates with the check-in only, so a stay that began
    before the window and is still running has to be asked for explicitly."""
    h = HospitableHarness()

    def stay(code: str, arrival: str, departure: str) -> dict:
        return hospitable_reservation(
            id=code, code=code, platform_id=code,
            arrival_date=f"{arrival}T00:00:00+01:00", departure_date=f"{departure}T00:00:00+01:00")

    route = hospitable_reservations(router, [
        stay("RUNNING", "2027-01-20", "2027-03-05"),
        stay("OVER", "2027-01-20", "2027-02-10"),
        stay("INSIDE", "2027-03-10", "2027-03-14"),
    ])
    found = h.backend().list_reservations(date(2027, 3, 1), date(2027, 3, 31))
    assert sorted(r.airbnb_code for r in found) == ["INSIDE", "RUNNING"]
    params = route.calls.last.request.url.params
    assert params["date_query"] == "checkin"
    assert (params["start_date"], params["end_date"]) == ("2026-03-01", "2027-03-31")
    assert params["properties[]"] == h.prop and params["per_page"] == "100"


def test_hospitable_money_is_in_the_minor_unit_of_its_currency(router) -> None:
    h = HospitableHarness()
    hospitable_reservations(router, [
        hospitable_reservation(id="yen", platform_id="YEN", financials={
            "currency": "JPY", "guest": {"total_price": {"amount": 62000}}, "host": {}}),
        hospitable_reservation(id="dinar", platform_id="DINAR", financials={
            "currency": "KWD", "guest": {"total_price": {"amount": 62000}}, "host": {}}),
        hospitable_reservation(id="euro", platform_id="EURO", financials={
            "currency": "EUR", "guest": {"total_price": {"amount": 62000}}, "host": {}}),
    ])
    found = {r.airbnb_code: r for r in h.backend().list_reservations(
        date(2027, 3, 1), date(2027, 3, 31))}
    assert (found["YEN"].total_price, found["YEN"].currency) == (Decimal("62000"), "JPY")
    assert found["DINAR"].total_price == Decimal("62.000")
    assert found["EURO"].total_price == Decimal("620.00")


def test_hospitable_writes_prices_in_the_currency_the_calendar_shows(router) -> None:
    h = HospitableHarness()
    router.get(f"{HOSP}/properties/{h.prop}/calendar").mock(
        return_value=httpx.Response(200, json={"data": {"days": [{
            "date": "2027-01-01", "price": {"amount": 15000, "currency": "JPY"},
            "min_stay": 2, "status": {"available": True}}]}}))
    write = h.price_write(router)
    backend = h.backend()
    (day,) = backend.get_calendar(date(2027, 1, 1), date(2027, 1, 1))
    assert day.price == Decimal("15000")
    backend.set_prices([PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 1),
                                   price=Decimal("16000"), min_stay=3)])
    assert json.loads(write.calls.last.request.content) == {"dates": [
        {"date": "2027-01-01", "price": {"amount": 16000}, "min_stay": 3}]}


def test_hospitable_asks_the_property_for_its_currency_before_a_write(router) -> None:
    """A write names no currency. Without a reading of the calendar, the property says
    which one its prices are in; an amount that currency cannot hold is refused."""
    h = HospitableHarness()
    write = h.price_write(router)
    asked = router.get(f"{HOSP}/properties/{h.prop}").mock(
        return_value=httpx.Response(200, json={"data": {"id": h.prop, "currency": "JPY"}}))
    backend = h.backend()
    one_day = dict(start=date(2027, 1, 1), end=date(2027, 1, 1))
    with pytest.raises(WriteError, match="165.50 cannot be written.*JPY is 1"):
        backend.set_prices([PriceRange(price=Decimal("16000"), start=date(2027, 1, 2),
                                       end=date(2027, 1, 2)),
                            PriceRange(price=Decimal("165.50"), **one_day)])
    assert not write.called, "nothing is written when one amount cannot be"
    backend.set_prices([PriceRange(price=Decimal("16000"), **one_day)])
    assert json.loads(write.calls.last.request.content) == {"dates": [
        {"date": "2027-01-01", "price": {"amount": 16000}}]}
    assert asked.call_count == 1, "asked once"

    euro = HospitableHarness()
    euro.price_write(router)
    with pytest.raises(WriteError, match="smallest amount in EUR is 0.01"):
        euro.backend().set_prices([PriceRange(price=Decimal("165.505"), **one_day)])


def test_hospitable_min_stay_goes_with_the_price_only_when_given(router) -> None:
    h = HospitableHarness()
    write = h.price_write(router)
    h.backend().set_prices([
        PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 1), price=Decimal("165.50"),
                   min_stay=4),
        PriceRange(start=date(2027, 1, 2), end=date(2027, 1, 2), price=Decimal("170")),
    ])
    assert json.loads(write.calls.last.request.content)["dates"] == [
        {"date": "2027-01-01", "price": {"amount": 16550}, "min_stay": 4},
        {"date": "2027-01-02", "price": {"amount": 17000}},
    ]


def test_hospitable_refuses_dates_later_than_the_calendar_takes(router) -> None:
    h = HospitableHarness()
    write = h.price_write(router)
    last = date(2026, 12, 2) + timedelta(days=1095)
    with pytest.raises(WriteError, match="1095 days"):
        h.backend().set_prices([PriceRange(start=date(2027, 1, 1), end=last + timedelta(days=1),
                                           price=Decimal("100"))])
    assert not write.called, "nothing is written, not even the dates that would be taken"
    h.backend().set_prices([PriceRange(start=last, end=last, price=Decimal("100"))])
    assert write.called


def test_hospitable_refused_price_write_says_why(router) -> None:
    h = HospitableHarness()
    h.price_write(router, fail=True)
    with pytest.raises(BackendError, match="Dynamic Pricing is enabled"):
        h.backend().set_prices(
            [PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 2), price=Decimal("160"))])


def test_hospitable_rejection_keeps_the_reason_the_platform_gives(router) -> None:
    h = HospitableHarness()
    router.get(f"{HOSP}/properties").mock(return_value=httpx.Response(
        401, json={"message": "This IP address is not on the allowlist of the token."}))
    status = h.backend().check_auth()
    assert not status.ok and "not on the allowlist" in status.detail
    with pytest.raises(AuthError, match="not on the allowlist.*network addresses"):
        h.backend().login({"pat": "synthetic"})


def test_hospitable_the_code_the_guest_sees_is_the_key(router) -> None:
    h = HospitableHarness()
    row = hospitable_reservation(platform_id="HMPLATFORM")
    del row["code"]  # not a field of the published reservation
    hospitable_reservations(router, [row])
    (found,) = h.backend().list_reservations(date(2027, 3, 1), date(2027, 3, 31))
    assert found.airbnb_code == "HMPLATFORM" and found.key == "HMPLATFORM"


def test_hospitable_automatic_messages_are_not_the_hosts_answer(router) -> None:
    h = HospitableHarness()
    base = {"platform": "airbnb", "reservation_id": h.r1_id, "attachments": []}

    def message(number: int, sender_type: str, source: str) -> dict:
        return {**base, "platform_id": str(number), "sender_type": sender_type, "source": source,
                "body": f"text {number}", "created_at": f"2027-03-01T10:0{number}:00Z"}

    hospitable_messages(router, h, [
        message(1, "guest", "platform"), message(2, "host", "automated"),
        message(3, "host", "AI"), message(4, "host", "hospitable"),
        message(5, "host", "public_api"), message(6, "host", "platform"),
    ])
    assert [m.sender for m in h.backend().list_messages(h.r1_id)] == [
        Sender.guest, Sender.automatic, Sender.automatic, Sender.host, Sender.host, Sender.host]


def test_hospitable_invoice_lines_add_up_to_the_revenue(router) -> None:
    h = HospitableHarness()
    router.get(f"{HOSP}/reservations/{h.r1_id}").mock(return_value=httpx.Response(200, json={
        "data": {"id": h.r1_id, "financials": {"currency": "EUR", "host": {
            "accommodation": {"amount": 50000, "label": "Accommodation"},
            "guest_fees": [{"amount": 12000, "label": "Cleaning Fee"}],
            "host_fees": [{"amount": -1860, "label": "Host Service Fee"}],
            "discounts": [{"amount": -5000, "label": "Weekly discount"}],
            "adjustments": [{"amount": -1000, "label": "Resolution Adjustment"}, "junk"],
            "taxes": [{"amount": 900, "label": "City taxes"}],
            "revenue": {"amount": 55040, "label": "Gross Revenue"},
        }}}}))
    lines = h.backend().get_invoice(h.r1_id)
    assert [(line.kind.value, line.description, line.amount) for line in lines] == [
        ("accommodation", "Accommodation", Decimal("500.00")),
        ("cleaning", "Cleaning Fee", Decimal("120.00")),
        ("host_fee", "Host Service Fee", Decimal("-18.60")),
        ("other", "Weekly discount", Decimal("-50.00")),
        ("other", "Resolution Adjustment", Decimal("-10.00")),
        ("tax", "City taxes", Decimal("9.00")),
        ("payout", "Host revenue", Decimal("550.40")),
    ]
    charges = sum(line.amount for line in lines if line.kind.value != "payout")
    assert charges == lines[-1].amount


# -------------------------------------------------------------------------- Smoobu


def test_smoobu_message_text_falls_back_to_the_html_body(router) -> None:
    """The documented example of a message has an empty text and the words in HTML."""
    h = SmoobuHarness()
    data = fixture("smoobu", "messages.json")
    data["messages"][1] = {"id": 302, "subject": "", "message": "", "type": 2,
                           "htmlMessage": "<div>Great &amp; see you</div>"}
    data["messages"][2] |= {
        "message": "",
        "messageHtml": "<p>Here is <b>my ID</b><br>and my partner&#39;s</p>"
                       "<img src='https://files.example.invalid/synthetic/x.jpg'>"}
    router.get(f"{SMOOBU}/api/reservations/{h.r1_id}/messages").mock(
        return_value=httpx.Response(200, json=data))
    listed = h.backend().list_messages(h.r1_id)
    assert listed[0].body == "Hello, we arrive at 15:00", "plain text wins when there is some"
    assert listed[1].body == "Great & see you"
    assert listed[2].body == "Here is my ID\nand my partner's"
    assert listed[2].attachments == [], "pictures are not passed on by this API"


def test_smoobu_blank_message_text_also_falls_back_to_the_html_body(router) -> None:
    h = SmoobuHarness()
    data = fixture("smoobu", "messages.json")
    data["messages"][0] |= {"message": "  \n ", "messageHtml": "<p>Only here</p>"}
    router.get(f"{SMOOBU}/api/reservations/{h.r1_id}/messages").mock(
        return_value=httpx.Response(200, json=data))
    assert h.backend().list_messages(h.r1_id)[0].body == "Only here"


def test_smoobu_an_element_included_in_another_is_not_charged_twice(router) -> None:
    """`priceIncludedInId` names the element whose amount already holds this one."""
    h = SmoobuHarness()

    def element(number: int, kind: str, name: str, amount: float, inside=None) -> dict:
        return {"id": number, "type": kind, "name": name, "amount": amount,
                "currencyCode": "EUR", "priceIncludedInId": inside}

    router.get(f"{SMOOBU}/api/reservations/{h.r1_id}/price-elements").mock(
        return_value=httpx.Response(200, json={"priceElements": [
            element(1, "basePrice", "Base price", 150),
            element(2, "cleaningFee", "Cleaning fee", 10),
            element(3, "addon", "Breakfast", 22.5, inside=1),
            element(4, "addon", "Juice", 2.5, inside=3),
            element(5, "longStayDiscount", "Long stay discount", -5),
            element(6, "addon", "Parking", 8, inside=99),  # its holder is not listed
            element(7, "additionalGuestFee", "Extra guest", 20),
        ]}))
    lines = h.backend().get_invoice(h.r1_id)
    assert [(line.kind.value, line.description, line.amount) for line in lines] == [
        ("accommodation", "Base price", Decimal("127.5")),
        ("cleaning", "Cleaning fee", Decimal("10")),
        ("other", "Breakfast", Decimal("20.0")),
        ("other", "Juice", Decimal("2.5")),
        ("other", "Long stay discount", Decimal("-5")),
        ("other", "Parking", Decimal("8")),
        ("accommodation", "Extra guest", Decimal("20")),
    ]
    # 150 + 10 - 5 + 20 charged separately, plus the parking nothing listed holds.
    assert sum(line.amount for line in lines) == Decimal("183")


def test_smoobu_a_wrong_request_reported_as_500_is_not_retried(router) -> None:
    """The reference uses a 500 for validation errors; trying again cannot help."""
    h = SmoobuHarness()
    route = router.get(f"{SMOOBU}/api/rates").mock(return_value=httpx.Response(500, json={
        "status": 500, "title": "Internal Server Error",
        "detail": "Apartment not found for this user"}))
    with pytest.raises(BackendError, match="Apartment not found for this user"):
        h.backend().get_calendar(date(2027, 1, 1), date(2027, 1, 7))
    assert route.call_count == 1 and h.sleeps == []


def test_smoobu_setup_hint_names_the_menu_of_the_reference(router) -> None:
    h = SmoobuHarness()
    h.secrets.data.clear()
    with pytest.raises(AuthError, match="Settings > Advanced > API Keys"):
        h.backend().list_units()

