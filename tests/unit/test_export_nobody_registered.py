"""`export run` for stays with nobody registered names the command that registers them.

A booking platform that gives no country for a booking leaves a statistics file nothing
to count until somebody is registered. `guests show` is an empty table for such a stay:
the line that refuses the file names the head count instead. All data here is synthetic.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from rentalkit import cli
from rentalkit.backends.factory import build_backend
from rentalkit.config import BACKENDS, Config, load_config
from rentalkit.models import Guest, Reservation
from rentalkit.secrets import MemorySecrets
from rentalkit.services import exports
from rentalkit.services.documents import Vault
from rentalkit.store import Store
from tests.fakes import make_reservation
from tests.unit.exports_harness import EXAMPLES, command_line, fill, flat, name_country, run

ROOT = Path(__file__).resolve().parents[2]
NOT_READY = "reservation(s) are not ready, so no file was written. "
HEAD_COUNT = ("A head count is enough for this file: "
              "`rentalkit guests add <code> --nationality XX --count N`")
LOOK = "(`rentalkit guests show <code>`) or pass --partial."
MARCH = ("export", "run", "statistics-example", "--month", "2027-03")


def booking(number: int, adults: int = 2) -> Reservation:
    """A stay of March 2027 whose booking names no country: not every booking platform
    gives one."""
    return make_reservation(str(number), f"HMSYNTH00{number}", adults=adults, country=None)


@pytest.fixture
def base(tmp_path, monkeypatch) -> Path:
    """The command line with the example profiles and three such stays, nobody registered."""
    found = command_line(tmp_path, monkeypatch, [booking(1), booking(2, adults=3), booking(3)])
    shutil.copytree(EXAMPLES, found / "exports")
    return found


def register(*guests: tuple[str, Guest]) -> None:
    """Put guests into the register the commands read, as (reservation, guest) pairs."""
    fill(load_config(), cli.default_secrets(), guests=guests)


def test_a_statistics_file_with_nobody_registered_names_the_head_count(base) -> None:
    refused = run(*MARCH)
    assert refused.exit_code == 1
    text = flat(refused.output)
    for code in ("HMSYNTH001", "HMSYNTH002", "HMSYNTH003"):
        assert f"left out: {code}: no guest registered and the booking carries no country" \
            in text
    assert (f"error: 3 {NOT_READY}Nobody is registered for them. {HEAD_COUNT}. "
            "Or pass --partial.") in text
    assert "guests show" not in text, "that is an empty table for a stay without guests"
    assert not list((base / "work").iterdir())

    # The command the line names, with a country and a number in it, is all it takes.
    for code, count in (("HMSYNTH001", "2"), ("HMSYNTH002", "3"), ("HMSYNTH003", "2")):
        added = run("guests", "add", code, "--nationality", "DE", "--count", count)
        assert added.exit_code == 0, added.output
    written = run(*MARCH)
    assert written.exit_code == 0, written.output
    records = json.loads((base / "work" / "arrivals_2027-03.json").read_text())
    assert [(r["origin"], r["persons"]) for r in records] == [("DEU", "2"), ("DEU", "3"),
                                                              ("DEU", "2")]


def test_one_stay_with_nobody_registered_is_spoken_of_as_one(base) -> None:
    register(("HMSYNTH001", Guest(nationality="DEU")), ("HMSYNTH002", Guest(nationality="FRA")))
    refused = run(*MARCH)
    assert refused.exit_code == 1
    text = flat(refused.output)
    assert f"error: 1 {NOT_READY}Nobody is registered for it. {HEAD_COUNT}. Or pass --partial." \
        in text
    assert "HMSYNTH001" not in text and "HMSYNTH002" not in text, "those two are ready"


def test_stays_that_have_guests_still_point_to_the_guests(base) -> None:
    # Somebody is registered for the first stay, without a nationality: that is to be
    # looked at and corrected. The other two have nobody.
    register(("HMSYNTH001", Guest(surname="Example", given_names="Ada")))
    mixed = flat(run(*MARCH).output)
    assert "left out: HMSYNTH001: 1 guest(s) without a nationality" in mixed
    assert (f"error: 3 {NOT_READY}Nobody is registered for 2 of them. {HEAD_COUNT}. "
            f"Fix the others {LOOK}") in mixed

    register(("HMSYNTH002", Guest(surname="Example", given_names="Bo")),
             ("HMSYNTH003", Guest(surname="Example", given_names="Cy")))
    with_guests = flat(run(*MARCH).output)
    assert f"error: 3 {NOT_READY}Fix them {LOOK}" in with_guests
    assert "head count" not in with_guests and "guests add" not in with_guests


def test_the_region_is_named_where_the_file_counts_a_country_by_region(base) -> None:
    name_country(base / "exports", "statistics-example", "DE")
    text = flat(run(*MARCH).output)
    assert (f"error: 3 {NOT_READY}Nobody is registered for them. {HEAD_COUNT}, with "
            "`--region` for guests from DEU. Or pass --partial.") in text


def test_a_per_guest_file_is_not_offered_a_head_count(base) -> None:
    refused = run("export", "run", "register-example", "--date", "2027-03-10")
    assert refused.exit_code == 1
    text = flat(refused.output)
    assert "left out: HMSYNTH001: no guest registered" in text
    assert f"error: 3 {NOT_READY}Fix them {LOOK}" in text
    assert "head count" not in text and "guests add" not in text


def test_a_stay_left_out_for_its_record_is_not_counted_as_unregistered(tmp_path,
                                                                       monkeypatch) -> None:
    # The booking names a country, so nobody has to be registered. The office's table
    # does not list that country: a head count would not help, and none is offered.
    found = command_line(tmp_path, monkeypatch, [
        make_reservation("1", "HMSYNTH001", country="JP"), booking(2)])
    shutil.copytree(EXAMPLES, found / "exports")
    text = flat(run(*MARCH).output)
    assert "left out: HMSYNTH001: 'JPN' is not in the origins table" in text
    assert (f"error: 2 {NOT_READY}Nobody is registered for 1 of them. {HEAD_COUNT}. "
            f"Fix the others {LOOK}") in text

    config = load_config()
    store = Store(config.db_path)
    try:
        profile = exports.get_profile(config.exports_dir, "statistics-example")
        start, end = exports.month_window("2027-03")
        vault = Vault(config.docs_dir, cli.default_secrets())
        result = exports.run_export(profile, store, vault, start=start, end=end)
    finally:
        store.close()
    assert [key for key, _ in result.problems] == ["HMSYNTH001", "HMSYNTH002"]
    assert result.unregistered == ["HMSYNTH002"]


def test_the_readme_names_the_platforms_that_give_no_country_for_a_booking() -> None:
    """With nobody registered a file by origin can only take the country of the booking,
    and only a platform that gives one has it. The README says which do not."""
    gives = {name: build_backend(Config(), MemorySecrets(), name).capabilities().guest_country
             for name in BACKENDS}
    assert gives == {"beds24": True, "hospitable": False, "hostex": True, "smoobu": False}
    readme = flat((ROOT / "README.md").read_text(encoding="utf-8"))
    assert ("When nobody is registered for a stay, the booking's country is used for everybody "
            "and the count is shown as assumed. Beds24 and Hostex give a booking's country: with "
            "Hospitable and Smoobu such a stay is left out until a guest or a head count is "
            "registered.") in readme
    assert "| Guest country | Yes | No | Yes (of the guest who booked) | No |" in readme
    assert ("`export run` names the command for it when such a file leaves out a stay with "
            "nobody registered.") in readme
