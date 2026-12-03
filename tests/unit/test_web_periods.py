"""The price periods on the page Prices: the preview of a file read with the new reader,
the saved periods, taking periods over, the file for another span, what the calendar
holds, and taking periods out of the calendar. All values are invented.

Today is pinned to Thursday 3 December 2026. July 2027 begins on a Thursday: 2 and 3, 9
and 10, 16 and 17 are the nights of Friday and Saturday.
"""

from __future__ import annotations

import html
import re
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from rentalkit.backends.base import CalendarDefaults
from rentalkit.backends.util import daterange
from rentalkit.config import Config
from rentalkit.errors import WriteError
from rentalkit.models import CalendarDay, PricePeriod
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan, prices
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from rentalkit.web import app as web_app
from tests.fakes import FakeBackend

D = Decimal
PASSWORD = "correct horse battery"
TODAY = date(2026, 12, 3)
PERIOD_FILE = b"""\
from,to,period,price_sun_thu_eur,price_fri_sat_eur,kept_per_night_sun_thu_eur,min_nights,current_price,action
2027-07-05,2027-07-18,Summer,150,180,120,3,90,raise
2027-12-20,2028-01-06,Christmas,220,220,180,4,95,keep
"""
SUMMER = ("Summer", "2027-07-05", "2027-07-18", "150", "180", 3, "date")
CHRISTMAS = ("Christmas", "2027-12-20", "2028-01-06", "220", None, 4, "date")
RATES = dict(nightly=D("100"), weekend=D("120"), min_stay=(2,) * 7)


class Page:
    """A logged-in owner at the page Prices, and what stands behind it."""

    def __init__(self, client: TestClient, state: WebState, csrf: str) -> None:
        self.client = client
        self.state = state
        self.csrf = csrf

    @property
    def backend(self) -> FakeBackend:
        return self.state.backend  # type: ignore[return-value]

    @property
    def store(self) -> Store:
        return self.state.open_store()

    def post(self, path: str, **data: str):
        return self.client.post(path, data={"csrf": self.csrf, **data})

    def upload(self, path: str, content: bytes):
        return self.client.post(path, data={"csrf": self.csrf},
                                files={"csv_file": ("prices.csv", content, "text/csv")})

    def get(self, path: str):
        return self.client.get(path)

    def saved(self) -> list[tuple]:
        return [(p.name, p.start.isoformat(), p.end.isoformat(), str(p.price),
                 None if p.weekend_price is None else str(p.weekend_price), p.min_stay, p.moves,
                 p.origin) for p in self.store.periods()]

    def with_defaults(self, **defaults) -> FakeBackend:
        """A platform that says its ordinary prices, with an ordinary calendar: 100 a
        night, 120 on the nights of Friday and Saturday, two nights at least."""
        self.state.backend = FakeBackend(calendar_defaults=True)
        self.backend.defaults = CalendarDefaults(**defaults)
        paint(self.backend, "2026-12-01", "2028-01-31", "100", "120")
        return self.backend

    def summer(self) -> FakeBackend:
        """Summer is in the calendar and on the list; the platform says its prices."""
        backend = self.with_defaults(**RATES)
        paint(backend, "2027-07-05", "2027-07-18", "150", "180", min_stay=3)
        self.store.save_periods([period("2027-07-05", "2027-07-18", "150", "180",
                                        name="Summer", min_stay=3)], origin="push")
        return backend


@pytest.fixture
def page(tmp_path, monkeypatch) -> Page:
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    state = WebState(config, secrets, FakeBackend())
    client = TestClient(create_app(state), follow_redirects=False)
    response = client.post("/login", data={"csrf": token(client.get("/login").text),
                                           "password": PASSWORD})
    assert response.status_code == 303
    return Page(client, state, token(client.get("/").text))


def token(text: str, name: str = "csrf") -> str:
    match = re.search(rf'name="{name}" value="([^"]+)"', text)
    assert match, f"no field {name} on the page"
    return match.group(1)


def shown(text: str) -> str:
    """What a page says, as the owner reads it: no tags, single blanks."""
    body = text[text.index("<main"):]
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", body)).split())


def day(text: str) -> date:
    return date.fromisoformat(text)


def period(start: str, end: str, price: str = "100", weekend: str | None = None,
           **more) -> PricePeriod:
    return PricePeriod(start=day(start), end=day(end), price=D(price),
                       weekend_price=D(weekend) if weekend else None, **more)


def paint(backend: FakeBackend, start: str, end: str, price: str, weekend: str | None = None,
          min_stay: int | None = 2) -> None:
    for night in daterange(day(start), day(end)):
        amount = weekend if weekend and night.weekday() in (4, 5) else price
        backend.calendar[night] = CalendarDay(day=night, price=D(amount), min_stay=min_stay)


# ------------------------------------------------------- login and the token


READINGS = ("/prices/check", "/prices/check?days=30&base=100",
            "/prices/periods/reuse?first=2028-01-01&last=2028-12-31",
            "/prices/periods/reuse?first=2028-01-01&last=2028-12-31&show=1")
WRITES = ("/prices/periods/import", "/prices/periods/set", "/prices/periods/forget",
          "/prices/periods/adopt", "/prices/periods/adopt-other", "/prices/periods/remove",
          "/prices/periods/remove/apply")


