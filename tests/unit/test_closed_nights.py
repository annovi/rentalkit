"""The nights that cannot be booked, and opening the blocked ones: the service, the
command line (`rentalkit calendar`) and the page *Closed nights*. All values are invented.
Today is pinned to Thursday 3 December 2026.
"""

from __future__ import annotations

import html
import re
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import Config
from rentalkit.errors import BackendError, NotSupportedError, RentalkitError, WriteError
from rentalkit.models import CalendarDay, ReservationStatus
from rentalkit.secrets import MemorySecrets
from rentalkit.services import availability, idscan
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import FakeBackend, make_reservation

TODAY = date(2026, 12, 3)
PASSWORD = "correct horse battery"
runner = CliRunner()


def day(text: str) -> date:
    return date.fromisoformat(text)


FIRST, LAST = day("2027-07-01"), day("2027-07-20")


class Opening(FakeBackend):
    """A platform whose blocked nights can be opened."""

    def __init__(self, **caps) -> None:
        super().__init__(**caps)
        self.opened: list[list[date]] = []
        self.refuse: BackendError | None = None
        self.stays_closed: set[date] = set()  # closed again by a setting of the platform

    def close(self, first: str, last: str, reason: str | None) -> None:
        for night in self.calendar.values():
            if day(first) <= night.day <= day(last):
                self.calendar[night.day] = night.model_copy(
                    update={"available": False, "reason": reason})

    def open_nights(self, days: list[date]) -> None:
        self.opened.append(list(days))
        if self.refuse is not None:
            raise self.refuse
        for night in days:
            if night not in self.stays_closed:
                self.calendar[night] = self.calendar[night].model_copy(
                    update={"available": True, "reason": None})


def platform(kind: type[FakeBackend] = Opening, name: str = "fake") -> FakeBackend:
    backend = kind()
    backend.name = name
    backend.set_calendar(FIRST, LAST, "100")
    if isinstance(backend, Opening):
        backend.close("2027-07-03", "2027-07-05", "blocked")
        backend.close("2027-07-08", "2027-07-10", "reserved")
        backend.close("2027-07-12", "2027-07-12", None)
        backend.close("2027-07-15", "2027-07-16", "blocked")
    return backend


def spans(found) -> list[str]:
    return [f"{run} {run.reason}" for run in found]


# -------------------------------------------------------------------------- service


def test_the_closed_nights_are_listed_by_reason() -> None:
    store = Store(":memory:")
    found = availability.read(platform(), store, FIRST, LAST)
    assert spans(found) == [
        "2027-07-03..2027-07-05 blocked", "2027-07-08..2027-07-10 reserved",
        "2027-07-12 not said", "2027-07-15..2027-07-16 blocked"]
    assert [run.nights for run in found] == [3, 3, 1, 2]
    # A reading of the calendar: its prices are kept in the history.
    assert len(store.price_history("fake")) == 20
    with pytest.raises(RentalkitError, match="before the first"):
        availability.read(platform(), store, LAST, FIRST)


def test_only_blocked_nights_are_planned() -> None:
    store = Store(":memory:")
    backend = platform()
    plan = availability.make_plan(backend, store, FIRST, LAST, today=TODAY)
    assert spans(plan.to_open) == ["2027-07-03..2027-07-05 blocked",
                                   "2027-07-15..2027-07-16 blocked"]
    assert len(plan.reserved) == 3 and plan.unsaid == (day("2027-07-12"),)
    assert plan.open_already == 11 and plan.unknown == 0
    notes = " ".join(plan.notes)
    assert "3 night(s) are reserved, and stay closed (2027-07-08..2027-07-10)" in notes
    assert "1 night(s) are closed without a reason given" in notes
    assert backend.opened == [] and store.audit_log() == []


def test_a_blocked_night_in_a_stored_stay_is_left_alone() -> None:
    store = Store(":memory:")
    store.upsert_reservations([
        make_reservation("1", arrival=day("2027-07-04"), departure=day("2027-07-06"),
                         status=ReservationStatus.blocked),
        make_reservation("2", "HMSYNTH002", arrival=day("2027-07-15"),
                         departure=day("2027-07-17"), status=ReservationStatus.cancelled)])
    plan = availability.make_plan(platform(), store, FIRST, LAST, today=TODAY)
    # The stay holds the nights of the 4th and the 5th; the cancelled one holds none.
    assert spans(plan.to_open) == ["2027-07-03 blocked", "2027-07-15..2027-07-16 blocked"]
    assert plan.in_a_stay == (day("2027-07-04"), day("2027-07-05"))
    assert "in a stay stored here" in " ".join(plan.notes)


