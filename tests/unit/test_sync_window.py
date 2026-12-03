"""Which conversations a sync reads: those of the stays that touch the days from `days`
ago to `ahead` days from now, whatever the day of arrival."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta

import pytest
import uvicorn
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import load_config
from rentalkit.models import Attachment, Message, Reservation, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan, messages, reservations
from rentalkit.services.documents import Vault
from rentalkit.services.sync import sync_all
from rentalkit.store import Store
from rentalkit.web import WebState
from rentalkit.web import app as web_app
from tests.fakes import JPG, PNG, FakeBackend, make_reservation

TODAY = date(2027, 3, 1)
WRITTEN = datetime(2027, 3, 1, 9, 0, tzinfo=UTC)


def stay(backend_id: str, first: int, last: int, *, today: date = TODAY) -> Reservation:
    """A stay from `first` to `last`, counted in days from today (negative: ago)."""
    return make_reservation(backend_id, f"HMSYNTH{int(backend_id):03}",
                            arrival=today + timedelta(days=first),
                            departure=today + timedelta(days=last))


def with_picture(reservation_id: str, content: bytes = PNG) -> list[Message]:
    """A conversation in which the guest wrote today and sent a picture."""
    name = f"p{reservation_id}"
    return [Message(backend="fake", id=name, reservation_id=reservation_id, sender=Sender.guest,
                    sent_at=WRITTEN, body="Here is my ID",
                    attachments=[Attachment(backend="fake", message_id=name,
                                            inline_data=content)])]


def read_by(backend: FakeBackend) -> list[str]:
    """Make the backend note which conversations it is asked for."""
    asked: list[str] = []
    listing = backend.list_messages

    def noted(reservation_id: str) -> list[Message]:
        asked.append(reservation_id)
        return listing(reservation_id)

    backend.list_messages = noted  # type: ignore[method-assign]
    return asked


def states(store: Store, *codes: str) -> dict[str, str]:
    return {row.message_id: row.status for code in codes
            for row in store.thread_attachments(code)}


def nothing_to_read(data: bytes, ext: str) -> list:
    return []


def test_a_guest_in_the_house_is_read_however_long_ago_the_stay_began(store) -> None:
    """Day 35 of a stay of seven weeks: the guest writes and sends a picture."""
    backend = FakeBackend()
    backend.reservations = [stay("1", -35, 14)]
    backend.threads["1"] = with_picture("1")
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert (result.threads, result.new_messages) == (1, 1)
    assert ("p1", 0) in result.fresh_attachments, "its picture is asked for in this run"
    assert states(store, "HMSYNTH001") == {"p1": "pending"}


def test_a_stay_is_chosen_by_its_end_not_by_its_arrival(store) -> None:
    backend = FakeBackend()
    backend.reservations = [
        stay("1", -33, -29),   # left 29 days ago
        stay("2", -34, -30),   # left 30 days ago: the first day covered
        stay("3", -40, -31),   # left 31 days ago: over before the days covered
    ]
    for reservation in backend.reservations:
        backend.threads[reservation.backend_id] = with_picture(reservation.backend_id)
    asked = read_by(backend)
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert sorted(asked) == ["1", "2"] and result.threads == 2
    assert states(store, "HMSYNTH001", "HMSYNTH002", "HMSYNTH003") == {
        "p1": "pending", "p2": "pending"}


def test_history_is_still_text_only(store) -> None:
    """Stays reached only through `back_days` keep their text; their pictures are noted."""
    backend = FakeBackend()
    backend.reservations = [stay("1", -100, -95), stay("2", -70, -59)]
    for reservation in backend.reservations:
        backend.threads[reservation.backend_id] = with_picture(reservation.backend_id)
    result = messages.sync_messages(backend, store, today=TODAY, days=60, back_days=365)
    assert result.threads == 2
    assert states(store, "HMSYNTH001", "HMSYNTH002") == {"p1": "skipped", "p2": "pending"}, \
        "the stay that ended 59 days ago touches the 60 days whose pictures are wanted"
    assert list(result.fresh_attachments) == [("p2", 0)]


def ahead_of_today(*days: int) -> FakeBackend:
    """Bookings that arrive this many days from today, one each."""
    backend = FakeBackend()
    for number, first in enumerate(days, start=1):
        backend.reservations.append(stay(str(number), first, first + 2))
    return backend


def test_ahead_is_used_as_given_also_when_it_is_smaller_than_days(store) -> None:
    backend = ahead_of_today(3, 10, 20, 29, 45, 200)
    asked = read_by(backend)
    messages.sync_messages(backend, store, today=TODAY, days=30, ahead_days=7)
    assert asked == ["1"], "only the arrival in three days is within a week"
    asked.clear()
    messages.sync_messages(backend, store, today=TODAY, days=60, ahead_days=20)
    assert asked == ["1", "2", "3"]
    asked.clear()
    messages.sync_messages(backend, store, today=TODAY, days=30, ahead_days=0)
    assert asked == [], "nothing arrives today or is in the house"


def test_without_ahead_a_sync_reads_two_years_ahead(store) -> None:
    assert messages.AHEAD_DAYS == 730
    backend = ahead_of_today(200, 400, 730, 731)
    asked = read_by(backend)
    messages.sync_messages(backend, store, today=TODAY, days=30)
    assert asked == ["1", "2", "3"], "the arrival 731 days from now is beyond the two years"


def test_the_reservation_window_reaches_two_years_ahead() -> None:
    assert reservations.default_window(TODAY) == (TODAY - timedelta(days=365),
                                                  TODAY + timedelta(days=730))


# ------------------------------------------------------------- the scheduled job


@pytest.fixture
def vault(config, secrets) -> Vault:
    return Vault(config.docs_dir, secrets)


def test_the_scheduled_sync_stores_the_picture_of_a_guest_in_house_for_weeks(
        store, vault, config) -> None:
    today = config.today()
    backend = FakeBackend()
    backend.reservations = [stay("1", -35, 14, today=today), stay("2", -33, -29, today=today),
                            stay("3", 20, 24, today=today)]
    backend.threads["1"] = with_picture("1")
    backend.threads["2"] = with_picture("2", JPG)
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.ok and (report.threads, report.new_messages) == (3, 2)
    assert report.documents_stored == 2
    assert states(store, "HMSYNTH001", "HMSYNTH002") == {"p1": "stored", "p2": "stored"}
    assert [r.key for r in reservations.in_house(store, today)] == ["HMSYNTH001"]
    assert [m.id for m in store.thread("HMSYNTH001", "fake")] == ["p1"]


def test_a_booking_moved_more_than_a_year_ahead_gets_its_new_dates(
        store, vault, config) -> None:
    """A booking that is no longer listed would keep its old dates in the list, in the
    monthly report and among the next arrivals."""
    today = config.today()
    backend = FakeBackend()
    backend.reservations = [stay("1", 280, 285, today=today)]
    sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert store.find_reservation("HMSYNTH001").arrival == today + timedelta(days=280)

    backend.reservations = [stay("1", 400, 405, today=today)]
    report = sync_all(backend, store, vault, config, reader=nothing_to_read)
    assert report.ok and report.reservations == 1
    moved = store.find_reservation("HMSYNTH001")
    assert (moved.arrival, moved.departure) == (today + timedelta(days=400),
                                                today + timedelta(days=405))


# ------------------------------------------------------------- the web application


def test_sync_now_and_the_scheduled_sync_read_the_days_the_state_holds(config, secrets) -> None:
    today = config.today()
    backend = FakeBackend()
    backend.reservations = [stay("1", 3, 5, today=today), stay("2", 45, 47, today=today),
                            stay("3", -50, -40, today=today)]
    state = WebState(config, secrets, backend)
    asked = read_by(backend)
    assert state.run_sync().threads == 2 and asked == ["1", "2"], \
        "30 days back and two years ahead, unless told otherwise"
    asked.clear()
    state.sync_days, state.sync_ahead = 60, 7
    assert state.run_sync().threads == 2 and asked == ["3", "1"]


def test_serve_hands_the_days_to_the_state(config, monkeypatch) -> None:
    seen: list[WebState] = []
    monkeypatch.setattr(web_app, "load_config", lambda: config)
    monkeypatch.setattr(web_app, "default_secrets", MemorySecrets)
    monkeypatch.setattr(web_app, "build_backend", lambda config, secrets: FakeBackend())
    monkeypatch.setattr(web_app, "create_app", seen.append)
    monkeypatch.setattr(web_app.logging, "basicConfig", lambda **options: None)
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: None)
    quiet = logging.getLogger("httpx")
    level = quiet.level
    try:
        web_app.serve(host="127.0.0.1", port=0)
        web_app.serve(host="127.0.0.1", port=0, sync_days=60, sync_ahead=90)
    finally:
        quiet.setLevel(level)
    assert [(state.sync_days, state.sync_ahead) for state in seen] == [(30, None), (60, 90)]


# ------------------------------------------------------------------ command line


@pytest.fixture
def commands(tmp_path, monkeypatch):
    """A config file in a temp folder and a fake backend behind the commands."""
    path = tmp_path / "config.toml"
    path.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(path))
    monkeypatch.setenv("COLUMNS", "200")
    backend = FakeBackend()
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    runner = CliRunner()

    def run(*args: str) -> str:
        result = runner.invoke(cli.app, list(args))
        assert result.exit_code == 0, result.output
        return " ".join(result.output.split())

    return backend, run


def test_the_commands_read_the_stays_that_touch_their_days(commands) -> None:
    backend, run = commands
    today = load_config().today()
    backend.reservations = [
        stay("1", -45, 5, today=today),     # in the house since 45 days
        stay("2", -50, -40, today=today),   # left 40 days ago
        stay("3", 3, 5, today=today),
        stay("4", 45, 47, today=today),
    ]
    assert "threads=3 " in run("sync", "--all")  # 30 days back: not the stay that is over
    assert "threads=4 " in run("sync", "--all", "--days", "60")
    assert "threads=2 " in run("sync", "--all", "--ahead", "7")
    assert "Synced 4 thread(s)" in run("messages", "sync")
    assert "Synced 3 thread(s)" in run("messages", "sync", "--ahead", "30"), \
        "--ahead below the 60 days of --days is used as given"


def test_web_serve_takes_the_days_of_its_sync(commands, monkeypatch) -> None:
    _, run = commands
    calls: list[dict] = []

    class Web:
        """Stands in for the web package: nothing is served in a test."""

        @staticmethod
        def serve(**options) -> None:
            calls.append(options)

    monkeypatch.setattr(cli, "_web_module", lambda: Web)
    run("web", "serve")
    run("web", "serve", "--sync-every", "20", "--sync-days", "60", "--sync-ahead", "90")
    address = {"host": "127.0.0.1", "port": 8765}
    assert calls == [
        {**address, "sync_every_minutes": 0, "sync_days": 30, "sync_ahead": 730},
        {**address, "sync_every_minutes": 20, "sync_days": 60, "sync_ahead": 90}]


def test_the_help_says_which_stays_are_read(commands) -> None:
    _, run = commands
    for command in (("sync", "--help"), ("messages", "sync", "--help"),
                    ("web", "serve", "--help")):
        text = run(*command)
        assert "arrival" not in text.lower(), command
        assert "not ended" in text and "begin" in text, command
        assert "730" in text, command
    assert "24 months ahead" in run("reservations", "sync", "--help")
