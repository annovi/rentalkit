"""What is particular to Hostex: answers that are always HTTP 200 with the outcome in the
body, a calendar that belongs to a listing, conversations that the reservation names,
and identity pictures that come with the reservation. Synthetic data, HTTP mocked."""

from __future__ import annotations

import copy
import json
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
import respx

from rentalkit.backends.base import guest_total, invoice_from_listing
from rentalkit.backends.hostex import (
    DOCUMENTS_TEXT,
    TOKEN_HELP,
    WRITE_HELP,
    _reservation_code,
)
from rentalkit.config import HostexConfig
from rentalkit.errors import (
    AttachmentUnavailableError,
    AuthError,
    BackendError,
    ConfigError,
    NotSentError,
    RateLimitError,
    WriteError,
    own_words,
)
from rentalkit.models import InvoiceKind, PriceRange, Sender
from rentalkit.secrets import HOSTEX_TOKEN
from rentalkit.services import documents
from rentalkit.services.documents import Vault
from tests.fakes import PNG, make_reservation

from .harness import HostexHarness, envelope, fixture

BASE = HostexHarness.base
START, END = date(2027, 1, 1), date(2027, 12, 31)
PICTURE = "https://files.example.invalid/synthetic/guide-1.png"
JAN = [PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 3), price=Decimal("160"),
                  min_stay=2)]


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture
def h() -> HostexHarness:
    return HostexHarness()


def stay(**changes) -> dict:
    row = copy.deepcopy(fixture("hostex", "reservation.json")["data"]["reservations"][0])
    row.update(changes)
    return row


def listed(router, *rows: dict) -> respx.Route:
    return router.get(f"{BASE}/reservations").mock(
        return_value=envelope({"reservations": list(rows)}))


# ------------------------------------------------------------- the outcome in the body


def test_a_token_hostex_does_not_know_is_rejected_in_its_words(h, router) -> None:
    router.get(f"{BASE}/properties").mock(
        return_value=envelope(code=401, msg="Invalid access token"))
    with pytest.raises(AuthError) as rejected:
        h.backend().list_units()
    assert str(rejected.value) == (
        "hostex rejected the credentials (HTTP 401) on GET /properties (Invalid access "
        "token). Store new ones with `rentalkit auth setup`.")
    assert "Invalid access token" not in own_words(rejected.value)


def test_a_token_that_may_only_read_is_told_which_switch_to_turn(h, router) -> None:
    h.price_write(router)
    router.post(f"{BASE}/listings/prices").mock(
        return_value=envelope(code=401, msg="Not authorized for this action"))
    with pytest.raises(AuthError) as refused:
        h.backend().set_prices(JAN)
    text = str(refused.value)
    assert text == (
        "hostex accepts the credentials but does not let them do this (HTTP 403 on POST "
        "/listings/prices (Not authorized for this action)). " + WRITE_HELP)
    assert "rejected" not in text and "auth setup" not in text
    assert own_words(refused.value).endswith(WRITE_HELP)
    assert "Not authorized" not in own_words(refused.value)


def test_a_login_hostex_rejects_keeps_no_token_and_names_the_remedy_once(h, router) -> None:
    h.auth(router, accepted=False)
    with pytest.raises(AuthError) as rejected:
        h.backend().login({"token": "  wrong  "})
    assert str(rejected.value) == (
        "hostex rejected the credentials (HTTP 401) on GET /properties (Invalid access "
        "token). " + TOKEN_HELP)
    assert str(rejected.value).count("rentalkit auth setup") == 1
    assert h.secrets.get(HOSTEX_TOKEN) is None


def test_a_login_that_is_accepted_stores_the_token_without_spaces(h, router) -> None:
    route = h.auth(router)
    h.backend().login({"token": "  fresh-token \n"})
    assert h.secrets.get(HOSTEX_TOKEN) == "fresh-token"
    assert route.calls.last.request.headers["Hostex-Access-Token"] == "fresh-token"
    status = h.backend().check_auth()
    assert status.ok and status.detail == "token accepted (1 property)"