def test_the_pages_of_the_periods_need_a_login(page) -> None:
    page.store.save_periods([period("2027-07-05", "2027-07-18", "150", name="Summer")],
                            origin="push")
    stranger = TestClient(page.client.app, follow_redirects=False)
    csrf = token(stranger.get("/login").text)
    for path in READINGS:
        response = stranger.get(path)
        assert response.status_code == 303 and response.headers["location"] == "/login", path
    for path in WRITES:
        response = stranger.post(path, data={"csrf": csrf, "ids": "1", "token": "x",
                                             "confirm": "apply"})
        assert response.status_code == 303 and response.headers["location"] == "/login", path
    assert len(page.saved()) == 1 and page.backend.price_writes == []


def test_every_form_of_the_periods_needs_the_token_of_the_session(page) -> None:
    page.store.save_periods([period("2027-07-05", "2027-07-18", "150", name="Summer")],
                            origin="push")
    paths = {route.path for route in page.client.app.routes
             if "POST" in (getattr(route, "methods", None) or ())}
    assert set(WRITES) <= paths
    for path in WRITES:
        for data in ({"ids": "1", "token": "x", "confirm": "apply"},
                     {"ids": "1", "token": "x", "confirm": "apply", "csrf": "forged"}):
            assert page.client.post(path, data=data).status_code == 403, path
    assert len(page.saved()) == 1 and page.backend.price_writes == []
    # Every form on the page carries the token.
    text = page.get("/prices").text
    assert text.count("<form") - text.count('method="get"') == text.count('name="csrf"')


def test_the_pages_have_no_script_and_no_inline_style(page) -> None:
    backend = page.summer()
    paint(backend, "2027-08-02", "2027-08-08", "170")
    pages = [page.get("/prices"), page.get("/prices/check"),
             page.get("/prices/periods/reuse?first=2028-01-01&last=2028-12-31&show=1"),
             page.post("/prices/periods/remove", ids="1")]
    for response in pages:
        assert response.status_code == 200
        assert "default-src 'none'" in response.headers["content-security-policy"]
        for banned in ("<script", "style=", "onclick", "http://", "https://"):
            assert banned not in response.text, banned


def test_a_name_is_shown_as_text(page) -> None:
    hostile = "<script>alert('x')</script>"
    page.store.save_periods([period("2027-07-05", "2027-07-18", "150", name=hostile)],
                            origin="file")
    for response in (page.get("/prices"),
                     page.get("/prices/periods/reuse?first=2028-01-01&last=2028-12-31&show=1")):
        assert hostile not in response.text
        assert "&lt;script&gt;alert(&#39;x&#39;)&lt;/script&gt;" in response.text


# ------------------------------------------------------ the preview of a file


def test_the_preview_says_which_column_was_read_as_what(page) -> None:
    paint(page.backend, "2027-07-01", "2028-01-31", "100")
    preview = page.upload("/prices/preview", PERIOD_FILE)
    assert preview.status_code == 200
    text = shown(preview.text)
    assert "How the file was read" in text
    assert ("Read: the first night from 'from', the last night from 'to', the price from "
            "'price_sun_thu_eur', the weekend price from 'price_fri_sat_eur', the minimum "
            "stay from 'min_nights', the name from 'period'.") in text
    assert "Not used: 'kept_per_night_sun_thu_eur', 'current_price', 'action'." in text
    assert "2 periods, 1 with a price of its own for the nights of Friday and Saturday." in text
    assert "32 of 32 date(s) would change" in text and "180.00" in text
    assert "90.00" not in text and "95.00" not in text, "current_price is never the price"
    assert page.saved() == [] and page.backend.price_writes == []

    plain = page.upload("/prices/preview",
                        b"start_date,end_date,price,min_stay\n2027-07-05,2027-07-18,150,3\n")
    assert plain.status_code == 200 and "How the file was read" not in plain.text


def test_a_write_from_the_page_saves_the_periods_of_the_file(page) -> None:
    backend = page.backend
    paint(backend, "2027-07-01", "2028-01-31", "100")
    pending = token(page.upload("/prices/preview", PERIOD_FILE).text, "token")
    page.post("/prices/apply", token=pending, confirm="yes")
    assert backend.price_writes == [] and page.saved() == [], "a wrong word saves nothing"

    done = page.post("/prices/apply", token=pending, confirm="apply")
    assert done.status_code == 303 and done.headers["location"] == "/prices"
    assert [backend.calendar[day(d)].price for d in ("2027-07-08", "2027-07-09", "2027-07-10",
                                                     "2027-07-11")] == [
        D("150"), D("180"), D("180"), D("150")]
    assert page.saved() == [(*SUMMER, "push"), (*CHRISTMAS, "push")]
    text = shown(page.get("/prices").text)
    assert "32 date(s) written and verified." in text
    assert "2 periods of the file are saved: see Saved periods below." in text
    assert "Summer · 2027 1 2027-07-05 2027-07-18 14 150.00 180.00 3 date push" in text
    assert "Christmas · 2027 2 2027-12-20 2028-01-06 18 220.00 4 date push" in text


def test_a_write_that_fails_saves_no_period(page) -> None:
    paint(page.backend, "2027-07-01", "2028-01-31", "100")
    page.backend.ignore_writes = True
    pending = token(page.upload("/prices/preview", PERIOD_FILE).text, "token")
    failed = page.post("/prices/apply", token=pending, confirm="apply")
    assert failed.status_code == 502 and "do not match after re-reading" in failed.text
    assert page.saved() == []


