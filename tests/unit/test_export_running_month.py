"""`export run` of a monthly profile without --month says which month it took.

Without --month the command takes the month that is still running, while a monthly file
is usually made for the month that has ended. Whatever comes of it (a file, nothing to
export, stays that are not ready), the output names the month and gives the command for
the last complete one. Today is fixed here: 3 April 2027. All data is synthetic.
"""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path

import pytest

from rentalkit.config import Config
from tests.fakes import make_reservation
from tests.unit.exports_harness import DAILY_COUNT, EXAMPLES, command_line, flat, run

TODAY = date(2027, 4, 3)
USUAL = "A monthly file is usually made for the month that has ended. For last month: "
# One line per guest, for a month: nobody is registered, so no stay is ready for it.
MONTHLY_GUESTS = ('records = "guest"\nformat = "csv"\n'
                  '[[fields]]\nname = "surname"\nvalue = "surname"\n')


def last_month(profile: str) -> str:
    return f"{USUAL}`rentalkit export run {profile} --month 2027-03`"


@pytest.fixture
def work(tmp_path, monkeypatch) -> Path:
    """The folder the commands are run from. One stay arrived last month, one arrives
    later in the month that is running."""
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    base = command_line(tmp_path, monkeypatch, [
        make_reservation("1", "HMSYNTH001", adults=2, country="DE",
                         arrival=date(2027, 3, 10), departure=date(2027, 3, 14)),
        make_reservation("2", "HMSYNTH002", adults=4, country="DE",
                         arrival=date(2027, 4, 13), departure=date(2027, 4, 17)),
    ])
    folder = base / "exports"
    shutil.copytree(EXAMPLES, folder)
    (folder / "daily-count.toml").write_text(DAILY_COUNT)
    (folder / "monthly-guests.toml").write_text(MONTHLY_GUESTS)
    return base / "work"


def test_a_file_for_the_running_month_says_so(work) -> None:
    written = run("export", "run", "statistics-example")
    assert written.exit_code == 0, written.output
    text = flat(written.output)
    assert "Wrote 1 record(s) for 1 reservation(s)" in text
    assert [path.name for path in work.iterdir()] == ["arrivals_2027-04.json"], \
        "without --month it is still the month that is running"
    assert json.loads((work / "arrivals_2027-04.json").read_text())[0]["persons"] == "4", \
        "the booking that has not arrived yet"
    assert ("note: this file is for 2027-04, the month that is still running. "
            + last_month("statistics-example")) in text

    # A file name without the period: the note is then the only place that names it.
    profile = work.parent / "exports" / "statistics-example.toml"
    profile.write_text(profile.read_text().replace('"arrivals_{period}.json"',
                                                   '"arrivals.json"'))
    plain = flat(run("export", "run", "statistics-example").output)
    assert "arrivals.json." in plain and "this file is for 2027-04" in plain


def test_a_month_or_a_day_that_was_asked_for_gets_no_note(work) -> None:
    for options in (("--month", "2027-04"), ("--month", "2027-03"),
                    ("--reservation", "HMSYNTH002")):
        chosen = run("export", "run", "statistics-example", *options)
        assert chosen.exit_code == 0, chosen.output
        text = flat(chosen.output)
        assert "Wrote 1 record(s)" in text, options
        assert "still running" not in text and "For last month" not in text, options
    daily = run("export", "run", "daily-count", "--date", "2027-04-13")
    assert daily.exit_code == 0 and "still running" not in daily.output
    today = flat(run("export", "run", "daily-count").output)
    assert "No arrivals to export for 2027-04-03" in today and "still running" not in today, \
        "a daily file is made for today"


def test_stays_of_the_running_month_that_are_not_ready_name_the_month(work) -> None:
    refused = run("export", "run", "monthly-guests")
    assert refused.exit_code == 1
    text = flat(refused.output)
    assert "left out: HMSYNTH002: no guest registered" in text
    assert "HMSYNTH001" not in text, "last month was not looked at"
    assert ("note: no month was given, so this looked at 2027-04, the month that is still "
            "running. " + last_month("monthly-guests")) in text
    assert "error: 1 reservation(s) are not ready, so no file was written." in text
    assert not list(work.iterdir())

    asked = flat(run("export", "run", "monthly-guests", "--month", "2027-04").output)
    assert "error: 1 reservation(s) are not ready" in asked and "still running" not in asked


def test_an_empty_running_month_still_gives_the_command_for_last_month(work, monkeypatch) -> None:
    monkeypatch.setattr(Config, "today", lambda self: date(2027, 5, 2))
    empty = run("export", "run", "statistics-example")
    assert empty.exit_code == 0
    text = flat(empty.output)
    assert "No arrivals to export for 2027-05: no file was written." in text
    assert f"{USUAL}`rentalkit export run statistics-example --month 2027-04`" in text
    assert not list(work.iterdir())


def test_the_help_says_which_period_is_taken_when_none_is_given(work) -> None:
    shown = run("export", "run", "--help")
    assert shown.exit_code == 0, shown.output
    text = flat(shown.output.replace("│", " "))
    assert "Without it a monthly profile takes the month that is still running" in text
    assert "Without it a daily profile takes today" in text