def test_an_account_problem_is_an_error_with_the_platforms_words_and_is_not_retried(
        h, router) -> None:
    route = router.get(f"{BASE}/reservations").mock(
        return_value=envelope(code=420, msg="Subscription expired"))
    with pytest.raises(BackendError) as failed:
        h.backend().list_reservations(START, END)
    assert str(failed.value) == (
        "hostex API error: HTTP 420 on GET /reservations (Subscription expired)")
    assert route.call_count == 1 and h.sleeps == []


def test_a_rate_limit_said_in_the_body_is_waited_for(h, router) -> None:
    limited = httpx.Response(200, headers={"Retry-After": "9"}, json={
        "request_id": "RTSYNTHETIC0002", "error_code": 429, "error_msg": "Too Many Attempts."})
    router.get(f"{BASE}/reservations").mock(
        side_effect=[limited, *h.reservation_pages()])
    assert len(h.backend().list_reservations(START, END)) == 3
    assert h.sleeps == [9.0]

    router.get(f"{BASE}/reservations").mock(return_value=limited)
    with pytest.raises(RateLimitError, match="hostex"):
        h.backend().list_reservations(START, END)


def test_a_fault_said_in_the_body_is_tried_again_for_a_reading_only(h, router) -> None:
    broken = envelope(code=500, msg="Server Error")
    router.get(f"{BASE}/reservations").mock(side_effect=[broken, *h.reservation_pages()])
    assert len(h.backend().list_reservations(START, END)) == 3

    h.price_write(router)
    write = router.post(f"{BASE}/listings/prices").mock(return_value=broken)
    with pytest.raises(WriteError, match=r"HTTP 500 on POST /listings/prices \(Server Error\)"):
        h.backend().set_prices(JAN)
    assert write.call_count == 1, "a write is never repeated by the client"


def test_a_code_that_is_no_http_status_still_counts_as_a_refusal(h, router) -> None:
    router.get(f"{BASE}/reservations").mock(return_value=envelope(code=10042, msg="Nope"))
    with pytest.raises(BackendError, match=r"HTTP 400 on GET /reservations \(Nope\)"):
        h.backend().list_reservations(START, END)


# ----------------------------------------------------------------------- reservations


def test_the_listing_asks_for_the_stays_that_touch_the_window_of_the_property(
        h, router) -> None:
    route = h.reservations(router)
    h.backend().list_reservations(START, END)
    first, second = (dict(call.request.url.params) for call in route.calls)
    assert first == {"order_by": "check_in_date", "property_id": "4004", "offset": "0",
                     "limit": "2"}
    assert second["offset"] == "2"


def test_reservations_read_paired_checkout_ranges_and_deduplicate_overlapping_stays(
        h, router) -> None:
    start, end = date(2026, 5, 1), date(2026, 12, 31)
    today = date(2026, 12, 2)
    early = stay(stay_code="historical", check_in_date="2026-04-20", check_out_date="2026-05-01")
    recent = stay(stay_code="recent", check_in_date="2026-11-15", check_out_date="2026-11-16")
    upcoming = stay(stay_code="straddling", check_in_date="2026-12-31", check_out_date="2027-01-03")
    outside = stay(stay_code="outside", check_in_date="2027-01-01", check_out_date="2027-01-03")
    route = router.get(f"{BASE}/reservations").mock(side_effect=[
        envelope({"reservations": [upcoming, recent, outside]}),
        envelope({"reservations": [early]}),
        envelope({"reservations": [recent]}),
    ])
    backend = h.backend(today=lambda: today)
    backend.page_size = 100

    assert [r.backend_id for r in backend.list_reservations(start, end)] == [
        "straddling", "recent", "historical",
    ]
    default, first, second = [call.request.url.params for call in route.calls]
    assert "start_check_out_date" not in default and "end_check_in_date" not in default
    assert first["start_check_out_date"] == start.isoformat()
    assert first["end_check_out_date"] == (start + timedelta(days=179)).isoformat()
    assert second["start_check_out_date"] == (start + timedelta(days=180)).isoformat()
    assert second["end_check_out_date"] == (today - timedelta(days=1)).isoformat()
    assert all(call.request.url.params["property_id"] == "4004" for call in route.calls)