def test_a_write_taken_and_not_shown_yet_saves_the_periods(page) -> None:
    page.state.backend = FakeBackend(write_settle_seconds=0.02)
    paint(page.backend, "2027-07-01", "2028-01-31", "100")
    page.backend.ignore_writes = True
    pending = token(page.upload("/prices/preview", PERIOD_FILE).text, "token")
    assert page.post("/prices/apply", token=pending, confirm="apply").status_code == 303
    text = shown(page.get("/prices").text)
    assert "applies them in the background" in text
    assert "2 periods of the file are saved" in text and len(page.saved()) == 2


def test_a_file_that_changes_nothing_points_to_taking_its_periods_over(page) -> None:
    paint(page.backend, "2027-07-05", "2027-07-18", "150", "180", min_stay=3)
    content = (b"from,to,price,weekend_price,min_stay,name\n"
               b"2027-07-05,2027-07-18,150,180,3,Summer\n")
    preview = page.upload("/prices/preview", content)
    text = shown(preview.text)
    assert "0 of 14 date(s) would change" in text
    assert ("fake already shows these prices. To put the periods of the file on the list all "
            "the same, use Take over periods from a file on the page Prices.") in text
    assert 'action="/prices/apply"' not in preview.text and 'name="token"' not in preview.text
    assert page.saved() == []


def test_prices_that_came_to_stand_before_the_word_are_not_written_again(page) -> None:
    backend = page.backend
    paint(backend, "2027-07-05", "2027-07-18", "100", min_stay=3)
    content = (b"from,to,price,weekend_price,min_stay,name\n"
               b"2027-07-05,2027-07-18,150,180,3,Summer\n")
    pending = token(page.upload("/prices/preview", content).text, "token")
    # Between the preview and the word the calendar comes to show the prices of the file.
    paint(backend, "2027-07-05", "2027-07-18", "150", "180", min_stay=3)
    done = page.post("/prices/apply", token=pending, confirm="apply")
    assert done.status_code == 303 and done.headers["location"] == "/prices"
    assert ("Nothing to change: fake already shows these prices. 1 period of the file is "
            "saved") in shown(page.get("/prices").text)
    assert page.saved() == [(*SUMMER, "push")] and backend.price_writes == []
    assert page.store.audit_log() == []


# ----------------------------------------------------------- saved periods


def test_the_page_lists_the_saved_periods_by_name_and_year(page) -> None:
    empty = shown(page.get("/prices").text)
    assert "Saved periods No period is saved yet." in empty
    page.store.save_periods([
        period("2026-12-20", "2027-01-06", "200", name="Christmas", min_stay=4),
        period("2027-07-05", "2027-07-18", "150", "180", name="Summer", min_stay=3),
        period("2027-12-20", "2028-01-06", "220", name="Christmas", moves="weekday"),
        period("2027-03-26", "2027-03-29", "160", moves="easter"),
    ], origin="file")
    response = page.get("/prices")
    text = shown(response.text)
    assert ("Id First night Last night Nights Price Weekend price Min stay Moves Origin "
            "Christmas · 2026 1 2026-12-20 2027-01-06 18 200.00 4 date file") in text
    for group in ("Christmas · 2027 3 2027-12-20 2028-01-06 18 220.00 weekday file",
                  "Summer · 2027 2 2027-07-05 2027-07-18 14 150.00 180.00 3 date file",
                  "(no name) · 2027 4 2027-03-26 2027-03-29 4 160.00 easter file"):
        assert group in text
    assert text.index("Christmas · 2026") < text.index("Christmas · 2027") < text.index(
        "Summer · 2027") < text.index("(no name) · 2027")
    # Each group has its three forms, with the ids of its periods.
    for action in ("set", "remove", "forget"):
        assert response.text.count(f'action="/prices/periods/{action}"') == 4
    assert response.text.count('name="ids" value="2"') == 3
    assert page.backend.price_writes == []


def test_a_group_gets_another_name_and_another_way_to_move(page) -> None:
    page.store.save_periods([period("2026-04-03", "2026-04-06", "160", name="Spring"),
                             period("2027-03-26", "2027-03-29", "170", name="Spring"),
                             period("2027-07-05", "2027-07-18", "150")], origin="file")
    done = page.post("/prices/periods/set", ids="1", name=" Easter ", moves="easter")
    assert done.status_code == 303 and done.headers["location"] == "/prices"
    assert "1 period changed. Only the list changed" in shown(page.get("/prices").text)
    assert [(row[0], row[6]) for row in page.saved()] == [
        ("Easter", "easter"), ("Spring", "date"), ("", "date")]

    page.post("/prices/periods/set", ids="2,3", name="Spring", moves="weekday")
    assert [(row[0], row[6]) for row in page.saved()] == [
        ("Easter", "easter"), ("Spring", "weekday"), ("Spring", "weekday")]
    # The form always sends the name: the same name and no way to move is no change.
    page.post("/prices/periods/set", ids="1", name="Easter", moves="")
    assert "Nothing was changed: write another name" in shown(page.get("/prices").text)

    for data, sentence in (
            (dict(ids="1", name="Easter", moves="sideways"), "A period moves in one of these"),
            (dict(ids="99", name="x"), "no saved period with the id 99"),
            (dict(ids="one", name="x"), "the ids of the periods must be numbers"),
            (dict(ids="", name="x"), "Say which periods"),
            (dict(ids="1", name="x" * 81), "longer than 80 characters")):
        refused = page.post("/prices/periods/set", **data)
        assert refused.status_code == 400 and sentence in shown(refused.text), data
    assert [row[0] for row in page.saved()] == ["Easter", "Spring", "Spring"]
    assert page.backend.price_writes == []


