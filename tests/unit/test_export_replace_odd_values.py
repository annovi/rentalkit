"""`export install --replace` and the values that are not a plain text or a whole number.

A profile reads a number written with a point (5.0) or a yes/no as a whole number, and
the replaced profile must keep working with it. A value of a kind no profile can hold (a
date, a list) cannot be carried over and is named. A value whose name the new profile no
longer has is named too, without the advice to set it again under that name: nothing can
be set there. All data here is synthetic.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rentalkit.errors import ConfigError
from rentalkit.services import exports
from tests.unit.exports_harness import browser, command_line, flat, run

GONE = ("Profile office: what you had for property was not carried over, because the new "
        "profile has no value of that name. If it asks for the same thing under another name, "
        "set it there")


def office(values: str, needs: str = "property") -> str:
    """Arrivals for an office that does not exist, with these lines under [values]. The
    file asks its owner for the value called `needs`."""
    return f'''records = "origin"
format = "json"

[values]
{values}

[[fields]]
name = "property"
value = "{needs}"

[[fields]]
name = "persons"
value = "persons"
'''


OLD = office('property = "MINE-7"')
# The second version asks for the same code under another name.
RENAMED = office('structure = ""', needs="structure")


def replaced(folder: Path, old: str, new: str) -> exports.InstallReport:
    """Put `old` into the exports folder as the owner has it, then replace it by `new`."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "office.toml").write_text(old)
    return exports.install_files({"office.toml": new.encode()}, folder, replace=True)


def values(folder: Path) -> dict[str, str | int]:
    return exports.load_profile(folder / "office.toml").values


@pytest.mark.parametrize(("written", "used"), [("5.0", 5), ("true", 1)])
def test_a_number_the_owner_wrote_another_way_is_carried_over(tmp_path, written, used) -> None:
    folder = tmp_path / "exports"
    old = office(f'rooms = {written}\nproperty = "MINE-7"')
    folder.mkdir()
    (folder / "office.toml").write_text(old)
    assert values(folder)["rooms"] == used, "the profile worked with this number"

    report = replaced(folder, old, office('rooms = 0\nproperty = ""'))
    assert report.replaced == ["office"]
    assert values(folder) == {"rooms": used, "property": "MINE-7"}, \
        "the number the profile used is kept, not swapped for the bundle's without a word"
    assert report.kept_values == {"office": ["rooms"]}, "and the owner is told it was kept"
    assert report.lost == {} and report.gone == {} and report.todo == {}


def test_a_value_of_a_kind_no_profile_holds_is_named(tmp_path) -> None:
    folder = tmp_path / "exports"
    old = office('since = 2026-01-01\ncodes = ["A", "B"]\nrooms = 5.5\nproperty = "MINE-7"')
    folder.mkdir()
    (folder / "office.toml").write_text(old)
    with pytest.raises(ConfigError, match="invalid export profile"):
        exports.load_profile(folder / "office.toml")

    report = replaced(folder, old, office('since = ""\ncodes = ""\nrooms = 0\nproperty = ""'))
    assert values(folder) == {"since": "", "codes": "", "rooms": 0, "property": "MINE-7"}, \
        "what can be carried over is, the rest is the bundle's"
    assert report.lost == {"office": ["since", "codes", "rooms"]}, \
        "a date, a list and a number that is not whole cannot be carried over: each is named"
    assert report.kept_values == {} and report.gone == {}

    renamed = replaced(folder, old, office('rooms = 0\nproperty = ""'))
    assert renamed.gone == {"office": ["since", "codes"]}, \
        "and one that has no place in the new profile is named as that"
    assert renamed.lost == {"office": ["rooms"]}


def test_a_name_that_is_gone_is_not_one_to_set_again(tmp_path) -> None:
    report = replaced(tmp_path / "exports", OLD, RENAMED)
    assert report.replaced == ["office"]
    assert report.gone == {"office": ["property"]}
    assert report.lost == {}, "`export set office property` would only say there is no such value"
    assert report.todo == {"office": ["structure"]}


def test_export_install_offers_no_command_that_cannot_work(tmp_path, monkeypatch) -> None:
    base = command_line(tmp_path, monkeypatch)
    folder, bundle = base / "exports", base / "bundle"
    folder.mkdir()
    (folder / "office.toml").write_text(OLD)
    bundle.mkdir()
    (bundle / "office.toml").write_text(RENAMED)

    installed = run("export", "install", str(bundle), "--replace")
    assert installed.exit_code == 0, installed.output
    text = flat(installed.output)
    assert f"{GONE}: `rentalkit export set office <value name> <your value>`." in text
    assert "could not be carried over" not in text and "Set it again" not in text
    assert "to do: profile office needs your own structure" in text

    # Setting it again under the old name is what cannot work, the new name is what does.
    again = run("export", "set", "office", "property", "MINE-7")
    assert again.exit_code == 1 and "has no value named 'property'" in flat(again.output)
    assert run("export", "set", "office", "structure", "MINE-7").exit_code == 0
    assert values(folder) == {"structure": "MINE-7"}


def test_the_exports_page_says_which_name_is_gone(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch)
    web.folder.mkdir(parents=True)
    (web.folder / "office.toml").write_text(OLD)
    assert web.install({"office.toml": RENAMED.encode()}, replace=True).status_code == 303
    notices = web.notices()
    assert "1 profile(s) replaced (office); 0 code table(s) written." in notices
    assert f"{GONE}." in notices
    assert not any("could not be carried over" in notice for notice in notices)
