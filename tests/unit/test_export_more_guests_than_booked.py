"""A stay written with more guests than were booked is named, and still written.

A head count and a document that is read later give one guest too many, and a statistics
file then counts that person twice. More guests than booked can also be right (a booking
does not count a baby), so the export says which stays to look at and leaves nobody out.
All data here is synthetic.
"""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path

import pytest

from rentalkit import cli
from rentalkit.config import load_config
from rentalkit.models import Guest
from rentalkit.services import exports
from rentalkit.services import guests as guest_service
from rentalkit.services.documents import Vault
from tests.fakes import make_reservation
from tests.unit.exports_harness import (
    EXAMPLES,
    Browser,
    browser,
    command_line,
    fill,
    flat,
    run,
)

MARCH = (date(2027, 3, 1), date(2027, 3, 31))
COUNTED = Guest(nationality="DEU")  # one person of a head count
# One of them again, as the reading of her passport proposes her.
READ = Guest(surname="Example", given_names="Ada", sex="F", birth_date=date(1985, 5, 5),
             nationality="DEU", document_type="passport", document_number="C01X00T47",
             document_country="DEU")
ADVICE = ("Check that nobody is there twice, for example as a head count and again from a "
          "document")
REST = ("a baby, whom a booking does not count, is fine. The file holds everybody who is "
        "registered.")


def bookings():
    """Two bookings of two. The first gets a third guest in these tests."""
    return [make_reservation("1", "HMSYNTH001", adults=2, country=None),
            make_reservation("2", "HMSYNTH002", adults=2, country=None)]


def head_counts():
    return [(key, COUNTED) for key in ("HMSYNTH001", "HMSYNTH001", "HMSYNTH002", "HMSYNTH002")]


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


@pytest.fixture
def web(tmp_path, monkeypatch) -> Browser:
    found = browser(tmp_path, monkeypatch, bookings(), head_counts())
    shutil.copytree(EXAMPLES, found.folder)
    return found


@pytest.fixture
def work(tmp_path, monkeypatch) -> Path:
    """The folder the commands are run from."""
    base = command_line(tmp_path, monkeypatch, bookings(), head_counts())
    shutil.copytree(EXAMPLES, base / "exports")
    return base / "work"


def test_the_result_names_a_stay_written_with_more_guests_than_booked(store, vault) -> None:
    statistics = exports.get_profile(EXAMPLES, "statistics-example")
    store.upsert_reservations(bookings())
    for key, guest in head_counts():
        guest_service.save_guest(store, vault, key, guest)

    def result() -> exports.ExportResult:
        return exports.run_export(statistics, store, vault, start=MARCH[0], end=MARCH[1])

    counted = result()
    assert counted.more_than_booked == [], "two registered for a booking of two"
    assert [record["persons"] for record in json.loads(counted.content)] == ["2", "2"]

    # What the reading of a document adds next to a head count: a guest nobody reviewed.
    guest_service.save_guest(store, vault, "HMSYNTH001", READ, confirmed=False)
    doubled = result()
    assert doubled.more_than_booked == ["HMSYNTH001"]
    assert doubled.complete and doubled.problems == [], "it is named, and it stops nothing"
    assert doubled.included == ["HMSYNTH001", "HMSYNTH002"]
    assert [record["persons"] for record in json.loads(doubled.content)] == ["3", "2"], \
        "the file holds everybody who is registered"

    register = exports.get_profile(EXAMPLES, "register-example")
    lines = exports.run_export(register, store, vault, start=MARCH[0], end=MARCH[1])
    assert "HMSYNTH001" in dict(lines.problems) and lines.more_than_booked == [], \
        "a stay that is left out is not written, so it is not named here"

    unknown = make_reservation("3", "HMSYNTH003", adults=0, country=None)
    store.upsert_reservations([unknown])
    guest_service.save_guest(store, vault, unknown.key, COUNTED)
    assert result().more_than_booked == ["HMSYNTH001"], \
        "a booking without a guest count does not say how many were booked"


def test_the_check_page_warns_and_still_offers_the_file(web) -> None:
    before = web.check("statistics-example", month="2027-03")
    assert before.status_code == 200 and "More guests are registered" not in before.text

    fill(web.state.config, web.state.secrets, guests=[("HMSYNTH001", READ)], confirmed=False)
    page = web.check("statistics-example", month="2027-03")
    assert page.status_code == 200
    text = flat(page.text)
    assert ('<p class="flash warn">More guests are registered than booked for '
            f'<a href="/guests/HMSYNTH001">HMSYNTH001</a>. {ADVICE}; {REST}</p>') in text
    assert text.count("/guests/HMSYNTH002") == 0, "only the stay with one guest too many"
    assert "2 record(s) for 2 reservation(s): HMSYNTH001, HMSYNTH002" in text
    assert "Download arrivals_2027-03.json" in text, "the warning does not stop the file"
    assert "would be left out" not in text and 'name="partial"' not in text

    file = web.download("statistics-example", month="2027-03")
    assert file.status_code == 200
    assert [record["persons"] for record in file.json()] == ["3", "2"]


def test_export_run_notes_it_and_still_writes_the_file(work) -> None:
    before = run("export", "run", "statistics-example", "--month", "2027-03")
    assert before.exit_code == 0 and "more guests are registered" not in before.output

    fill(load_config(), cli.default_secrets(), guests=[("HMSYNTH001", READ)], confirmed=False)
    written = run("export", "run", "statistics-example", "--month", "2027-03")
    assert written.exit_code == 0, written.output
    text = flat(written.output)
    assert "Wrote 2 record(s) for 2 reservation(s)" in text
    assert (f"note: more guests are registered than booked for HMSYNTH001. {ADVICE} "
            f"(`rentalkit guests show <code>`); {REST}") in text
    assert "left out" not in text and "--partial" not in text
    records = json.loads((work / "arrivals_2027-03.json").read_text())
    assert [record["persons"] for record in records] == ["3", "2"]