def test_forget_takes_a_group_off_the_list_only(page) -> None:
    backend = page.summer()
    page.store.save_periods([period("2027-12-20", "2028-01-06", "220", name="Christmas")],
                            origin="push")
    done = page.post("/prices/periods/forget", ids="1")
    assert done.status_code == 303 and done.headers["location"] == "/prices"
    text = shown(page.get("/prices").text)
    assert ("1 period taken off the list. The calendar of fake was not touched: the prices on "
            "these nights stay as they are there.") in text
    assert [row[0] for row in page.saved()] == ["Christmas"]
    assert backend.price_writes == [] and backend.calendar[day("2027-07-09")].price == D("180")
    again = page.post("/prices/periods/forget", ids="1")
    assert again.status_code == 400 and "no saved period with the id 1" in shown(again.text)


# -------------------------------------------------- take over from a file


def test_periods_are_taken_over_from_a_file_without_a_write(page) -> None:
    past = (b"start_date;end_date;price;weekend_price;min_stay;name;moves\n"
            b"2025-12-20;2026-01-06;200;;4;Christmas;date\n"
            b"2026-04-03;2026-04-06;160;190;;Easter;easter\n")
    done = page.upload("/prices/periods/import", past)
    assert done.status_code == 303 and done.headers["location"] == "/prices"
    text = shown(page.get("/prices").text)
    assert ("2 periods taken over from the file: see Saved periods below. Nothing was written "
            "to fake.") in text
    assert "Read: the first night from 'start_date'" in text
    assert "Easter · 2026 2 2026-04-03 2026-04-06 4 160.00 190.00 easter file" in text
    assert page.saved() == [
        ("Christmas", "2025-12-20", "2026-01-06", "200", None, 4, "date", "file"),
        ("Easter", "2026-04-03", "2026-04-06", "160", "190", None, "easter", "file"),
    ]
    assert page.backend.price_writes == []
    # The same file is refused where it would be written: its first nights are over.
    refused = page.upload("/prices/preview", past)
    assert refused.status_code == 400 and "in the past" in refused.text


def test_a_file_taken_again_keeps_what_was_set_on_the_page_and_it_does_not_say(page) -> None:
    paint(page.backend, "2027-07-01", "2028-01-31", "100")
    pending = token(page.upload("/prices/preview", PERIOD_FILE).text, "token")
    assert page.post("/prices/apply", token=pending, confirm="apply").status_code == 303
    page.post("/prices/periods/set", ids="1", name="Summer", moves="weekday")
    summer = (*SUMMER[:-1], "weekday")
    assert page.saved() == [(*summer, "push"), (*CHRISTMAS, "push")]

    # The file has a column for names and none for the way a period moves.
    assert page.upload("/prices/periods/import", PERIOD_FILE).status_code == 303
    assert ("2 periods taken over from the file: see Saved periods below. 1 of them keeps the "
            "way it moves to another year (weekday) from the list: the file has no column for "
            "it. Nothing was written to fake.") in shown(page.get("/prices").text)
    assert page.saved() == [(*summer, "file"), (*CHRISTMAS, "file")]

    # Written once more, after the calendar lost a price: the same holds.
    paint(page.backend, "2027-07-05", "2027-07-05", "100", min_stay=3)
    pending = token(page.upload("/prices/preview", PERIOD_FILE).text, "token")
    assert page.post("/prices/apply", token=pending, confirm="apply").status_code == 303
    assert ("2 periods of the file are saved: see Saved periods below. 1 of them keeps the way "
            "it moves to another year (weekday) from the list") in shown(page.get("/prices").text)
    assert page.saved() == [(*summer, "push"), (*CHRISTMAS, "push")]


def test_a_file_that_cannot_be_taken_over_says_why(page) -> None:
    bad = page.upload("/prices/periods/import",
                      b"from,to,price,moves\n2027-07-01,2027-07-05,9999,sideways\n")
    assert bad.status_code == 400
    text = shown(bad.text)
    assert "line 2" in text and "guard rails" in text and "is not one of date, easter" in text
    binary = page.upload("/prices/periods/import", b"from,to,price\n\xff\xfe,,\n")
    assert binary.status_code == 400 and "the file is not UTF-8" in binary.text
    large = page.upload("/prices/periods/import", b"x" * (web_app.MAX_CSV_BYTES + 1))
    assert large.status_code == 400 and "too large" in large.text
    columns = page.upload("/prices/periods/import", b"date,weekday,suggested\n2027-07-01,Thu,1\n")
    assert columns.status_code == 400 and "[prices.columns]" in shown(columns.text)
    assert page.saved() == []


# -------------------------------------------------- the file for another span


