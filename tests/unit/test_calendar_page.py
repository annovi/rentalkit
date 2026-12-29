"""The page *Calendar*: month by month, which nights are reserved, blocked or open, and
the stays of each month; and its place in the menu. All values are invented. Today is
pinned to Thursday 3 December 2026.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from rentalkit.config import Config
from rentalkit.errors import BackendError, RentalkitError
from rentalkit.models import CalendarDay, ReservationStatus
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan, months
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import FakeBackend, make_reservation
from tests.unit.test_closed_nights import Page, token

TODAY = date(2026, 12, 3)
PASSWORD = "correct horse battery"


def day(text: str) -> date:
    return date.fromisoformat(text)


class Calendar(FakeBackend):
    """A platform whose calendar can say blocked, or only that a night cannot be booked."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse: BackendError | None = None
        self.set_calendar(day("2026-12-03"), day("2027-01-20"), "100")
        self.close("2026-12-10", "2026-12-12", "blocked")
        self.close("2026-12-20", "2026-12-21", None)  # closed, in no stay: blocked
        self.close("2026-12-24", "2026-12-26", None)  # closed, a stay stored here sleeps

    def close(self, first: str, last: str, reason: str | None) -> None:
        for night in list(self.calendar):
            if day(first) <= night <= day(last):
                self.calendar[night] = self.calendar[night].model_copy(
                    update={"available": False, "reason": reason})

    def get_availability(self, start: date, end: date) -> list[CalendarDay]:
        if self.refuse is not None:
            raise self.refuse
        return self.get_calendar(start, end)

    def set_availability(self, days: list[date], available: bool) -> None:
        raise AssertionError("the calendar page writes nothing")


def stored() -> Store:
    store = Store(":memory:")
    store.upsert_reservations([
        make_reservation("1", "HMSYNTH001", arrival=day("2026-11-29"),
                         departure=day("2026-12-02"), name="Ada Example"),
        make_reservation("2", "HMSYNTH002", arrival=day("2026-12-24"),
                         departure=day("2026-12-27"), name="Bea Sample", adults=3),
        make_reservation("3", "HMSYNTH003", arrival=day("2026-12-14"),
                         departure=day("2026-12-16"), name="Cy Request",
                         status=ReservationStatus.request),
    ])
    return store


def square(view: months.View, text: str) -> months.Day:
    wanted = day(text)
    for month in view.months:
        for week in month.weeks:
            for found in week:
                if found.in_month and found.day == wanted:
                    return found
    raise AssertionError(f"{text} is not shown")


# -------------------------------------------------------------------------- service


def test_every_night_of_the_months_has_a_state() -> None:
    view = months.month_view(Calendar(), stored(), day("2026-12-01"), TODAY, 2)
    december, january = view.months
    assert view.problem is None
    assert december.counts == {"reserved": 4, "blocked": 5, "open": 21, "unknown": 0, "past": 1}
    assert january.counts == {"reserved": 0, "blocked": 0, "open": 20, "unknown": 11, "past": 0}
    assert square(view, "2026-12-01").state == "reserved"  # past, but a stay held it
    assert square(view, "2026-12-02").state == "past"
    assert square(view, "2026-12-10").state == "blocked"  # the platform says blocked
    assert square(view, "2026-12-20").state == "blocked"  # closed, and in no stay
    assert square(view, "2026-12-24").state == "reserved"  # in the stay stored here
    assert square(view, "2026-12-14").state == "open"  # a request holds no night
    assert square(view, "2027-01-25").state == "unknown"  # not in the platform's answer
    assert december.occupancy_pct == Decimal("12.9")
    assert (december.arrivals, december.guests) == (1, 3)
    # The table of the month: every active stay with a night in it, the request too.
    assert [stay.airbnb_code for stay in december.stays] == [
        "HMSYNTH001", "HMSYNTH003", "HMSYNTH002"]


def test_a_square_says_who_sleeps_there_and_what_an_open_night_costs() -> None:
    view = months.month_view(Calendar(), stored(), day("2026-12-01"), TODAY, 1)
    arrival = square(view, "2026-12-24")
    assert arrival.arrival and arrival.label == "Bea" and arrival.price is None
    assert square(view, "2026-12-25").label == ""  # the name stands where the stay begins
    assert square(view, "2026-12-01").label == "Ada"  # ... and where the month begins
    leaving = square(view, "2026-12-27")
    assert leaving.departure and leaving.state == "open" and leaving.price == Decimal("100")
    assert square(view, "2026-12-03").today
    assert "today" in square(view, "2026-12-03").about
    assert square(view, "2026-12-24").about == "arrival, reserved, Bea"
    # Weeks of seven days, Monday first; the days of other months are empty squares.
    weeks = view.months[0].weeks
    assert len(weeks) == 5 and all(len(week) == 7 for week in weeks)
    assert weeks[0][0].day == day("2026-11-30") and not weeks[0][0].in_month
    assert weeks[-1][-1].day == day("2027-01-03")


