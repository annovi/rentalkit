"""The stays calendar for another program (a thermostat, say): what it holds, at which
hours, what it never says of a stay, and the key of its address. All values are
invented."""

from __future__ import annotations

from datetime import UTC, date, datetime, time

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import DEFAULT_CONFIG_TOML, Config
from rentalkit.errors import ConfigError
from rentalkit.models import ReservationStatus
from rentalkit.secrets import MemorySecrets
from rentalkit.services import feed, idscan
from rentalkit.store import Store
from rentalkit.web import WebState, create_app
from tests.fakes import FakeBackend, make_reservation

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
runner = CliRunner()


def day(text: str) -> date:
    return date.fromisoformat(text)


def config(tmp_path, **extra) -> Config:
    return Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                  templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                  assistant={"house_info": tmp_path / "house_info.md"},
                  property_timezone="Europe/Rome", **extra)


def stored(store: Store) -> Store:
    store.upsert_reservations([
        # Left nine days ago: before the week the calendar looks back.
        make_reservation("1", "HMSYNTH001", arrival=day("2026-12-16"),
                         departure=day("2026-12-20"), name="Ada Example"),
        # In the house now, three adults and a child.
        make_reservation("2", "HMSYNTH002", arrival=day("2026-12-26"),
                         departure=day("2027-01-02"), name="Bea Sample", adults=3,
                         children=1),
        # A request, and a stay that was cancelled: neither holds the house.
        make_reservation("3", "HMSYNTH003", arrival=day("2027-01-10"),
                         departure=day("2027-01-12"), name="Cy Request",
                         status=ReservationStatus.request),
        make_reservation("4", "HMSYNTH004", arrival=day("2027-01-20"),
                         departure=day("2027-01-23"), name="Dora Gone",
                         status=ReservationStatus.cancelled),
        # In summer, when Rome is two hours ahead of UTC; one adult.
        make_reservation("5", "HMSYNTH005", arrival=day("2027-07-02"),
                         departure=day("2027-07-05"), name="Eve Single", adults=1),
    ])
    return store


def events(text: str) -> list[dict[str, str]]:
    found, current = [], None
    for line in text.split("\r\n"):
        if line == "BEGIN:VEVENT":
            current = {}
        elif line == "END:VEVENT":
            found.append(current)
            current = None
        elif current is not None and ":" in line:
            name, value = line.split(":", 1)
            current[name] = value
    return found


# -------------------------------------------------------------------------- calendar


def test_the_confirmed_stays_from_check_in_to_check_out_at_the_property(tmp_path) -> None:
    text = feed.calendar(stored(Store(":memory:")), config(tmp_path), NOW)
    assert text.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n")
    assert text.endswith("END:VCALENDAR\r\n") and "\n" not in text.replace("\r\n", "")
    assert "X-WR-TIMEZONE:Europe/Rome" in text
    found = events(text)
    # 16:00 and 10:00 in Rome: an hour ahead of UTC in winter, two in summer.
    assert [(e["DTSTART"], e["DTEND"], e["SUMMARY"]) for e in found] == [
        ("20261226T150000Z", "20270102T090000Z", "Booked · 4 guests"),
        ("20270702T140000Z", "20270705T080000Z", "Booked · 1 guest"),
    ]
    assert all(e["DTSTAMP"] == "20261229T120000Z" for e in found)
    # A stay keeps its UID from one reading to the next; no two stays share one.
    again = events(feed.calendar(stored(Store(":memory:")), config(tmp_path), NOW))
    assert [e["UID"] for e in again] == [e["UID"] for e in found]
    assert len({e["UID"] for e in found}) == 2


def test_the_calendar_says_nothing_of_who_stays_or_what_they_paid(tmp_path) -> None:
    text = feed.calendar(stored(Store(":memory:")), config(tmp_path), NOW)
    for secret in ("Bea", "Sample", "Eve", "HMSYNTH", "620", "airbnb", "DE"):
        assert secret not in text, secret


def test_the_hours_are_the_ones_of_the_config(tmp_path) -> None:
    hours = config(tmp_path, feed={"check_in": "15:30", "check_out": "11:00"})
    found = events(feed.calendar(stored(Store(":memory:")), hours, NOW))
    assert (found[0]["DTSTART"], found[0]["DTEND"]) == ("20261226T143000Z", "20270102T100000Z")