def test_the_file_for_another_span_is_a_download(page) -> None:
    page.store.save_periods([
        period("2026-12-20", "2027-01-06", "200", "230", name="Christmas", min_stay=4),
        period("2027-07-05", "2027-07-18", "150", "180", name="Summer", min_stay=3),
    ], origin="push")
    before = page.saved()
    response = page.get("/prices/periods/reuse?first=2028-01-01&last=2028-12-31"
                        "&years=1&raise_pct=3&round_to=5")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"] == (
        'attachment; filename="prices_2028-01-01_2028-12-31.csv"')
    assert response.text == (
        "start_date,end_date,price,weekend_price,min_stay,name,moves\n"
        "2028-01-01,2028-01-06,205,235,4,Christmas,date\n"
        "2028-07-05,2028-07-18,155,185,3,Summer,date\n")
    # A price file like any other.
    read = prices.read_price_file(response.text, min_price=D("50"), max_price=D("500"),
                                  today=TODAY)
    assert [(p.name, p.price, p.weekend_price) for p in read.periods] == [
        ("Christmas", D("205"), D("235")), ("Summer", D("155"), D("185"))]
    # A reading: nothing is changed, here or on the platform, and no notice waits.
    assert page.saved() == before and page.backend.price_writes == []
    assert page.backend.calendar == {}
    assert 'class="flash' not in page.get("/prices").text

    plain = page.get("/prices/periods/reuse?first=2028-07-01&last=2028-07-31")
    assert plain.text.splitlines()[1:] == ["2028-07-05,2028-07-18,150,180,3,Summer,date"]


@pytest.mark.parametrize("query", ["round_to=1e-30", "raise_pct=1e30", "raise_pct=1e30&show=1"])
def test_a_number_the_file_cannot_be_reckoned_with_is_a_clear_page(page, query: str) -> None:
    page.store.save_periods([period("2027-07-05", "2027-07-18", "150", "180", name="Summer")],
                            origin="push")
    refused = page.get(f"/prices/periods/reuse?first=2028-01-01&last=2028-12-31&{query}")
    assert refused.status_code == 400
    assert "too many digits" in shown(refused.text)


def test_the_file_can_be_shown_on_the_page_first_with_its_notes(page) -> None:
    page.store.save_periods([
        period("2026-03-20", "2026-04-10", "120", name="Spring"),
        period("2026-04-03", "2026-04-06", "160", name="Easter", moves="easter"),
    ], origin="push")
    response = page.get("/prices/periods/reuse?first=2027-01-01&last=2027-12-31&show=1")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    text = shown(response.text)
    assert "The file for 2027-01-01 to 2027-12-31" in text
    assert "Name First night Last night Nights Price Weekend price Min stay Moves" in text
    assert "Easter 2027-03-26 2027-03-29 4 160.00 easter" in text
    assert ("'Easter' (2027-03-26..2027-03-29) takes the nights 2027-03-26..2027-03-29 from "
            "'Spring' (2027-03-20..2027-04-02): a period that moves with Easter comes first."
            ) in text
    assert ("The nights 2027-04-03..2027-04-06, where 'Easter' (2026-04-03..2026-04-06) lay a "
            "year before, are nights of 'Spring' again: it lies on both sides of them."
            ) in text
    assert "Spring 2027-03-30 2027-04-10 12 120.00 date" in text
    assert "Download this file (3 period(s)). Nothing was written or saved." in text
    link = html.unescape(re.search(r'href="(/prices/periods/reuse\?[^"]+)"', response.text)
                         .group(1))
    assert "show" not in link
    download = page.get(link)
    assert download.headers["content-type"].startswith("text/csv")
    assert download.text.count("\n") == 4
    # The form keeps what was asked.
    assert 'name="first" value="2027-01-01"' in response.text
    assert len(page.saved()) == 3


def test_a_span_with_nothing_to_reuse_names_the_years_there_are(page) -> None:
    nothing = page.get("/prices/periods/reuse?first=2028-01-01&last=2028-12-31")
    assert nothing.status_code == 400
    assert "Nothing to reuse: no period is saved yet." in shown(nothing.text)
    page.store.save_periods([period("2026-12-20", "2027-01-06", "200", name="Christmas"),
                             period("2027-07-05", "2027-07-18", "150", name="Summer")],
                            origin="push")
    sentence = ("Nothing to reuse for 2030-01-01..2030-12-31: moved by 1 year, no saved period "
                "has a night there (nights before today are left out). There are saved periods "
                "under 2026, 2027.")
    download = page.get("/prices/periods/reuse?first=2030-01-01&last=2030-12-31")
    assert download.status_code == 400 and sentence in shown(download.text)
    assert "content-disposition" not in download.headers
    on_page = page.get("/prices/periods/reuse?first=2030-01-01&last=2030-12-31&show=1")
    assert on_page.status_code == 200 and sentence in shown(on_page.text)
    assert "Download this file" not in on_page.text

    for query, sentence in (
            ("first=2028-01-01", "give the first and the last night of the span"),
            ("first=2028-01-01&last=soon", "'soon' is not a YYYY-MM-DD date"),
            ("first=2028-12-31&last=2028-01-01", "is before the first night"),
            ("first=2028-01-01&last=2028-12-31&raise_pct=lots", "The raise 'lots' is not a number"),
            ("first=2028-01-01&last=2028-12-31&round_to=0", "The rounding step must be greater"),
            ("first=2028-01-01&last=2028-12-31&raise_pct=300", "is above the guard rail 500"),
            ("first=2028-01-01&last=2028-12-31&years=x", "The number of years 'x' is not a whole"),
            ("first=2028-01-01&last=2028-12-31&years=31", "between 0 and 30")):
        refused = page.get(f"/prices/periods/reuse?{query}")
        assert refused.status_code == 400 and sentence in shown(refused.text), query


# ------------------------------------------------- what the calendar holds


