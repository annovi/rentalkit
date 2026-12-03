"""The country an export uses is the country the Guests pages use.

A config that names no home country falls back on the one the installed profiles agree
on. The pages that ask for the guest data and the export that writes it must take the
same country, or a profile that names none writes a file that contradicts what the owner
filled in. All data here is synthetic.
"""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import pytest

from rentalkit.models import Guest
from tests.fakes import make_reservation
from tests.unit.exports_harness import (
    DAILY_COUNT,
    EXAMPLES,
    Browser,
    browser,
    command_line,
    flat,
    name_country,
    run,
)

ARRIVAL = date(2027, 3, 10)
# Born in a town of the example table, living in the region N1 of the home country.
ADA = Guest(surname="Example", given_names="Ada", sex="F", birth_date=date(1985, 5, 5),
            birth_country="FRA", birth_place="Springfield NO", nationality="FRA",
            residence_region="N1", document_type="passport", document_number="C01X00T47",
            document_country="FRA")
# Where the fixed-width register line holds the code of the town of birth.
BIRTH_TOWN = slice(75, 81)


def booking():
    return make_reservation("1", "HMSYNTH001", adults=1, country="FR", arrival=ARRIVAL,
                            departure=date(2027, 3, 14))


def install(folder: Path) -> None:
    """The examples as shipped (neither names a country) and a daily count that names
    none either."""
    shutil.copytree(EXAMPLES, folder, dirs_exist_ok=True)
    (folder / "daily-count.toml").write_text(DAILY_COUNT)


@pytest.fixture
def web(tmp_path, monkeypatch) -> Browser:
    found = browser(tmp_path, monkeypatch, [booking()], [("HMSYNTH001", ADA)])
    install(found.folder)
    return found


@pytest.fixture
def work(tmp_path, monkeypatch) -> Path:
    """The folder the commands are run from; the profiles are in ../exports."""
    base = command_line(tmp_path, monkeypatch, [booking()], [("HMSYNTH001", ADA)])
    install(base / "exports")
    return base / "work"


def test_the_download_uses_the_country_the_guest_pages_use(web) -> None:
    day = str(ARRIVAL)

    def count() -> str:
        return web.download("daily-count", day=day).text

    def town() -> str:
        return web.download("register-example", day=day).text[BIRTH_TOWN]

    assert count() == "FRA;1\n" and town() == " " * 6, "no profile names a country"

    name_country(web.folder, "statistics-example", "fr")
    assert "N1 ×1" in web.client.get("/guests?month=2027-03").text
    assert "Residence region (FRA only)</label>" in web.client.get("/guests/HMSYNTH001").text
    assert count() == "N1;1\n", \
        "a profile that names no country is exported with the one the pages use"
    assert town() == "T00001", "born in the home country: the code of the town"
    checked = web.check("daily-count", day=day)
    assert checked.status_code == 200 and "1 record(s) for 1 reservation(s)" in checked.text

    name_country(web.folder, "register-example", "de")
    assert count() == "FRA;1\n", "the profiles disagree, so nobody decides"
    assert town() == " " * 6, "this profile names another country: its own wins"

    web.state.config = web.state.config.model_copy(update={"home_country": "FRA"})
    assert count() == "N1;1\n", "a country in the configuration wins over the profiles"
    assert town() == " " * 6, "and a profile's own country wins over the configuration"


def test_export_run_uses_the_country_guests_list_uses(work) -> None:
    folder = work.parent / "exports"
    day = str(ARRIVAL)

    def count() -> str:
        written = run("export", "run", "daily-count", "--date", day)
        assert written.exit_code == 0, written.output
        return (work / f"daily-count_{day}.csv").read_text()

    def town() -> str:
        written = run("export", "run", "register-example", "--date", day)
        assert written.exit_code == 0, written.output
        return (work / f"guests_{day}.txt").read_text()[BIRTH_TOWN]

    assert count() == "FRA;1\n" and town() == " " * 6, "no profile names a country"

    name_country(folder, "statistics-example", "fr")
    assert "N1 x1" in flat(run("guests", "list", "--month", "2027-03").output)
    assert count() == "N1;1\n", \
        "a profile that names no country is exported with the one `guests list` uses"
    assert town() == "T00001"

    name_country(folder, "register-example", "de")
    assert count() == "FRA;1\n", "the profiles disagree, so nobody decides"

    config = work.parent / "config.toml"
    config.write_text(config.read_text() + 'home_country = "FR"\n')
    assert count() == "N1;1\n", "a country in the configuration wins over the profiles"
    assert town() == " " * 6, "and a profile's own country wins over the configuration"