def test_states_guests_and_a_reservation_without_a_channel_code(h, router) -> None:
    waiting = stay(stay_code="0-7700005-synth5", reservation_code="0-7700005-synth5",
                   channel_id="", channel_type="hostex_direct", status="wait_pay",
                   number_of_adults=None, number_of_guests=3, number_of_children=1,
                   number_of_infants=None, guests=[], guest_name="Dora Madeup")
    denied = stay(stay_code="0-7700006-synth6", channel_id="HMSYNTH006", status="denied")
    listed(router, waiting, denied)
    backend = h.backend()
    backend.page_size = 100
    found = {r.backend_id: r for r in backend.list_reservations(START, END)}
    direct = found["0-7700005-synth5"]
    assert direct.status.value == "request" and direct.key == "hostex:0-7700005-synth5"
    assert (direct.adults, direct.children, direct.infants) == (2, 1, None)
    assert direct.guest_country is None and direct.channel == "hostex_direct"
    assert found["0-7700006-synth6"].status.value == "cancelled"


def test_a_stay_of_a_reservation_with_several_is_asked_for_by_the_reservations_code(
        h, router) -> None:
    assert _reservation_code("0-7700009_2-synth9") == "0-7700009-synth9"
    assert _reservation_code("0-7700001-synth1") == "0-7700001-synth1"
    first = stay(stay_code="0-7700009_1-synth9", reservation_code="0-7700009-synth9")
    second = stay(stay_code="0-7700009_2-synth9", reservation_code="0-7700009-synth9",
                  rates={"details": [{"type": "ACCOMMODATION", "currency": "EUR",
                                      "amount": 300}]})
    route = listed(router, first, second)
    lines = h.backend().get_invoice("0-7700009_2-synth9")
    assert route.calls.last.request.url.params["reservation_code"] == "0-7700009-synth9"
    assert [(line.kind, line.amount) for line in lines] == [
        (InvoiceKind.accommodation, Decimal("300"))]

    listed(router)
    with pytest.raises(BackendError, match="lists no reservation with the code 0-1-none"):
        h.backend().get_invoice("0-1-none")


# ----------------------------------------------------------------------------- money


def test_the_commission_is_taken_off_so_that_the_lines_add_up_to_what_is_left(
        h, router) -> None:
    h.invoice(router)
    backend = h.backend()
    asked = backend.get_invoice(h.r1_id)
    assert [(line.kind.value, line.description, line.amount) for line in asked] == [
        ("accommodation", "Payout", Decimal("500")),
        ("cleaning", "Cleaning fee", Decimal("120")),
        ("host_fee", "Commission", Decimal("-18.6")),
    ]
    assert sum(line.amount for line in asked) == Decimal("601.4")

    h.reservations(router)
    booked = next(r for r in backend.list_reservations(START, END) if r.backend_id == h.r1_id)
    assert invoice_from_listing(backend, booked) == asked, "the same lines, with no request"
    assert guest_total(backend, booked) is None, "Hostex does not say what the guest paid"


def test_a_channel_that_gives_no_details_gives_the_rate_and_the_commission(h, router) -> None:
    bare = stay(rates={"rate": {"currency": "EUR", "amount": 400},
                       "commission": {"currency": "EUR", "amount": 60}, "details": []})
    listed(router, bare)
    lines = h.backend().get_invoice(h.r1_id)
    assert [(line.kind.value, line.amount) for line in lines] == [
        ("accommodation", Decimal("400")), ("host_fee", Decimal("-60"))]
    assert "no details" in lines[0].description

    listed(router, stay(rates=None))
    assert h.backend().get_invoice(h.r1_id) == []


