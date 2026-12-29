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
    """A platform on which nights can be blocked and opened, and which says why a night
    is closed."""

    def __init__(self, **caps) -> None:
        super().__init__(**caps)
        self.changes: list[tuple[list[date], bool]] = []
        self.refuse: BackendError | None = None
        self.stays_closed: set[date] = set()  # closed again by a setting of the platform
        self.listings = 0  # how often the stays were asked

    def close(self, first: str, last: str, reason: str | None) -> None:
        for night in self.calendar.values():
            if day(first) <= night.day <= day(last):
                self.calendar[night.day] = night.model_copy(
                    update={"available": False, "reason": reason})

    def list_reservations(self, start, end, *, modified_since=None):
        self.listings += 1
        return super().list_reservations(start, end, modified_since=modified_since)

    def get_availability(self, start: date, end: date) -> list[CalendarDay]:
        return self.get_calendar(start, end)

    def set_availability(self, days: list[date], available: bool) -> None:
        self.changes.append((list(days), available))
        if self.refuse is not None:
            raise self.refuse
        for night in days:
            if available and night in self.stays_closed:
                continue
            self.calendar[night] = self.calendar[night].model_copy(
                update={"available": available, "reason": None if available else "blocked"})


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
    return [f"{run} {run.reason}".strip() for run in found]


# -------------------------------------------------------------------------- service


def test_the_closed_nights_are_listed_by_reason() -> None:
    store = Store(":memory:")
    found = availability.read(platform(), store, FIRST, LAST)
    assert spans(found) == [
        "2027-07-03..2027-07-05 blocked", "2027-07-08..2027-07-10 reserved",
        "2027-07-12 closed", "2027-07-15..2027-07-16 blocked"]
    assert [run.nights for run in found] == [3, 3, 1, 2]
    # A reading of the calendar: its prices are kept in the history.
    assert len(store.price_history("fake")) == 20
    with pytest.raises(RentalkitError, match="before the first"):
        availability.read(platform(), store, LAST, FIRST)


def test_a_platform_that_gives_no_reason_is_read_with_its_stays() -> None:
    """A closed night in a stay is reserved; the stays are asked from the platform."""
    store = Store(":memory:")
    backend = Opening()
    backend.set_calendar(FIRST, LAST, "100")
    backend.close("2027-07-03", "2027-07-08", None)
    backend.reservations = [
        make_reservation("1", arrival=day("2027-07-05"), departure=day("2027-07-07")),
        make_reservation("2", "HMSYNTH002", arrival=day("2027-07-08"),
                         departure=day("2027-07-09"), status=ReservationStatus.cancelled)]
    assert spans(availability.read(backend, store, FIRST, LAST)) == [
        "2027-07-03..2027-07-04 closed", "2027-07-05..2027-07-06 reserved",
        "2027-07-07..2027-07-08 closed"]
    plan = availability.make_plan(backend, store, FIRST, LAST, today=TODAY)
    # The stay is not stored here: it was listed by the platform for the plan.
    assert store.reservations() == [] and backend.listings == 2
    assert spans(plan.to_change) == ["2027-07-03..2027-07-04", "2027-07-07..2027-07-08"]
    assert plan.reserved == (day("2027-07-05"), day("2027-07-06"))
    done = availability.apply_plan(backend, store, plan, sleep=lambda _: None)
    assert done.verified and backend.calendar[day("2027-07-05")].available is False


def test_only_nights_in_no_stay_are_planned_for_opening() -> None:
    store = Store(":memory:")
    backend = platform()
    plan = availability.make_plan(backend, store, FIRST, LAST, today=TODAY)
    assert plan.available and plan.verb == "open"
    assert spans(plan.to_change) == ["2027-07-03..2027-07-05", "2027-07-12",
                                     "2027-07-15..2027-07-16"]
    assert len(plan.reserved) == 3 and plan.already == 11 and plan.unknown == 0
    assert plan.notes == ["3 night(s) are reserved, and stay closed (2027-07-08..2027-07-10)."]
    assert backend.changes == [] and store.audit_log() == []


