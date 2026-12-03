"""The rows of a list of stays (what is on file for each, and where its buttons lead),
the head the two pages of one stay share, and the small calendar of the overview."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from rentalkit.config import Config
from rentalkit.models import Attachment, Message, ReservationStatus, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import guests as guest_service
from rentalkit.services import idscan, reservations
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import PNG, FakeBackend, make_reservation
from tests.unit.test_web import ADA, PASSWORD, synced

KEY = "HMSYNTH001"
QUIET = "HMSYNTH002"


@pytest.fixture
def web(tmp_path, monkeypatch):
    """One confirmed stay of three guests that arrives in ten days, with one guest
    message that carries a picture and is not answered."""
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = FakeBackend()
    arrival = config.today() + timedelta(days=10)
    backend.reservations = [
        make_reservation("1", KEY, arrival=arrival, departure=arrival + timedelta(days=4),
                         adults=2, children=1)
    ]
    backend.threads["1"] = [
        Message(backend="fake", id="m1", reservation_id="1", sender=Sender.guest,
                sent_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC), body="Here is my ID",
                read=False,
                attachments=[Attachment(backend="fake", message_id="m1", inline_data=PNG)]),
    ]
    state = WebState(config, secrets, backend)
    client = TestClient(create_app(state), follow_redirects=False)
    return client, state, backend, arrival


def button(page: str, href: str) -> str:
    """The whole link of a row button, by where it leads."""
    match = re.search(rf'<a class="btn [^"]*" href="{re.escape(href)}".*?</a>', page, re.S)
    assert match, f"no button to {href}"
    return match.group(0)


def number(link: str) -> str:
    match = re.search(r'<span class="count[^"]*"[^>]*>([^<]*)</span>', link)
    assert match, f"no number in {link}"
    return match.group(1)


def with_a_quiet_stay(web) -> None:
    """A second stay with nothing on file: no message, no document, no guest."""
    _, _, backend, arrival = web
    backend.reservations.append(
        make_reservation("2", QUIET, arrival=arrival + timedelta(days=7),
                         departure=arrival + timedelta(days=9), name="Bea Example"))


# ------------------------------------------------------------------ the counts


def test_what_is_on_file_is_counted_for_every_stay_of_a_list(web) -> None:
    with_a_quiet_stay(web)
    _, state, _, _, _ = synced(web)
    store = state.open_store()
    guest_service.save_guest(store, state.vault, KEY, ADA)
    rows = store.reservations()
    counts = reservations.stay_counts(store, rows, "fake")
    assert set(counts) == {KEY, QUIET}
    # One guest message, not answered; the picture it carried; one guest of three.
    assert counts[KEY] == reservations.StayCounts(messages=1, unread=1, documents=1, registered=1)
    # A stay with nothing has zeros, not a missing entry.
    assert counts[QUIET] == reservations.StayCounts()
    assert store.threads([KEY, QUIET], "fake")[QUIET] == []
    assert store.document_counts([QUIET, "HMNOSUCH"]) == {QUIET: 0, "HMNOSUCH": 0}
    assert store.guest_counts([]) == {} and reservations.stay_counts(store, []) == {}
    # The numbers are those the pages of the stay show.
    assert len(store.thread(KEY, "fake")) == counts[KEY].messages
    assert len(store.documents(KEY)) == counts[KEY].documents
    assert len(store.guests(KEY)) == counts[KEY].registered


def test_unread_is_counted_as_the_inbox_counts_it() -> None:
    store = Store(":memory:")
    stay = make_reservation("1", KEY)
    store.upsert_reservations([stay])
    asked = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    said = [
        Message(backend="fake", id="m1", reservation_id="1", sender=Sender.guest,
                sent_at=asked, body="Is there parking?"),
        Message(backend="fake", id="m2", reservation_id="1", sender=Sender.host,
                sent_at=asked + timedelta(hours=1), body="Yes, in the courtyard."),
        Message(backend="fake", id="m3", reservation_id="1", sender=Sender.guest,
                sent_at=asked + timedelta(hours=2), body="And a second key?"),
        Message(backend="fake", id="m4", reservation_id="1", sender=Sender.guest,
                sent_at=asked + timedelta(hours=3), body="One more thing."),
    ]
    store.upsert_messages(stay, said)
    counts = reservations.stay_counts(store, [stay], "fake")[KEY]
    assert (counts.messages, counts.unread) == (4, 2), "what came after the last answer"
    store.mark_local_read(KEY)
    assert reservations.stay_counts(store, [stay], "fake")[KEY].unread == 0


def queries(store: Store, stays) -> list[str]:
    seen: list[str] = []
    store._db.set_trace_callback(seen.append)
    try:
        reservations.stay_counts(store, stays, "fake")
    finally:
        store._db.set_trace_callback(None)
    return [sql for sql in seen if sql.lstrip().upper().startswith("SELECT")]


def test_the_counts_take_the_same_queries_for_one_stay_and_for_many() -> None:
    store = Store(":memory:")
    many = [make_reservation(str(i), f"HMSYNTH{i:03d}") for i in range(1, 61)]
    store.upsert_reservations(many)
    for stay in many[:20]:
        store.upsert_messages(stay, [Message(
            backend="fake", id=f"m{stay.backend_id}", reservation_id=stay.backend_id,
            sender=Sender.guest, sent_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC), body="Hello")])
    one, sixty = queries(store, many[:1]), queries(store, many)
    assert len(one) == len(sixty) == 3, "one query each for messages, documents and guests"
    counts = reservations.stay_counts(store, many, "fake")
    assert len(counts) == 60
    assert sum(c.messages for c in counts.values()) == 20


def test_the_list_page_asks_the_store_no_more_for_many_rows(web, monkeypatch) -> None:
    client, state, backend, arrival, csrf = synced(web)
    seen: list[str] = []
    opened = state.open_store

    def traced() -> Store:
        store = opened()
        store._db.set_trace_callback(seen.append)
        return store

    monkeypatch.setattr(state, "open_store", traced)

    def selects(page: str) -> int:
        seen.clear()
        assert client.get(page).status_code == 200
        return sum(1 for sql in seen if sql.lstrip().upper().startswith("SELECT"))

    few = {page: selects(page) for page in ("/reservations", "/")}
    backend.reservations += [
        make_reservation(str(i), f"HMSYNTH{i:03d}", arrival=arrival + timedelta(days=i),
                         departure=arrival + timedelta(days=i + 1), name=f"Guest {i}")
        for i in range(2, 30)
    ]
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    listed = client.get("/reservations").text
    assert listed.count('<span class="places">') == 29
    assert selects("/reservations") == few["/reservations"]
    # The overview shows five arrivals at most, whatever is in the store.
    assert selects("/") == few["/"]


# ------------------------------------------------------------------ the buttons


def test_a_row_has_three_buttons_with_what_is_on_file(web) -> None:
    with_a_quiet_stay(web)
    client, state, _, _, csrf = synced(web)
    page = client.get("/reservations").text
    assert page.count('<span class="places">') == 2

    messages = button(page, f"/messages/{KEY}")
    assert ">Messages<" in messages and number(messages) == "1"
    assert 'class="btn messages unread"' in messages, "a guest message waits"
    assert "(1 unread)" in messages
    documents = button(page, f"/guests/{KEY}#documents")
    assert ">Documents<" in documents and number(documents) == "1"
    guests = button(page, f"/guests/{KEY}")
    assert ">Guests<" in guests and number(guests) == "0/3", "registered of booked"

    # A stay with nothing on file keeps its buttons and shows 0.
    nothing = [button(page, f"/messages/{QUIET}"), button(page, f"/guests/{QUIET}#documents"),
               button(page, f"/guests/{QUIET}")]
    assert [number(link) for link in nothing] == ["0", "0", "0/2"]
    assert all(" none" in link.split(">")[0] for link in nothing)
    assert "unread" not in nothing[0]

    # The numbers follow what is done: a guest is typed in, the message is read.
    guest_service.save_guest(state.open_store(), state.vault, KEY, ADA)
    assert client.post(f"/messages/{KEY}/read", data={"csrf": csrf}).status_code == 303
    page = client.get("/reservations").text
    assert number(button(page, f"/guests/{KEY}")) == "1/3"
    messages = button(page, f"/messages/{KEY}")
    assert number(messages) == "1" and "unread" not in messages


def test_the_buttons_lead_where_they_say(web) -> None:
    client, _, _, _, _ = synced(web)
    assert client.get(f"/messages/{KEY}").status_code == 200
    guest_page = client.get(f"/guests/{KEY}")
    assert guest_page.status_code == 200
    # The Documents button jumps to the panel of the documents on the guest page.
    panel = re.search(r'<div class="panel" id="documents">\s*<h2>([^<]*)</h2>', guest_page.text)
    assert panel and panel.group(1) == "Documents"
    assert guest_page.text.count('id="documents"') == 1


def test_the_next_arrivals_of_the_overview_have_the_same_buttons(web) -> None:
    with_a_quiet_stay(web)
    client, _, _, _, _ = synced(web)
    page = client.get("/").text
    assert page.count('<span class="places">') == 2
    assert number(button(page, f"/messages/{KEY}")) == "1"
    assert 'class="btn messages unread"' in button(page, f"/messages/{KEY}")
    assert number(button(page, f"/guests/{KEY}#documents")) == "1"
    assert number(button(page, f"/guests/{KEY}")) == "0/3"
    quiet = (f"/messages/{QUIET}", f"/guests/{QUIET}#documents", f"/guests/{QUIET}")
    assert [number(button(page, href)) for href in quiet] == ["0", "0", "0/2"]
    # The register column says the same as the Guests button, in words.
    assert f'<a href="/guests/{KEY}">0 of 3</a>' in page


# ---------------------------------------------------- the head of the two pages


def head(page: str) -> str:
    match = re.search(r'<header class="stay">.*?</header>', page, re.S)
    assert match, "no head of the stay on the page"
    return match.group(0)


def tabs(page: str) -> dict[str, str]:
    """The tabs of the head: the words of each, and the attributes of its link."""
    found = re.findall(r"<a([^>]*)>(Messages|Guests and documents)[ <]", head(page))
    return {words: attributes for attributes, words in found}


def test_both_pages_of_a_stay_have_the_same_head(web) -> None:
    client, _, _, arrival, _ = synced(web)
    conversation = client.get(f"/messages/{KEY}").text
    guests = client.get(f"/guests/{KEY}").text
    for page in (conversation, guests):
        top = " ".join(head(page).split())
        assert "<h1>Ada Example</h1>" in top
        assert f"{KEY} · {arrival} → {arrival + timedelta(days=4)} · 4 night(s) · 3 guest(s)" in top
        assert '<span class="badge confirmed">confirmed</span>' in top
        assert "total 620.00" in top
        assert page.count('<header class="stay">') == 1 and page.count("<h1>") == 1
        both = tabs(page)
        assert list(both) == ["Messages", "Guests and documents"]
        assert f'href="/messages/{KEY}"' in both["Messages"]
        assert f'href="/guests/{KEY}"' in both["Guests and documents"]
        # What is on file, as on the buttons of the stay's row in a list.
        assert '<span class="count unread" title="1 message(s), 1 unread">1</span>' in top
        assert ">0/3</span>" in top and 'title="1 document(s) stored">1</span>' in top
    # Each page marks its own tab, and only that one.
    assert 'class="on" aria-current="page"' in tabs(conversation)["Messages"]
    assert "aria-current" not in tabs(conversation)["Guests and documents"]
    assert 'class="on" aria-current="page"' in tabs(guests)["Guests and documents"]
    assert "aria-current" not in tabs(guests)["Messages"]
    # The lines that said the same before are gone; what only one page has stays.
    assert "guest register:" not in conversation
    assert "Guests of Ada Example" not in guests and "guest(s) booked" not in guests
    assert f"all arrivals of {arrival:%Y-%m}" in guests


def test_a_stay_without_a_name_is_headed_by_its_code(web) -> None:
    _, _, backend, arrival = web
    backend.reservations.append(
        make_reservation("7", "HMSYNTH007", arrival=arrival, departure=arrival + timedelta(days=1),
                         name="", status=ReservationStatus.request, price="80.00"))
    client, _, _, _, _ = synced(web)
    for page in (client.get("/messages/HMSYNTH007").text, client.get("/guests/HMSYNTH007").text):
        top = " ".join(head(page).split())
        assert "<h1>HMSYNTH007</h1>" in top and "1 night(s)" in top
        assert '<span class="badge request">request</span>' in top and "total 80.00" in top


# ------------------------------------------------------------ the weeks ahead

TODAY = date(2026, 12, 3)  # a Thursday
MONDAY = date(2026, 11, 30)


def calendar(*stays) -> dict[date, reservations.Night]:
    store = Store(":memory:")
    store.upsert_reservations(stays)
    weeks = reservations.occupancy(store, TODAY)
    assert len(weeks) == 6 and all(len(week) == 7 for week in weeks)
    assert all(week[0].day.weekday() == 0 for week in weeks), "Monday first"
    days = [night for week in weeks for night in week]
    assert [night.day for night in days] == [MONDAY + timedelta(days=i) for i in range(42)]
    return {night.day: night for night in days}


def test_the_calendar_is_six_weeks_from_the_monday_of_this_week() -> None:
    days = calendar()
    assert min(days) == MONDAY and max(days) == date(2027, 1, 10)
    assert [day for day, night in days.items() if night.today] == [TODAY]
    assert [day for day, night in days.items() if night.past] == [
        MONDAY, date(2026, 12, 1), date(2026, 12, 2)]
    assert not any(night.taken or night.arrival or night.departure for night in days.values())
    assert days[TODAY].about == "today, night free"


def test_a_confirmed_stay_takes_its_nights_and_marks_its_two_days() -> None:
    days = calendar(make_reservation("1", "HMSYNTH001", arrival=date(2026, 12, 9),
                                     departure=date(2026, 12, 13)))
    taken = [day for day, night in days.items() if night.taken]
    assert taken == [date(2026, 12, d) for d in (9, 10, 11, 12)], "the day it leaves is no night"
    assert [day for day, night in days.items() if night.arrival] == [date(2026, 12, 9)]
    assert [day for day, night in days.items() if night.departure] == [date(2026, 12, 13)]
    assert days[date(2026, 12, 9)].about == "arrival, night taken"
    assert days[date(2026, 12, 13)].about == "departure, night free"


def test_only_confirmed_stays_count() -> None:
    days = calendar(
        make_reservation("1", "HMSYNTH001", arrival=date(2026, 12, 9),
                         departure=date(2026, 12, 13), status=ReservationStatus.request),
        make_reservation("2", "HMSYNTH002", arrival=date(2026, 12, 15),
                         departure=date(2026, 12, 18), status=ReservationStatus.cancelled),
        make_reservation("3", None, arrival=date(2026, 12, 20), departure=date(2026, 12, 22),
                         status=ReservationStatus.blocked),
    )
    assert not any(night.taken or night.arrival or night.departure for night in days.values())


def test_a_stay_that_began_before_the_first_day_shown() -> None:
    days = calendar(
        make_reservation("1", "HMSYNTH001", arrival=date(2026, 11, 25),
                         departure=date(2026, 12, 2)),
        # Left before the first day shown: not in the calendar at all.
        make_reservation("2", "HMSYNTH002", arrival=date(2026, 11, 20),
                         departure=date(2026, 11, 25)),
    )
    assert [day for day, night in days.items() if night.taken] == [MONDAY, date(2026, 12, 1)]
    assert not any(night.arrival for night in days.values()), "it arrived before the first day"
    assert [day for day, night in days.items() if night.departure] == [date(2026, 12, 2)]

    gone = calendar(make_reservation("3", "HMSYNTH003", arrival=date(2026, 11, 20),
                                     departure=MONDAY))
    assert [day for day, night in gone.items() if night.departure] == [MONDAY]
    assert not any(night.taken for night in gone.values())


def test_a_stay_that_goes_on_after_the_last_day_shown_and_a_day_of_two_parties() -> None:
    days = calendar(
        make_reservation("1", "HMSYNTH001", arrival=date(2026, 12, 3), departure=date(2026, 12, 7)),
        make_reservation("2", "HMSYNTH002", arrival=date(2026, 12, 7), departure=date(2026, 12, 9)),
        make_reservation("3", "HMSYNTH003", arrival=date(2027, 1, 8), departure=date(2027, 1, 20)),
        # Arrives the day after the last one shown: not in the calendar at all.
        make_reservation("4", "HMSYNTH004", arrival=date(2027, 1, 21), departure=date(2027, 1, 25)),
    )
    turn = days[date(2026, 12, 7)]
    assert turn.departure and turn.arrival and turn.taken
    assert turn.about == "departure, arrival, night taken"
    assert days[TODAY].about == "today, arrival, night taken"
    assert [day for day, night in days.items() if night.taken and day.year == 2027] == [
        date(2027, 1, 8), date(2027, 1, 9), date(2027, 1, 10)]
    assert not any(night.departure for day, night in days.items() if day.year == 2027)


def marks(page: str, day: date) -> set[str]:
    """The classes of one day of the calendar on the overview."""
    match = re.search(
        rf'<span class="day([^"]*)" title="[^"]*"><time datetime="{day}">{day.day}</time>', page)
    assert match, f"{day} is not in the calendar"
    return set(match.group(1).split())


def test_the_overview_shows_the_calendar(web) -> None:
    client, state, backend, arrival = web
    today = state.config.today()
    monday = today - timedelta(days=today.weekday())
    # A second stay that began before this week and leaves today.
    backend.reservations.append(
        make_reservation("2", QUIET, arrival=monday - timedelta(days=3), departure=today,
                         name="Bea Example"))
    synced(web)
    page = client.get("/").text
    assert "<h2>Next six weeks</h2>" in page
    assert page.count('<div class="week">') == 6 and page.count('<span class="day') == 42
    names = re.search(r'<div class="week names"[^>]*>(.*?)</div>', page)
    assert names and re.findall(r"<span>(\w+)</span>", names.group(1)) == [
        "Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
    first = re.search(r'<time datetime="([^"]+)">', page)
    assert first and first.group(1) == str(monday), "the first day shown is the Monday of this week"

    assert marks(page, arrival) == {"night", "arrival"}
    for night in range(1, 4):
        assert marks(page, arrival + timedelta(days=night)) == {"night"}
    assert marks(page, arrival + timedelta(days=4)) == {"departure"}
    assert marks(page, arrival + timedelta(days=5)) == set()
    # Today: the other stay leaves; the days of this week before it were its nights.
    assert marks(page, today) == {"departure", "today"}
    day = monday
    while day < today:
        assert marks(page, day) == {"night", "gone"}
        day += timedelta(days=1)
    assert page.count(" today") >= 1 and len(re.findall(r'class="day[^"]* today', page)) == 1
    # Every day says in words what its marks say, and the legend names them once.
    assert f'title="{arrival:%a} {arrival.day} {arrival:%b}: arrival, night taken"' in page
    assert all(word in page for word in (">night taken<", ">arrival<", ">departure<", ">today<"))