def test_what_cannot_be_opened_is_refused_in_the_plan() -> None:
    store = Store(":memory:")
    with pytest.raises(NotSupportedError, match="opening blocked nights"):
        availability.make_plan(platform(FakeBackend), store, FIRST, LAST, today=TODAY)
    with pytest.raises(RentalkitError, match="in the past"):
        availability.make_plan(platform(), store, day("2026-12-01"), LAST, today=TODAY)
    with pytest.raises(RentalkitError, match="before the first"):
        availability.make_plan(platform(), store, LAST, FIRST, today=TODAY)
    limited = Opening(price_horizon_days=100)
    with pytest.raises(RentalkitError, match="up to 100 days ahead"):
        availability.make_plan(limited, store, FIRST, LAST, today=TODAY)
    nothing = availability.make_plan(platform(), store, day("2027-07-08"), day("2027-07-12"),
                                     today=TODAY)
    with pytest.raises(RentalkitError, match="no blocked night"):
        availability.apply_plan(platform(), store, nothing)


def test_opening_writes_checks_and_records() -> None:
    store = Store(":memory:")
    backend = platform()
    plan = availability.make_plan(backend, store, FIRST, day("2027-07-06"), today=TODAY)
    done = availability.apply_plan(backend, store, plan, sleep=lambda _: None)
    assert backend.opened == [[day("2027-07-03"), day("2027-07-04"), day("2027-07-05")]]
    assert done.verified and done.still_closed == [] and done.problem is None
    record = store.audit_log()[0]
    assert record["action"] == "calendar.open" and record["id"] == done.audit_id
    assert record["detail"] == {
        "nights": [["2027-07-03", "2027-07-05", "blocked"]], "count": 3,
        "write_error": None, "read_error": None, "verified": True, "still_closed": []}
    assert "3 night(s) opened on fake and checked" in availability.outcome("fake", plan, done)
    # The price and the minimum stay of the nights are as they were, the rest is untouched.
    assert backend.calendar[day("2027-07-04")] == CalendarDay(
        day=day("2027-07-04"), price=Decimal("100"), min_stay=2, available=True)
    assert spans(availability.read(backend, store, FIRST, LAST)) == [
        "2027-07-08..2027-07-10 reserved", "2027-07-12 not said",
        "2027-07-15..2027-07-16 blocked"]


def test_a_night_the_platform_closes_again_is_named() -> None:
    store = Store(":memory:")
    backend = Opening(write_settle_seconds=10)
    backend.set_calendar(FIRST, LAST, "100")
    backend.close("2027-07-03", "2027-07-05", "blocked")
    backend.stays_closed = {day("2027-07-05")}
    plan = availability.make_plan(backend, store, FIRST, LAST, today=TODAY)
    pauses: list[float] = []
    done = availability.apply_plan(backend, store, plan, sleep=pauses.append)
    assert not done.verified and spans(done.still_closed) == ["2027-07-05 blocked"]
    assert sum(pauses) == 10 == done.waited
    said = availability.outcome("fake", plan, done)
    assert "1 still show as closed after 10 s (2027-07-05)" in said and "a setting" in said
    detail = store.audit_log()[0]["detail"]
    assert detail["verified"] is False
    assert detail["still_closed"] == [["2027-07-05", "2027-07-05", "blocked"]]


def test_a_refused_write_is_recorded_and_raised() -> None:
    store = Store(":memory:")
    backend = platform()
    backend.refuse = BackendError("fake answered HTTP 422")
    plan = availability.make_plan(backend, store, FIRST, LAST, today=TODAY)
    with pytest.raises(WriteError, match=r"fake answered HTTP 422\. Audit record #1\."):
        availability.apply_plan(backend, store, plan, sleep=lambda _: None)
    detail = store.audit_log()[0]["detail"]
    assert detail["write_error"] == "fake answered HTTP 422" and detail["verified"] is False
    assert len(detail["still_closed"]) == 2


# --------------------------------------------------------------------- command line


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "250")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    backend = platform(name="beds24")
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: MemorySecrets())
    return backend


def run(*args: str, input: str | None = None):
    return runner.invoke(cli.app, list(args), input=input)


def flat(text: str) -> str:
    return " ".join(re.sub(r"[│┃┏┓┗┛━┡┩└┘─╇┳┻╈┴╭╮╰╯]", " ", text).split())


def test_the_command_lists_the_closed_nights(env) -> None:
    result = run("calendar", "closed")
    assert result.exit_code == 0, result.output
    said = flat(result.output)
    assert "Closed nights on beds24, 2026-12-03 to 2027-12-02" in said
    assert "2027-07-03 2027-07-05 3 blocked" in said
    assert "2027-07-08 2027-07-10 3 reserved" in said and "2027-07-12 2027-07-12 1 not said" in said
    assert "5 blocked nights. To open some of them" in said
    only = flat(run("calendar", "closed", "--blocked", "--from", "2027-07-01",
                    "--to", "2027-07-10").output)
    assert "blocked" in only and "reserved" not in only and "2027-07-15" not in only
    assert "No closed night on beds24 from 2027-07-18 to 2027-07-18" in flat(
        run("calendar", "closed", "--from", "2027-07-18", "--days", "1").output)
    assert env.opened == []