def test_the_page_reads_the_platform_only_after_the_button(page) -> None:
    class Counting(FakeBackend):
        readings = 0

        def get_calendar(self, start, end):
            self.readings += 1
            return super().get_calendar(start, end)

    page.state.backend = backend = Counting(calendar_defaults=True)
    backend.defaults = CalendarDefaults(**RATES)
    paint(backend, "2026-12-01", "2028-01-31", "100", "120")
    page.store.save_periods([period("2027-07-05", "2027-07-18", "150", name="Summer")],
                            origin="push")
    text = page.get("/prices").text
    assert backend.readings == 0, "the page itself reads nothing from the platform"
    assert 'action="/prices/check"' in text and "Other prices" not in text
    assert page.get("/prices/check").status_code == 200 and backend.readings == 1


def test_what_the_calendar_holds(page) -> None:
    backend = page.summer()
    paint(backend, "2027-08-02", "2027-08-08", "170")
    page.store.save_periods([period("2027-12-20", "2027-12-26", "220", name="Christmas")],
                            origin="push")
    before = page.saved()
    response = page.get("/prices/check?days=400")
    assert response.status_code == 200
    text = shown(response.text)
    assert "fake from 2026-12-03 to 2028-01-06." in text
    assert "Ordinary price: 100.00 a night, 120.00 on the nights of Friday and Saturday." in text
    assert "Summer 1 2027-07-05 2027-07-18 150.00 180.00 3 14 as saved" in text
    assert ("Christmas 2 2027-12-20 2027-12-26 220.00 7 7 of 7 night(s) differ first 2027-12-20 "
            "2027-12-20..2027-12-23: 100.00, min stay 2; 2027-12-24..2027-12-25: 120.00, min "
            "stay 2; 2027-12-26: 100.00, min stay 2") in text
    assert "Nights outside every saved period that do not cost the ordinary price." in text
    assert "2027-08-02 2027-08-08 7 170.00 2" in text
    assert response.text.count('action="/prices/periods/adopt"') == 1
    assert response.text.count('action="/prices/periods/adopt-other"') == 1
    assert 'name="days" value="400"' in response.text, "the form keeps what was asked"
    assert "Rule-sets" not in text
    assert page.saved() == before and backend.price_writes == [], "nothing is changed"

    backend.capabilities().notes["price_rules"] = (
        "Rule-sets made in the calendar of this platform can be listed only there.")
    again = shown(page.get("/prices/check").text)
    assert "Rule-sets made in the calendar of this platform can be listed only there." in again
    assert "Rule-sets" not in page.get("/prices").text, "said with the reading only"


def test_one_run_of_other_prices_is_saved_as_a_period(page) -> None:
    backend = page.with_defaults(**RATES)
    paint(backend, "2027-08-02", "2027-08-08", "170")
    paint(backend, "2027-09-06", "2027-09-12", "140", "165")
    found = page.get("/prices/check?days=300")
    assert found.text.count('action="/prices/periods/adopt"') == 4, "170; 140, 165, 140"
    done = page.post("/prices/periods/adopt", first="2027-08-02", last="2027-08-08",
                     name="August", days="300", base="", weekend_base="")
    assert done.status_code == 303
    assert done.headers["location"] == "/prices/check?days=300&base=&weekend_base="
    after = page.get(done.headers["location"])
    text = shown(after.text)
    assert ("1 period taken over from the calendar of fake (2027-08-02 to 2027-08-08). Nothing "
            "was written.") in text
    assert "August 1 2027-08-02 2027-08-08 170.00 2 7 as saved" in text
    assert after.text.count('action="/prices/periods/adopt"') == 3, "the other runs wait"
    assert page.saved() == [("August", "2027-08-02", "2027-08-08", "170", None, 2, "date",
                             "calendar")]

    empty = page.post("/prices/periods/adopt", first="2029-01-01", last="2029-01-31")
    assert empty.status_code == 303 and empty.headers["location"] == "/prices"
    assert ("fake shows no price between 2029-01-01 and 2029-01-31: nothing was saved."
            ) in shown(page.get("/prices").text)
    for data, sentence in ((dict(first="2027-08-02"), "give the first and the last night"),
                           (dict(first="2027-08-08", last="2027-08-02"), "is before the first"),
                           (dict(first="2027-01-01", last="2031-01-01"), "at most 1100 nights")):
        refused = page.post("/prices/periods/adopt", **data)
        assert refused.status_code == 400 and sentence in shown(refused.text), data
    assert len(page.saved()) == 1 and backend.price_writes == []


def test_all_other_prices_are_saved_as_periods_at_once(page) -> None:
    backend = page.with_defaults(**RATES)
    paint(backend, "2027-08-02", "2027-08-08", "170")
    paint(backend, "2027-09-06", "2027-09-12", "140", "165")
    done = page.post("/prices/periods/adopt-other", days="365", name="From the calendar")
    assert done.status_code == 303 and done.headers["location"] == "/prices"
    assert ("2 periods taken over from the calendar of fake (2026-12-03 to 2027-12-02). Nothing "
            "was written.") in shown(page.get("/prices").text)
    assert page.saved() == [
        ("From the calendar", "2027-08-02", "2027-08-08", "170", None, 2, "date", "calendar"),
        ("From the calendar", "2027-09-06", "2027-09-12", "140", "165", 2, "date", "calendar"),
    ]
    again = page.post("/prices/periods/adopt-other", days="365")
    assert again.status_code == 303
    assert "fake shows no other price between" in shown(page.get("/prices").text)
    assert len(page.saved()) == 2 and backend.price_writes == []