def test_a_blocked_night_in_a_stay_is_left_alone() -> None:
    store = Store(":memory:")
    store.upsert_reservations([
        make_reservation("1", arrival=day("2027-07-04"), departure=day("2027-07-06"),
                         status=ReservationStatus.blocked),
        make_reservation("2", "HMSYNTH002", arrival=day("2027-07-15"),
                         departure=day("2027-07-17"), status=ReservationStatus.cancelled)])
    backend = platform()
    # A booking the platform knows and this store does not yet.
    backend.reservations = [make_reservation("3", "HMSYNTH003", arrival=day("2027-07-12"),
                                             departure=day("2027-07-13"))]
    plan = availability.make_plan(backend, store, FIRST, LAST, today=TODAY)
    # The stored stay holds the 4th and the 5th; the cancelled one holds no night.
    assert spans(plan.to_change) == ["2027-07-03", "2027-07-15..2027-07-16"]
    assert plan.in_a_stay == (day("2027-07-04"), day("2027-07-05"))
    assert day("2027-07-12") in plan.reserved
    assert "blocked on the calendar but lie in a stay" in " ".join(plan.notes)


def test_what_cannot_be_changed_is_refused_in_the_plan() -> None:
    store = Store(":memory:")
    with pytest.raises(NotSupportedError, match="blocking and opening nights"):
        availability.make_plan(platform(FakeBackend), store, FIRST, LAST, today=TODAY)
    with pytest.raises(RentalkitError, match="in the past"):
        availability.make_plan(platform(), store, day("2026-12-01"), LAST, today=TODAY)
    with pytest.raises(RentalkitError, match="before the first"):
        availability.make_plan(platform(), store, LAST, FIRST, today=TODAY)
    limited = Opening(price_horizon_days=100)
    with pytest.raises(RentalkitError, match="up to 100 days ahead"):
        availability.make_plan(limited, store, FIRST, LAST, today=TODAY)
    nothing = availability.make_plan(platform(), store, day("2027-07-08"), day("2027-07-10"),
                                     today=TODAY)
    with pytest.raises(RentalkitError, match="no night to open"):
        availability.apply_plan(platform(), store, nothing)
    # The stays cannot be asked: no plan, so nothing can be opened by mistake.
    broken = platform()
    broken.list_reservations = lambda *a, **k: (_ for _ in ()).throw(BackendError("HTTP 502"))
    with pytest.raises(BackendError, match="HTTP 502"):
        availability.make_plan(broken, store, FIRST, LAST, today=TODAY)


def test_opening_writes_checks_and_records() -> None:
    store = Store(":memory:")
    backend = platform()
    plan = availability.make_plan(backend, store, FIRST, day("2027-07-06"), today=TODAY)
    done = availability.apply_plan(backend, store, plan, sleep=lambda _: None)
    assert backend.changes == [
        ([day("2027-07-03"), day("2027-07-04"), day("2027-07-05")], True)]
    assert done.verified and done.unchanged == [] and done.problem is None
    record = store.audit_log()[0]
    assert record["action"] == "calendar.open" and record["id"] == done.audit_id
    assert record["detail"] == {
        "nights": [["2027-07-03", "2027-07-05"]], "count": 3, "available": True,
        "write_error": None, "read_error": None, "verified": True, "unchanged": []}
    assert "3 night(s) opened on fake and checked" in availability.outcome("fake", plan, done)
    # The price and the minimum stay of the nights are as they were, the rest is untouched.
    assert backend.calendar[day("2027-07-04")] == CalendarDay(
        day=day("2027-07-04"), price=Decimal("100"), min_stay=2, available=True)
    assert spans(availability.read(backend, store, FIRST, LAST)) == [
        "2027-07-08..2027-07-10 reserved", "2027-07-12 closed",
        "2027-07-15..2027-07-16 blocked"]