def test_other_rate_types_keep_their_sign_and_are_filed_by_their_kind(h, router) -> None:
    details = [
        {"type": "ACCOMMODATION", "currency": "EUR", "amount": 500},
        {"type": "OUT_NUMBER_FEE", "description": "Extra guest fee", "currency": "EUR",
         "amount": 40},
        {"type": "TAXES", "description": "Tax fee", "currency": "EUR", "amount": 12.5},
        {"type": "CANCELLATION_REFUND_FROM_HOST", "currency": "EUR", "amount": -50},
        {"type": "HOST_SERVICE_FEE", "currency": "EUR", "amount": -15.5},
        {"type": "SOMETHING_NEW", "currency": "EUR", "amount": 3},
        {"type": "PET_FEE", "currency": "EUR", "amount": None},
    ]
    listed(router, stay(rates={"details": details}))
    lines = h.backend().get_invoice(h.r1_id)
    assert [(line.kind.value, line.amount) for line in lines] == [
        ("accommodation", Decimal("500")), ("accommodation", Decimal("40")),
        ("tax", Decimal("12.5")), ("other", Decimal("-50")), ("host_fee", Decimal("-15.5")),
        ("other", Decimal("3"))]
    assert lines[0].description == "ACCOMMODATION"


# -------------------------------------------------------------------------- calendar


def test_the_calendar_is_the_one_of_the_listing_on_the_configured_channel(h, router) -> None:
    route = h.calendar(router)
    h.backend().get_calendar(date(2027, 1, 1), date(2027, 1, 7))
    assert json.loads(route.calls.last.request.content) == {
        "start_date": "2027-01-01", "end_date": "2027-01-07",
        "listings": [{"channel_type": "airbnb", "listing_id": "900100"}]}

    other = h.backend(config=HostexConfig(property_id=4004, channel="Booking.com"))
    other.get_calendar(date(2027, 1, 1), date(2027, 1, 7))
    assert json.loads(route.calls.last.request.content)["listings"] == [
        {"channel_type": "booking.com", "listing_id": "55-66"}]


def test_a_listing_named_in_the_config_is_not_looked_up(h, router) -> None:
    properties = h.units(router)
    route = router.post(f"{BASE}/listings/calendar").mock(
        return_value=envelope({"listings": []}))
    backend = h.backend(config=HostexConfig(channel="vrbo", listing_id="V-77"))
    assert backend.get_calendar(date(2027, 1, 1), date(2027, 1, 7)) == []
    assert properties.call_count == 0
    assert json.loads(route.calls.last.request.content)["listings"] == [
        {"channel_type": "vrbo", "listing_id": "V-77"}]


def test_what_is_wrong_with_the_listing_is_said_before_anything_is_asked_or_written(
        h, router) -> None:
    h.units(router)
    write = router.post(f"{BASE}/listings/prices").mock(return_value=envelope())
    with pytest.raises(ConfigError, match="property_id is not set"):
        h.backend(config=HostexConfig()).set_prices(JAN)
    with pytest.raises(ConfigError) as missing:
        h.backend(config=HostexConfig(property_id=4004, channel="vrbo")).set_prices(JAN)
    assert str(missing.value) == (
        "the property 4004 has no listing on vrbo in Hostex (it has: airbnb, booking.com). "
        "Name the channel whose calendar is to be read and written as `channel` under "
        "[hostex] in the config file.")
    with pytest.raises(ConfigError, match="lists no property with the id 5005"):
        h.backend(config=HostexConfig(property_id=5005)).set_prices(JAN)

    twice = copy.deepcopy(fixture("hostex", "properties.json"))
    twice["data"]["properties"][0]["channels"].append(
        {"channel_type": "airbnb", "listing_id": "900200"})
    router.get(f"{BASE}/properties").mock(return_value=httpx.Response(200, json=twice))
    with pytest.raises(ConfigError, match=r"has 2 listings on airbnb .*900100, 900200.*"
                                          r"`listing_id`"):
        h.backend().set_prices(JAN)
    assert write.call_count == 0