def test_without_an_ordinary_price_the_page_asks_for_it(page) -> None:
    backend = page.backend
    paint(backend, "2026-12-01", "2027-12-31", "100", "120")
    paint(backend, "2027-08-02", "2027-08-08", "170")
    response = page.get("/prices/check?days=300")
    text = shown(response.text)
    assert "The ordinary price of fake is not known here" in text and "Give it with --base" in text
    assert "Ordinary price of a night ( --base )" in text, "the field carries the name"
    assert 'action="/prices/periods/adopt-other"' not in response.text
    refused = page.post("/prices/periods/adopt-other", days="300")
    assert refused.status_code == 400
    assert "The ordinary price of fake is not known here" in shown(refused.text)
    assert page.saved() == []

    given = page.get("/prices/check?days=300&base=100&weekend_base=120")
    text = shown(given.text)
    assert "Ordinary price: 100.00 a night, 120.00 on the nights of Friday and Saturday." in text
    assert "not known" not in text and 'name="base" value="100"' in given.text
    assert given.text.count('action="/prices/periods/adopt"') == 1
    done = page.post("/prices/periods/adopt-other", days="300", base="100", weekend_base="120")
    assert done.status_code == 303
    assert page.saved() == [("", "2027-08-02", "2027-08-08", "170", None, 2, "date", "calendar")]

    for query, sentence in (("base=lots", "The ordinary price 'lots' is not a number"),
                            ("base=0", "The ordinary price must be greater than 0"),
                            ("days=0", "choose between 1 and 1100 nights"),
                            ("days=many", "The number of nights 'many' is not a whole number")):
        wrong = page.get(f"/prices/check?{query}")
        assert wrong.status_code == 400 and sentence in shown(wrong.text), query


# ------------------------------------------------ remove from the calendar


def test_removing_shows_the_changes_and_waits_for_the_typed_word(page) -> None:
    backend = page.summer()
    preview = page.post("/prices/periods/remove", ids="1")
    assert preview.status_code == 200
    text = shown(preview.text)
    assert "Remove from the calendar: nothing has been written yet" in text
    assert "Summer 1 2027-07-05 2027-07-18 14 150.00 180.00 3 date push" in text
    assert "2027-07-05 2027-07-08 4 150.00 100.00 -33.3% 3 2" in text
    assert "2027-07-09 2027-07-10 2 180.00 120.00 -33.3% 3 2" in text
    assert "14 of 14 date(s) would change on fake." in text
    assert "No platform can clear a price through its API." in text
    pending = token(preview.text, "token")
    assert backend.price_writes == [] and len(page.saved()) == 1

    page.post("/prices/periods/remove/apply", token=pending, confirm="yes")
    assert backend.price_writes == [] and len(page.saved()) == 1
    assert "type the word apply to confirm" in shown(page.get("/prices").text)

    done = page.post("/prices/periods/remove/apply", token=pending, confirm="apply")
    assert done.status_code == 303 and done.headers["location"] == "/prices"
    assert [(backend.calendar[day(d)].price, backend.calendar[day(d)].min_stay)
            for d in ("2027-07-08", "2027-07-09", "2027-07-10", "2027-07-11")] == [
        (D("100"), 2), (D("120"), 2), (D("120"), 2), (D("100"), 2)]
    text = shown(page.get("/prices").text)
    assert "14 date(s) written and verified." in text
    assert "1 period taken off the list." in text and "No period is saved yet." in text
    record = page.store.audit_log()[0]
    assert record["action"] == "prices.apply" and record["detail"]["origin"] == "periods.remove"
    assert "Summer" not in str(record["detail"])

    replay = page.post("/prices/periods/remove/apply", token=pending, confirm="apply")
    assert replay.status_code == 400 and "expired" in replay.text, "a token works once"
    assert len(backend.price_writes) == 1


def test_a_preview_of_a_removal_expires(page, monkeypatch) -> None:
    backend = page.summer()
    pending = token(page.post("/prices/periods/remove", ids="1").text, "token")
    monkeypatch.setattr(web_app, "PENDING_TTL_SECONDS", -1)
    late = page.post("/prices/periods/remove/apply", token=pending, confirm="apply")
    assert late.status_code == 400
    assert "this preview has expired; choose the periods again on the page Prices" in late.text
    assert backend.price_writes == [] and len(page.saved()) == 1
    unknown = page.post("/prices/periods/remove/apply", token="made-up", confirm="apply")
    assert unknown.status_code == 400 and backend.price_writes == []
    # A token of the other preview, the one of a file, is none here.
    paint(backend, "2027-09-01", "2027-09-30", "100")
    of_file = token(page.upload(
        "/prices/preview", b"from,to,price\n2027-09-01,2027-09-05,150\n").text, "token")
    monkeypatch.setattr(web_app, "PENDING_TTL_SECONDS", 900)
    crossed = page.post("/prices/periods/remove/apply", token=of_file, confirm="apply")
    assert crossed.status_code == 400 and backend.price_writes == []


def test_a_removal_is_refused_when_the_list_changed_after_the_preview(page) -> None:
    backend = page.summer()
    pending = token(page.post("/prices/periods/remove", ids="1").text, "token")
    # A new saving cuts Summer: the id now stands for fewer nights than were shown.
    page.store.save_periods([period("2027-07-12", "2027-07-18", "160", name="Late summer")],
                            origin="file")
    done = page.post("/prices/periods/remove/apply", token=pending, confirm="apply")
    assert done.status_code == 400
    assert ("The saved periods have changed since this preview, so nothing was written. Choose "
            "them again on the page Prices.") in shown(done.text)
    assert backend.price_writes == [] and len(page.saved()) == 2