def test_blocking_closes_only_the_nights_that_are_open() -> None:
    store = Store(":memory:")
    backend = platform()
    plan = availability.make_plan(backend, store, FIRST, day("2027-07-09"), today=TODAY,
                                  available=False)
    assert not plan.available and plan.verb == "block" and plan.notes == []
    assert spans(plan.to_change) == ["2027-07-01..2027-07-02", "2027-07-06..2027-07-07"]
    assert plan.already == 5 and backend.listings == 0
    done = availability.apply_plan(backend, store, plan, sleep=lambda _: None)
    assert done.verified and backend.changes[0][1] is False
    record = store.audit_log()[0]
    assert record["action"] == "calendar.block" and record["detail"]["available"] is False
    assert "4 night(s) blocked on fake and checked" in availability.outcome("fake", plan, done)
    assert spans(availability.read(backend, store, FIRST, day("2027-07-09"))) == [
        "2027-07-01..2027-07-07 blocked", "2027-07-08..2027-07-09 reserved"]
    assert backend.calendar[day("2027-07-01")].price == Decimal("100")
    # And they open again.
    back = availability.make_plan(backend, store, FIRST, day("2027-07-02"), today=TODAY)
    assert availability.apply_plan(backend, store, back, sleep=lambda _: None).verified
    assert backend.calendar[day("2027-07-01")].available is True


def test_a_night_the_platform_closes_again_is_named() -> None:
    store = Store(":memory:")
    backend = Opening(write_settle_seconds=10)
    backend.set_calendar(FIRST, LAST, "100")
    backend.close("2027-07-03", "2027-07-05", "blocked")
    backend.stays_closed = {day("2027-07-05")}
    plan = availability.make_plan(backend, store, FIRST, LAST, today=TODAY)
    pauses: list[float] = []
    done = availability.apply_plan(backend, store, plan, sleep=pauses.append)
    assert not done.verified and spans(done.unchanged) == ["2027-07-05"]
    assert sum(pauses) == 10 == done.waited
    said = availability.outcome("fake", plan, done)
    assert "1 still show as closed after 10 s (2027-07-05)" in said and "a setting" in said
    detail = store.audit_log()[0]["detail"]
    assert detail["verified"] is False and detail["unchanged"] == [["2027-07-05", "2027-07-05"]]


def test_a_refused_write_is_recorded_and_raised() -> None:
    store = Store(":memory:")
    backend = platform()
    backend.refuse = BackendError("fake answered HTTP 422")
    plan = availability.make_plan(backend, store, FIRST, LAST, today=TODAY)
    with pytest.raises(WriteError, match=r"fake answered HTTP 422\. Audit record #1\."):
        availability.apply_plan(backend, store, plan, sleep=lambda _: None)
    detail = store.audit_log()[0]["detail"]
    assert detail["write_error"] == "fake answered HTTP 422" and detail["verified"] is False
    assert len(detail["unchanged"]) == 3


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
    assert "2027-07-08 2027-07-10 3 reserved" in said and "2027-07-12 2027-07-12 1 closed" in said
    assert "6 nights that can be opened. To open some of them" in said
    only = flat(run("calendar", "closed", "--blocked", "--from", "2027-07-01",
                    "--to", "2027-07-10").output)
    assert "blocked" in only and "reserved" not in only and "2027-07-15" not in only
    assert "No closed night on beds24 from 2027-07-18 to 2027-07-18" in flat(
        run("calendar", "closed", "--from", "2027-07-18", "--days", "1").output)
    assert env.changes == []


def test_the_command_opens_only_after_the_word(env) -> None:
    dry = run("calendar", "open", "--from", "2027-07-01", "--to", "2027-07-10")
    assert dry.exit_code == 0, dry.output
    said = flat(dry.output)
    assert "2027-07-03 2027-07-05 3" in said and "3 night(s) are reserved, and stay closed" in said
    assert "Dry run: nothing was changed" in said and env.changes == []
    cancelled = run("calendar", "open", "--from", "2027-07-01", "--to", "2027-07-10",
                    "--apply", input="yes\n")
    assert cancelled.exit_code == 1 and "Cancelled" in cancelled.output and env.changes == []
    done = run("calendar", "open", "--from", "2027-07-01", "--to", "2027-07-10",
               "--apply", input="open\n")
    assert done.exit_code == 0, done.output
    assert "3 night(s) opened on beds24 and checked" in flat(done.output)
    assert len(env.changes) == 1 and len(env.changes[0][0]) == 3
    again = run("calendar", "open", "--from", "2027-07-03")
    assert again.exit_code == 0
    assert "No night to open from 2027-07-03 to 2027-07-03: 1 night can be booked" in flat(
        again.output)