def test_a_calendar_reading_that_gets_no_answer_is_not_called_a_write(h, router) -> None:
    h.units(router)
    router.post(f"{BASE}/listings/calendar").mock(side_effect=httpx.ReadTimeout("no answer"))
    with pytest.raises(BackendError) as failed:
        h.backend().get_calendar(date(2027, 1, 1), date(2027, 1, 7))
    assert not isinstance(failed.value, WriteError)
    assert str(failed.value) == "hostex did not answer the reading of the calendar (ReadTimeout)"


# ---------------------------------------------------------------------------- prices


def test_prices_go_as_ranges_and_the_minimum_stay_in_a_second_request(h, router) -> None:
    prices = h.price_write(router)
    rules = router.post(f"{BASE}/listings/restrictions").mock(return_value=envelope())
    h.backend().set_prices([
        *JAN, PriceRange(start=date(2027, 2, 1), end=date(2027, 2, 28), price=Decimal("190"))])
    assert json.loads(prices.calls.last.request.content) == {
        "channel_type": "airbnb", "listing_id": "900100", "prices": [
            {"start_date": "2027-01-01", "end_date": "2027-01-03", "price": 160},
            {"start_date": "2027-02-01", "end_date": "2027-02-28", "price": 190}]}
    assert json.loads(rules.calls.last.request.content) == {
        "channel_type": "airbnb", "listing_id": "900100", "restrictions": [
            {"start_date": "2027-01-01", "end_date": "2027-01-03", "min_stay_on_arrival": 2}]}

    h.backend().set_prices([PriceRange(start=date(2027, 3, 1), end=date(2027, 3, 2),
                                       price=Decimal("150"))])
    assert (prices.call_count, rules.call_count) == (2, 1), "no minimum stay, no second request"


def test_a_price_hostex_cannot_take_is_refused_before_anything_is_sent(h, router) -> None:
    prices = h.price_write(router)
    backend = h.backend()
    with pytest.raises(NotSentError, match=r"165\.50 cannot be written: Hostex takes whole"):
        backend.set_prices([PriceRange(start=date(2027, 1, 1), end=date(2027, 1, 1),
                                       price=Decimal("165.50"))])
    with pytest.raises(NotSentError, match=r"up to 1095 days ahead \(until 2029-12-01\)"):
        backend.set_prices([PriceRange(start=date(2029, 11, 30), end=date(2029, 12, 2),
                                       price=Decimal("150"))])
    assert prices.call_count == 0
    caps = backend.capabilities()
    assert (caps.price_horizon_days, caps.write_settle_seconds) == (1095, 60)


def test_a_minimum_stay_that_is_refused_says_that_the_prices_were_taken(h, router) -> None:
    h.price_write(router)
    router.post(f"{BASE}/listings/restrictions").mock(
        return_value=envelope(code=422, msg="The min stay is not valid."))
    with pytest.raises(WriteError) as partly:
        h.backend().set_prices(JAN)
    assert str(partly.value) == (
        "hostex API error: HTTP 422 on POST /listings/restrictions (The min stay is not "
        "valid.). The prices had been taken before that; the minimum stay was not")
    assert not isinstance(partly.value, NotSentError)


# -------------------------------------------------------------------------- messages


def message(number: int, role: str, text: str, at: str, **more) -> dict:
    return {"id": f"msg-synth-{number}", "sender_role": role, "sender_name": None,
            "sources": [], "display_type": "Text", "content": text, "attachment": None,
            "created_at": at, **more}