def test_an_empty_calendar_is_still_a_calendar(tmp_path) -> None:
    text = feed.calendar(Store(":memory:"), config(tmp_path), NOW)
    assert "BEGIN:VCALENDAR" in text and "BEGIN:VEVENT" not in text


def test_a_long_line_is_folded_and_a_comma_escaped() -> None:
    line = "SUMMARY:" + "é" * 60
    folded = feed._fold(line)
    assert all(len(part.encode()) <= 75 for part in folded.split("\r\n"))
    assert folded.replace("\r\n ", "") == line
    assert feed._text("a, b; c\\d") == "a\\, b\\; c\\\\d"


def test_the_hours_in_the_config(tmp_path) -> None:
    assert Config().feed.check_in == time(16, 0) and Config().feed.check_out == time(10, 0)
    assert Config(feed={"check_in": "9:05"}).feed.check_in == time(9, 5)
    for wrong in ("25:00", "4pm", "16", 16):
        with pytest.raises(ValueError, match="must be an hour"):
            Config(feed={"check_in": wrong})
    assert "[feed]" in DEFAULT_CONFIG_TOML
    assert '(see README, "Stays calendar")' in DEFAULT_CONFIG_TOML
    path = tmp_path / "config.toml"
    path.write_text('[feed]\ncheck_out = "26:00"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="feed.check_out: .*must be an hour"):
        cli.load_config(path)


# --------------------------------------------------------------------------- address


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    state = WebState(config(tmp_path), MemorySecrets(), FakeBackend())
    stored(state.open_store())
    return TestClient(create_app(state), follow_redirects=False), state


def test_without_a_key_the_calendar_is_off(web) -> None:
    client, _state = web
    assert client.get("/feed/stays.ics").status_code == 404
    assert client.get("/feed/stays.ics?key=anything").status_code == 404


def test_the_key_opens_it_without_a_login_and_nothing_else_does(web) -> None:
    client, state = web
    value = feed.new_key(state.secrets)
    response = client.get(feed.address(value))
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/calendar; charset=utf-8"
    assert "Booked · 4 guests" in response.text
    for wrong in ("", value[:-1], value + "x", value.upper(), "ünïcode"):
        assert client.get("/feed/stays.ics", params={"key": wrong}).status_code == 404
    # The key opens the calendar and nothing more.
    assert client.get("/calendar", params={"key": value}).status_code == 303
    # A new key: the old address is closed.
    assert client.get(feed.address(feed.new_key(state.secrets))).status_code == 200
    assert client.get(feed.address(value)).status_code == 404
    feed.turn_off(state.secrets)
    assert client.get("/feed/stays.ics").status_code == 404


def test_the_command_gives_the_address_and_keeps_its_key(tmp_path, monkeypatch) -> None:
    path = tmp_path / "config.toml"
    path.write_text('property_timezone = "Europe/Rome"\n', encoding="utf-8")
    monkeypatch.setenv("RENTALKIT_CONFIG", str(path))
    monkeypatch.setenv("COLUMNS", "200")
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    first = runner.invoke(cli.app, ["web", "feed"])
    assert first.exit_code == 0, first.output
    value = feed.key(secrets)
    assert value and f"/feed/stays.ics?key={value}" in first.output
    assert "from 16:00 on its arrival day to 10:00 on its departure day" in first.output
    assert "UTC" not in first.output
    assert runner.invoke(cli.app, ["web", "feed"]).exit_code == 0
    assert feed.key(secrets) == value, "asked again, the same address"
    assert runner.invoke(cli.app, ["web", "feed", "--new"]).exit_code == 0
    assert feed.key(secrets) not in (None, value)
    off = runner.invoke(cli.app, ["web", "feed", "--off"])
    assert off.exit_code == 0 and "off" in off.output and feed.key(secrets) is None
    assert runner.invoke(cli.app, ["web", "feed", "--new", "--off"]).exit_code != 0


def test_the_command_warns_when_the_house_is_on_utc(tmp_path, monkeypatch) -> None:
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("RENTALKIT_CONFIG", str(path))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(cli, "default_secrets", lambda: MemorySecrets())
    result = runner.invoke(cli.app, ["web", "feed"])
    assert result.exit_code == 0 and "property_timezone is UTC" in result.output