def test_without_the_platform_the_stays_stored_here_are_still_shown() -> None:
    backend = Calendar()
    backend.refuse = BackendError("hostex API error: HTTP 420 on GET /availabilities")
    view = months.month_view(backend, stored(), day("2026-12-01"), TODAY, 1)
    assert view.problem == "hostex API error: HTTP 420 on GET /availabilities"
    assert view.months[0].counts == {"reserved": 4, "blocked": 0, "open": 0, "unknown": 26,
                                     "past": 1}


def test_months_that_are_over_are_not_asked_from_the_platform() -> None:
    backend = Calendar()
    backend.refuse = BackendError("must not be asked")
    view = months.month_view(backend, stored(), day("2026-11-01"), TODAY, 1)
    assert view.problem is None
    assert view.months[0].counts["reserved"] == 2 and view.months[0].counts["past"] == 28


def test_the_month_and_the_number_of_months_are_checked() -> None:
    assert months.month_start("", TODAY) == day("2026-12-01")
    assert months.month_start(" 2027-03 ", TODAY) == day("2027-03-01")
    for wrong in ("2027-13", "March", "2027-3-1"):
        with pytest.raises(RentalkitError, match="YYYY-MM"):
            months.month_start(wrong, TODAY)
    for count in (0, 13):
        with pytest.raises(RentalkitError, match="months"):
            months.month_view(Calendar(), Store(":memory:"), TODAY, TODAY, count)
    assert months.add_months(day("2026-12-01"), 1) == day("2027-01-01")
    assert months.add_months(day("2027-01-01"), -1) == day("2026-12-01")


# ------------------------------------------------------------------------------ page


@pytest.fixture
def page(tmp_path, monkeypatch) -> Page:
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    state = WebState(config, secrets, Calendar())
    client = TestClient(create_app(state), follow_redirects=False)
    response = client.post("/login", data={"csrf": token(client.get("/login").text),
                                           "password": PASSWORD})
    assert response.status_code == 303
    state.open_store().upsert_reservations(stored().reservations())
    return Page(client, state, token(client.get("/").text))


def test_the_page_shows_the_months_with_their_nights_and_stays(page) -> None:
    said = page.shown("/calendar?month=2026-12&count=2")
    assert "Calendar · December 2026 to January 2027" in said
    assert ("4 reserved · 5 blocked · 21 open · 1 past · 12.9 % of 31 nights taken · "
            "1 arrival(s), 3 guest(s)") in said
    assert "0 reserved · 0 blocked · 20 open · 11 not read" in said
    assert "Stays in December" in said and "HMSYNTH002" in said
    assert "No stay in January 2027." in said
    text = page.client.get("/calendar?month=2026-12&count=1").text
    assert 'class="is-reserved arrival"' in text and 'class="is-blocked"' in text
    assert '<a class="who-stays" href="/guests/HMSYNTH002">Bea</a>' in text
    assert '<span class="price">100</span>' in text
    assert 'href="/calendar?month=2026-11&amp;count=1"' in text  # earlier
    assert 'href="/calendar?month=2027-01&amp;count=1"' in text  # later


def test_the_page_is_its_own_place_in_the_menu(page) -> None:
    text = page.client.get("/calendar").text
    assert '<div class="nav-title">Calendar</div>' in text
    assert '<a href="/calendar" class="on" aria-current="page">Calendar</a>' in text
    assert '<a href="/calendar/closed">Closed nights</a>' in text
    assert "Calendar · December 2026 to February 2027" in page.said(page.client.get("/calendar"))
    # A page under an address of the menu marks that place only.
    prices = page.client.get("/prices/history").text
    assert '<a href="/prices" class="on" aria-current="true">Prices</a>' in prices
    assert 'class="on"' not in prices.split('href="/calendar"')[1].split("</a>")[0]


def test_the_page_says_when_the_platform_cannot_be_read(page) -> None:
    page.state.backend.refuse = BackendError("hostex API error: HTTP 420")
    said = page.shown("/calendar?month=2026-12&count=1")
    assert "The calendar of fake could not be read: hostex API error: HTTP 420" in said
    assert "4 reserved · 0 blocked · 0 open · 26 not read · 1 past" in said


def test_a_wrong_month_is_refused_and_a_login_is_asked(page) -> None:
    assert page.client.get("/calendar?month=2026-13").status_code == 400
    assert page.client.get("/calendar?count=20").status_code == 400
    assert page.client.get("/calendar?count=two").status_code == 400
    fresh = TestClient(page.client.app, follow_redirects=False)
    assert fresh.get("/calendar").status_code in (303, 401)