def conversation(router, *messages: dict) -> respx.Route:
    return router.get(f"{BASE}/conversations/{HostexHarness.conversation}").mock(
        return_value=envelope({"id": HostexHarness.conversation, "messages": list(messages)}))


def test_the_conversation_of_a_listed_reservation_costs_no_lookup(h, router) -> None:
    read = h.messages(router)
    h.reservations(router)  # the listing, in place of the answer about one reservation
    backend = h.backend()
    backend.list_reservations(START, END)
    asked = len(router.calls)
    assert len(backend.list_messages(h.r1_id)) == 3
    assert len(router.calls) == asked + 1 and read.call_count == 1


def test_who_wrote_a_message(h, router) -> None:
    h.one_reservation(router)
    conversation(
        router,
        message(4, "host", "Late answer", "2027-03-02T09:00:00+00:00"),
        message(1, "guest", "", "2027-03-01T08:00:00+00:00", display_type="RequestToBook"),
        message(2, "guest", "Is there parking?", "2027-03-01T08:01:00+00:00",
                display_type="RequestToBook"),
        message(3, "host", "Yes, in front of the house.", "2027-03-01T08:02:00+00:00",
                sender_name="HostGPT"),
        message(5, "host", "The key is in the box.", "2027-03-02T09:05:00+00:00",
                sources=[{"type": "checkin_guide", "docs": []}]),
        message(6, "", "Reservation confirmed", "2027-03-02T09:06:00+00:00"),
    )
    thread = h.backend().list_messages(h.r1_id)
    assert [(m.id[-1], m.sender) for m in thread] == [
        ("1", Sender.system),      # a card with nothing written in it
        ("2", Sender.guest),       # what the guest wrote with the request
        ("3", Sender.automatic),   # HostGPT
        ("4", Sender.host),
        ("5", Sender.automatic),   # an answer that cites its sources
        ("6", Sender.system),
    ], "and in the order they were written"


def test_a_file_in_a_message_is_found_whatever_its_field_is_called(h, router) -> None:
    h.one_reservation(router)
    conversation(
        router,
        message(1, "guest", "", "2027-03-01T08:00:00+00:00", display_type="FileAttachment",
                attachment={"file_name": "id.jpg", "mime_type": "image/jpeg",
                            "fullback_url": "https://files.example.invalid/a.jpg"}),
        message(2, "guest", "", "2027-03-01T08:01:00+00:00", display_type="FileAttachment",
                attachment={"width": 800, "picture": "https://files.example.invalid/b.jpg"}),
        message(3, "guest", "Two", "2027-03-01T08:02:00+00:00",
                attachment=[{"url": "https://files.example.invalid/c.jpg"},
                            "https://files.example.invalid/d.jpg", {"note": "no link"}, 7]),
        message(4, "guest", "None", "2027-03-01T08:03:00+00:00",
                attachment={"url": "javascript:alert(1)"}),
    )
    one, two, three, four = h.backend().list_messages(h.r1_id)
    assert [(a.name, a.mime_type, a.url) for a in one.attachments] == [
        ("id.jpg", "image/jpeg", "https://files.example.invalid/a.jpg")]
    assert one.sender is Sender.guest
    assert [a.url for a in two.attachments] == ["https://files.example.invalid/b.jpg"]
    assert [(a.index, a.url) for a in three.attachments] == [
        (0, "https://files.example.invalid/c.jpg"), (1, "https://files.example.invalid/d.jpg")]
    assert four.attachments == []


def test_a_reply_goes_to_the_conversation_and_a_booking_without_one_gets_none(
        h, router) -> None:
    listed(router, stay(conversation_id=None))
    sent = router.post(url__startswith=f"{BASE}/conversations/").mock(return_value=envelope())
    backend = h.backend()
    with pytest.raises(NotSentError, match="names no conversation for the reservation"):
        backend.send_message(h.r1_id, "See you soon")
    assert sent.call_count == 0
    assert backend.list_messages(h.r1_id) == []

    h.one_reservation(router)
    sent.mock(return_value=envelope(code=429, msg="Too many requests. Try again in 60 "
                                                  "seconds."))
    with pytest.raises(RateLimitError):
        h.backend().send_message(h.r1_id, "See you soon")
    assert json.loads(sent.calls.last.request.content) == {"message": "See you soon"}