def test_the_command_opens_only_after_the_word(env) -> None:
    dry = run("calendar", "open", "--from", "2027-07-01", "--to", "2027-07-10")
    assert dry.exit_code == 0, dry.output
    said = flat(dry.output)
    assert "2027-07-03 2027-07-05 3" in said and "3 night(s) are reserved, and stay closed" in said
    assert "Dry run: nothing was changed" in said and env.opened == []
    cancelled = run("calendar", "open", "--from", "2027-07-01", "--to", "2027-07-10",
                    "--apply", input="yes\n")
    assert cancelled.exit_code == 1 and "Cancelled" in cancelled.output and env.opened == []
    done = run("calendar", "open", "--from", "2027-07-01", "--to", "2027-07-10",
               "--apply", input="open\n")
    assert done.exit_code == 0, done.output
    assert "3 night(s) opened on beds24 and checked" in flat(done.output)
    assert len(env.opened) == 1 and len(env.opened[0]) == 3
    again = run("calendar", "open", "--from", "2027-07-03")
    assert again.exit_code == 0
    assert "No blocked night to open from 2027-07-03 to 2027-07-03: 1 night can be booked" in flat(
        again.output)


def test_the_command_says_what_the_platform_cannot_do(env, monkeypatch) -> None:
    plain = platform(FakeBackend, name="beds24")
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: plain)
    result = run("calendar", "open", "--from", "2027-07-03")
    assert result.exit_code == 1
    assert "opening blocked nights: not supported by beds24" in flat(result.output)
    assert "open_nights no" in flat(run("backend", "info").output)


# ------------------------------------------------------------------------------ page


class Page:
    def __init__(self, client: TestClient, state: WebState, csrf: str) -> None:
        self.client, self.state, self.csrf = client, state, csrf

    @property
    def store(self) -> Store:
        return self.state.open_store()

    def said(self, response) -> str:
        assert response.status_code == 200, response.text
        body = response.text[response.text.index("<main"):]
        return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", body)).split())

    def shown(self, path: str) -> str:
        return self.said(self.client.get(path))


def token(text: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', text)
    assert match, "no field csrf on the page"
    return match.group(1)


@pytest.fixture
def page(tmp_path, monkeypatch) -> Page:
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    state = WebState(config, secrets, platform())
    client = TestClient(create_app(state), follow_redirects=False)
    response = client.post("/login", data={"csrf": token(client.get("/login").text),
                                           "password": PASSWORD})
    assert response.status_code == 303
    return Page(client, state, token(client.get("/").text))


def test_the_page_lists_the_closed_nights(page) -> None:
    assert 'href="/prices/closed"' in page.client.get("/prices").text
    said = page.shown("/prices/closed")
    assert "5 blocked night(s)" in said
    assert "2027-07-03 2027-07-05 3 blocked Open…" in said
    assert "2027-07-08 2027-07-10 3 reserved 2027-07-12" in said  # no button for these
    assert "No closed night in the next 30 nights" in page.shown("/prices/closed?days=30")
    assert page.client.get("/prices/closed?days=0").status_code == 400
    assert page.state.backend.opened == []


def test_the_page_opens_after_a_preview_and_the_word(page) -> None:
    backend = page.state.backend
    span = {"start": "2027-07-01", "end": "2027-07-10"}
    assert page.client.post("/prices/closed/preview", data=span).status_code == 403
    preview = page.client.post("/prices/closed/preview", data={"csrf": page.csrf, **span})
    said = page.said(preview)
    assert "nothing has been changed yet" in said
    assert "3 blocked night(s) would be opened on fake" in said
    assert "3 night(s) are reserved, and stay closed" in said and backend.opened == []
    unsure = page.client.post("/prices/closed/open",
                              data={"csrf": page.csrf, "confirm": "yes", **span})
    assert unsure.status_code == 303 and backend.opened == []
    assert "type the word open" in page.shown("/prices/closed")
    assert page.client.post("/prices/closed/open",
                            data={"confirm": "open", **span}).status_code == 403
    done = page.client.post("/prices/closed/open",
                            data={"csrf": page.csrf, "confirm": "open", **span})
    assert done.status_code == 303 and done.headers["location"] == "/prices/closed"
    said = page.shown("/prices/closed")
    assert "3 night(s) opened on fake and checked" in said and "2027-07-03" not in said
    assert len(backend.opened) == 1
    assert page.store.audit_log()[0]["action"] == "calendar.open"
    # A second time there is nothing left to open.
    page.client.post("/prices/closed/open", data={"csrf": page.csrf, "confirm": "open", **span})
    assert "no night of this span is blocked any more" in page.shown("/prices/closed")
    assert len(backend.opened) == 1


def test_the_page_without_a_way_to_open(page) -> None:
    page.state.backend = platform(FakeBackend)
    said = page.shown("/prices/closed")
    assert "Opening blocked nights is not supported by fake" in said
    refused = page.client.post("/prices/closed/preview",
                               data={"csrf": page.csrf, "start": "2027-07-03"})
    assert refused.status_code == 501
    assert page.client.post("/prices/closed/preview",
                            data={"csrf": page.csrf, "start": ""}).status_code == 400


def test_the_closed_nights_ask_for_a_login(page) -> None:
    fresh = TestClient(page.client.app, follow_redirects=False)
    assert fresh.get("/prices/closed").status_code in (303, 401)