def test_the_command_blocks_only_after_the_word(env) -> None:
    dry = run("calendar", "block", "--from", "2027-07-01", "--to", "2027-07-04")
    assert dry.exit_code == 0, dry.output
    said = flat(dry.output)
    assert "Nights to block on beds24" in said and "2027-07-01 2027-07-02 2" in said
    assert "Dry run: nothing was changed. Re-run with --apply to block" in said
    assert env.changes == []
    wrong = run("calendar", "block", "--from", "2027-07-01", "--to", "2027-07-04",
                "--apply", input="open\n")
    assert wrong.exit_code == 1 and env.changes == []
    done = run("calendar", "block", "--from", "2027-07-01", "--to", "2027-07-04",
               "--apply", input="block\n")
    assert done.exit_code == 0, done.output
    assert "2 night(s) blocked on beds24 and checked" in flat(done.output)
    assert env.changes == [([day("2027-07-01"), day("2027-07-02")], False)]
    again = flat(run("calendar", "block", "--from", "2027-07-01").output)
    assert "No night to block from 2027-07-01 to 2027-07-01: 1 night cannot be booked" in again


def test_the_command_says_what_the_platform_cannot_do(env, monkeypatch) -> None:
    plain = platform(FakeBackend, name="beds24")
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: plain)
    for command in ("open", "block"):
        result = run("calendar", command, "--from", "2027-07-03")
        assert result.exit_code == 1
        assert "blocking and opening nights: not supported by beds24" in flat(result.output)
    assert "set_availability no" in flat(run("backend", "info").output)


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
    assert 'href="/calendar/closed"' in page.client.get("/prices").text
    said = page.shown("/calendar/closed")
    assert "6 night(s) are blocked or closed and in no stay" in said
    assert "2027-07-03 2027-07-05 3 blocked Open…" in said
    assert "2027-07-08 2027-07-10 3 reserved 2027-07-12" in said  # no button for these
    assert "2027-07-12 2027-07-12 1 closed Open…" in said
    assert "No closed night in the next 30 nights" in page.shown("/calendar/closed?days=30")
    assert page.client.get("/calendar/closed?days=0").status_code == 400
    assert page.state.backend.changes == []


def test_the_page_opens_after_a_preview_and_the_word(page) -> None:
    backend = page.state.backend
    span = {"start": "2027-07-01", "end": "2027-07-10", "action": "open"}
    assert page.client.post("/calendar/closed/preview", data=span).status_code == 403
    preview = page.client.post("/calendar/closed/preview", data={"csrf": page.csrf, **span})
    said = page.said(preview)
    assert "Open nights: nothing has been changed yet" in said
    assert "3 night(s) would be opened on fake" in said
    assert "3 night(s) are reserved, and stay closed" in said and backend.changes == []
    unsure = page.client.post("/calendar/closed/apply",
                              data={"csrf": page.csrf, "confirm": "yes", **span})
    assert unsure.status_code == 303 and backend.changes == []
    assert "type the word open" in page.shown("/calendar/closed")
    assert page.client.post("/calendar/closed/apply",
                            data={"confirm": "open", **span}).status_code == 403
    done = page.client.post("/calendar/closed/apply",
                            data={"csrf": page.csrf, "confirm": "open", **span})
    assert done.status_code == 303 and done.headers["location"] == "/calendar/closed"
    said = page.shown("/calendar/closed")
    assert "3 night(s) opened on fake and checked" in said and "2027-07-03" not in said
    assert len(backend.changes) == 1
    assert page.store.audit_log()[0]["action"] == "calendar.open"
    # A second time there is nothing left to open.
    page.client.post("/calendar/closed/apply", data={"csrf": page.csrf, "confirm": "open", **span})
    assert "no night of this span is left to open" in page.shown("/calendar/closed")
    assert len(backend.changes) == 1