# ------------------------------------------------------------------ identity pictures


def with_pictures() -> dict:
    return stay(
        checkin_guide_images=[
            {"id": 12, "client_id": 101, "url": "https://files.example.invalid/synthetic/12.png"},
            {"id": 7, "client_id": None, "url": PICTURE},
            {"id": 30, "client_id": None, "url": None},
        ],
        guests=[{"id": 101, "name": "Ada Example", "country": "DE", "is_booker": True,
                 "id_images": [
                     {"id": 12, "url": "https://files.example.invalid/synthetic/12.png"},
                     {"id": 40, "url": "https://files.example.invalid/synthetic/40.png"}]}],
    )


def test_the_identity_pictures_of_a_reservation_are_one_entry_of_its_conversation(
        h, router) -> None:
    listed(router, with_pictures())
    conversation(router, message(1, "guest", "Hello", "2027-03-01T08:00:00+00:00"))
    thread = h.backend().list_messages(h.r1_id)
    assert [m.sender for m in thread] == [Sender.guest, Sender.system]
    entry = thread[-1]
    assert entry.id == f"checkin-guide:{h.r1_id}" and entry.body == DOCUMENTS_TEXT
    assert [(a.index, a.name, a.url) for a in entry.attachments] == [
        (0, "document-7", PICTURE),
        (1, "document-12", "https://files.example.invalid/synthetic/12.png"),
        (2, "document-40", "https://files.example.invalid/synthetic/40.png"),
    ], "each picture once, in the order of the ids"
    assert "url" not in json.dumps(entry.raw), "no link is kept with the entry itself"

    listed(router, with_pictures() | {"conversation_id": None})
    alone = h.backend().list_messages(h.r1_id)
    assert [m.id for m in alone] == [f"checkin-guide:{h.r1_id}"]


def test_an_identity_picture_is_downloaded_and_filed_without_the_token(
        h, router, store, tmp_path, secrets) -> None:
    listed(router, with_pictures() | {
        "checkin_guide_images": [{"id": 7, "client_id": None, "url": PICTURE}], "guests": []})
    conversation(router)
    file = router.get(PICTURE).mock(return_value=httpx.Response(200, content=PNG))
    booked = make_reservation(h.r1_id, "HMSYNTH001", backend="hostex")
    store.upsert_reservations([booked])
    backend = h.backend()
    store.upsert_messages(booked, backend.list_messages(h.r1_id), attachments=True)
    result = documents.sync_documents(backend, store, Vault(tmp_path / "docs", secrets))
    assert result.stored == 1 and result.failed == []
    (row,) = store.thread_attachments("HMSYNTH001")
    assert row.status == "stored"
    headers = {name.lower() for name in file.calls.last.request.headers}
    assert "hostex-access-token" not in headers and "authorization" not in headers


def test_a_link_that_has_expired_is_asked_for_again_at_the_next_reading(h, router) -> None:
    lookup = listed(router, with_pictures())
    conversation(router)
    router.get(PICTURE).mock(return_value=httpx.Response(403))
    backend = h.backend()
    entry = backend.list_messages(h.r1_id)[-1]
    backend.list_messages(h.r1_id)
    assert lookup.call_count == 1, "the reservation is remembered"
    with pytest.raises(AttachmentUnavailableError, match="HTTP 403: it has expired"):
        backend.fetch_attachment(entry.attachments[0])
    backend.list_messages(h.r1_id)
    assert lookup.call_count == 2, "and asked for again once a link was refused"