def test_a_removal_writes_only_what_its_preview_showed(page) -> None:
    backend = page.summer()
    pending = token(page.post("/prices/periods/remove", ids="1").text, "token")
    backend.defaults = CalendarDefaults(nightly=D("110"), weekend=D("120"), min_stay=(2,) * 7)
    done = page.post("/prices/periods/remove/apply", token=pending, confirm="apply")
    assert done.status_code == 400
    assert "What would be written is no longer what this preview showed" in shown(done.text)
    assert backend.price_writes == [] and len(page.saved()) == 1


def test_a_removal_takes_its_prices_from_the_fields_where_the_platform_has_none(page) -> None:
    backend = page.backend
    paint(backend, "2027-07-01", "2027-07-31", "150", min_stay=3)
    page.store.save_periods([period("2027-07-05", "2027-07-18", "150", name="Summer",
                                    min_stay=3)], origin="push")
    unknown = page.post("/prices/periods/remove", ids="1")
    assert unknown.status_code == 400
    text = shown(unknown.text)
    assert "The ordinary price to write back is not known here." in text
    assert "Give it with --price (and --weekend-price" in text
    assert "Price of a night ( --price )" in text, "the field carries the name"
    assert 'name="token"' not in unknown.text and 'action="/prices/periods/remove"' in unknown.text
    assert 'name="ids" value="1"' in unknown.text

    outside = page.post("/prices/periods/remove", ids="1", price="20")
    assert outside.status_code == 400 and "outside the guard rails 50..500" in shown(outside.text)
    assert 'name="price" value="20"' in outside.text, "the form keeps what was typed"
    both = page.post("/prices/periods/remove", ids="1", price="100", min_stay="2",
                     keep_min_stay="true")
    assert both.status_code == 400 and "not both" in shown(both.text)
    odd = page.post("/prices/periods/remove", ids="1", price="100", min_stay="two")
    assert odd.status_code == 400
    assert "The minimum stay 'two' is not a whole number." in shown(odd.text)
    assert 'action="/prices/periods/remove"' in odd.text, "said with the fields, like the rest"

    preview = page.post("/prices/periods/remove", ids="1", price="100", weekend_price="120")
    assert preview.status_code == 200
    text = shown(preview.text)
    assert "the minimum stay of 14 nights (2027-07-05..2027-07-18) stays as it is" in text
    assert "2027-07-09 2027-07-10 2 150.00 120.00 -20.0% 3 unchanged" in text

    preview = page.post("/prices/periods/remove", ids="1", price="100", weekend_price="120",
                        min_stay="1")
    done = page.post("/prices/periods/remove/apply", token=token(preview.text, "token"),
                     confirm="apply")
    assert done.status_code == 303
    assert [(backend.calendar[day(d)].price, backend.calendar[day(d)].min_stay)
            for d in ("2027-07-08", "2027-07-09")] == [(D("100"), 1), (D("120"), 1)]
    assert backend.calendar[day("2027-07-19")].price == D("150"), "the nights around it stay"
    assert page.saved() == []


def test_a_removal_that_fails_keeps_the_periods(page) -> None:
    backend = page.summer()
    pending = token(page.post("/prices/periods/remove", ids="1").text, "token")

    def refuse(ranges):
        raise WriteError("fake refused the prices (HTTP 422)")

    backend.set_prices = refuse
    failed = page.post("/prices/periods/remove/apply", token=pending, confirm="apply")
    assert failed.status_code == 502
    text = shown(failed.text)
    assert "fake refused the prices (HTTP 422)" in text
    assert "The periods stay on the list." in text and len(page.saved()) == 1


def test_a_removal_with_nothing_to_write_offers_to_forget(page) -> None:
    backend = page.summer()
    paint(backend, "2027-07-05", "2027-07-18", "100", "120")
    preview = page.post("/prices/periods/remove", ids="1")
    assert preview.status_code == 200
    text = shown(preview.text)
    assert "0 of 14 date(s) would change on fake." in text
    assert ("fake already shows the ordinary price on every night, so there is nothing to "
            "write. Forget takes the periods off the list.") in text
    assert 'name="token"' not in preview.text
    assert 'action="/prices/periods/forget"' in preview.text
    assert page.state.pending_removals == {} and len(page.saved()) == 1


def test_a_period_that_is_over_cannot_be_removed_from_the_calendar(page) -> None:
    page.with_defaults(**RATES)
    page.store.save_periods([period("2026-07-05", "2026-07-18", "150", name="Summer")],
                            origin="file")
    preview = page.post("/prices/periods/remove", ids="1")
    assert preview.status_code == 400
    text = shown(preview.text)
    assert "This period lies in the past (the last night is 2026-07-18)" in text
    assert 'name="token"' not in preview.text and len(page.saved()) == 1


def test_removal_on_a_platform_that_cannot_write_prices_is_a_clear_page(page) -> None:
    page.state.backend = FakeBackend(set_prices=False)
    page.store.save_periods([period("2027-07-05", "2027-07-18", "150", name="Summer")],
                            origin="file")
    refused = page.post("/prices/periods/remove", ids="1", price="100")
    assert refused.status_code == 501 and "writing prices: not supported by fake" in refused.text