def test_the_page_blocks_after_a_preview_and_the_word(page) -> None:
    backend = page.state.backend
    span = {"start": "2027-07-01", "end": "2027-07-04", "action": "block"}
    said = page.said(page.client.post("/calendar/closed/preview",
                                      data={"csrf": page.csrf, **span}))
    assert "Block nights: nothing has been changed yet" in said
    assert "2 night(s) would be blocked on fake" in said and backend.changes == []
    # The word of the other action does not do it.
    page.client.post("/calendar/closed/apply", data={"csrf": page.csrf, "confirm": "open", **span})
    assert backend.changes == [] and "type the word block" in page.shown("/calendar/closed")
    done = page.client.post("/calendar/closed/apply",
                            data={"csrf": page.csrf, "confirm": "block", **span})
    assert done.status_code == 303
    said = page.shown("/calendar/closed")
    assert "2 night(s) blocked on fake and checked" in said
    assert "2027-07-01 2027-07-05 5 blocked" in said
    assert page.store.audit_log()[0]["action"] == "calendar.block"
    odd = page.client.post("/calendar/closed/preview",
                           data={"csrf": page.csrf, "start": "2027-07-01", "action": "wipe"})
    assert odd.status_code == 400


def test_the_page_without_a_way_to_change(page) -> None:
    page.state.backend = platform(FakeBackend)
    said = page.shown("/calendar/closed")
    assert "Blocking and opening nights is not supported by fake" in said
    refused = page.client.post("/calendar/closed/preview",
                               data={"csrf": page.csrf, "start": "2027-07-03"})
    assert refused.status_code == 501
    assert page.client.post("/calendar/closed/preview",
                            data={"csrf": page.csrf, "start": ""}).status_code == 400


def test_the_closed_nights_ask_for_a_login(page) -> None:
    fresh = TestClient(page.client.app, follow_redirects=False)
    assert fresh.get("/calendar/closed").status_code in (303, 401)


def test_the_earlier_address_of_the_page_leads_to_the_new_one(page) -> None:
    """The page moved from Prices to Calendar; a bookmark of the old address still works."""
    moved = page.client.get("/prices/closed?days=30")
    assert moved.status_code == 303 and moved.headers["location"] == "/calendar/closed?days=30"
    assert page.client.get("/prices/closed").headers["location"] == "/calendar/closed"
    menu = page.client.get("/calendar/closed").text
    assert ('<a href="/calendar/closed" class="on" aria-current="page">Open &amp; block dates</a>'
            in menu)
    assert '<a href="/calendar">Calendar</a>' in menu and '<a href="/prices">Prices</a>' in menu



def test_the_nights_are_chosen_on_a_month(page) -> None:
    """A first click chooses the first night, a second the last; a reserved night cannot
    be chosen, and the form is filled in with what was chosen."""
    text = page.client.get("/calendar/closed?month=2027-07").text
    said = page.said(page.client.get("/calendar/closed?month=2027-07"))
    assert "Open & block dates" in said and "July 2027" in said
    assert "Click the first night on the month, then the last one." in said
    # 3..5 blocked, 8..10 reserved by the platform, 12 closed, 15..16 blocked, the rest open.
    assert 'href="/calendar/closed?start=2027-07-03&amp;month=2027-07#choose"' in text
    assert "start=2027-07-08" not in text and 'class="is-reserved"' in text
    first = page.client.get("/calendar/closed?month=2027-07&start=2027-07-03").text
    assert 'class="is-blocked chosen can"' in first
    assert 'name="start" min="2026-12-03" value="2027-07-03"' in first
    assert '<option value="open" selected>Open</option>' in first  # a blocked night first
    second = 'href="/calendar/closed?start=2027-07-03&amp;end=2027-07-05&amp;month=2027-07#choose"'
    anew = 'href="/calendar/closed?start=2027-07-01&amp;month=2027-07#choose"'  # an earlier night
    assert second in first and anew in first
    both = page.said(page.client.get("/calendar/closed?start=2027-07-01&end=2027-07-04"))
    assert "Chosen: Thu 1 Jul 2027 to Sun 4 Jul 2027 (4 night(s))." in both
    chosen = page.client.get("/calendar/closed?start=2027-07-01&end=2027-07-04").text
    assert chosen.count('chosen can"') == 4
    assert '<option value="block" selected>Block</option>' in chosen
    # An end before the start is left out.
    odd = page.said(page.client.get("/calendar/closed?start=2027-07-04&end=2027-07-01"))
    assert "First night: Sun 4 Jul 2027." in odd
    assert page.client.get("/calendar/closed?start=July").status_code == 400
