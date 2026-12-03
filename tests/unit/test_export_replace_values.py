"""What `export install --replace` does with the values of the profile it replaces.

The values the owner filled in are carried over, also from a profile this version no
longer accepts. Whatever was kept against the bundle or could not be kept is named, so a
replaced profile never changes a code without a word. All data here is synthetic.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rentalkit.errors import ConfigError
from rentalkit.services import exports
from tests.unit.exports_harness import Browser, browser, command_line, flat, run

# An office's profile. `office` is a constant of the bundle, `property` is the owner's.
FIRST = '''# Arrivals for an office that does not exist, first version.
records = "origin"
format = "json"

[values]
office = "OFFICE-2026"    # the office's own code
property = ""             # the code the office gave your property

[[fields]]
name = "office"
value = "office"

[[fields]]
name = "property"
value = "property"

[[fields]]
name = "persons"
value = "persons"
'''
SECOND = FIRST.replace("first version", "second version").replace("OFFICE-2026", "OFFICE-2027")
# The same second version, shipped with a placeholder where the owner's code goes.
PLACEHOLDER = SECOND.replace('property = ""  ', 'property = "EXAMPLE-0001"')


def values(folder: Path) -> dict[str, str | int]:
    return exports.load_profile(folder / "office.toml").values


def installed(folder: Path, text: str = FIRST) -> Path:
    """The profile as its owner has it: installed, then given the property's code."""
    exports.install_files({"office.toml": text.encode()}, folder)
    path = folder / "office.toml"
    exports.set_value(path, "property", "MINE-7")
    return path


def replace(folder: Path, text: str) -> exports.InstallReport:
    return exports.install_files({"office.toml": text.encode()}, folder, replace=True)


@pytest.fixture
def folder(tmp_path) -> Path:
    return tmp_path / "exports"


def test_a_value_kept_against_the_bundle_is_named(folder) -> None:
    installed(folder)
    report = replace(folder, SECOND)
    assert report.replaced == ["office"]
    assert values(folder) == {"office": "OFFICE-2026", "property": "MINE-7"}, \
        "a value that was there wins: it may be the owner's"
    assert report.kept_values == {"office": ["office"]}, \
        "the bundle has another office code now, and the owner is told that it was not taken"
    assert report.lost == {} and report.todo == {}
    assert "second version" in (folder / "office.toml").read_text()

    again = replace(folder, SECOND.replace("second version", "third version"))
    assert again.kept_values == {"office": ["office"]}, "it is said each time"
    same = replace(folder, SECOND.replace("OFFICE-2027", "OFFICE-2026"))
    assert same.replaced == ["office"] and same.kept_values == {}, \
        "nothing to say where the bundle has the value the owner has"

    filled = replace(folder, PLACEHOLDER)
    assert filled.kept_values == {"office": ["office", "property"]}
    assert values(folder)["property"] == "MINE-7", "the owner's code, not the placeholder"


def test_a_value_that_only_changed_its_kind_is_not_called_different(folder) -> None:
    # The first version held the number of rooms as a text, the second as a number.
    installed(folder, FIRST.replace('office = "OFFICE-2026"', 'office = "5"      '))
    report = replace(folder, FIRST.replace('office = "OFFICE-2026"', "office = 5        "))
    assert report.replaced == ["office"]
    assert values(folder) == {"office": 5, "property": "MINE-7"}
    assert report.kept_values == {} and report.lost == {}, \
        "5 was kept and 5 is what the bundle has: nothing to tell"


def test_values_are_carried_over_from_a_profile_that_no_longer_loads(folder) -> None:
    path = installed(folder)
    # A file name an earlier version accepted and this one refuses.
    path.write_text(path.read_text().replace('format = "json"\n',
                                             'format = "json"\nfilename = "out/{period}.json"\n'))
    with pytest.raises(ConfigError, match="a file name, not a path"):
        exports.load_profile(path)

    report = replace(folder, PLACEHOLDER)
    assert report.replaced == ["office"]
    assert values(folder) == {"office": "OFFICE-2026", "property": "MINE-7"}, \
        "the owner's code is read from the old file although the profile is refused"
    assert report.kept_values == {"office": ["office", "property"]}
    assert report.lost == {} and report.todo == {}


def test_a_profile_that_cannot_be_read_at_all_names_what_to_set_again(folder) -> None:
    for damaged in (b"not toml at all [", b"\xff\xfe\x00junk"):
        path = installed(folder)
        path.write_bytes(damaged)
        report = replace(folder, PLACEHOLDER)
        assert report.replaced == ["office"]
        assert report.lost == {"office": ["office", "property"]}, \
            "nothing of the old file can be read: every value may have been the owner's"
        assert report.kept_values == {}
        assert values(folder) == {"office": "OFFICE-2027", "property": "EXAMPLE-0001"}
        path.unlink()

    path = installed(folder)
    path.write_bytes(b"not toml at all [")
    empty = replace(folder, SECOND)
    assert empty.lost == {"office": ["office", "property"]}
    assert empty.todo == {"office": ["property"]}, "and what is empty is asked for again"

    path.write_text('values = "none"\n')
    nothing = replace(folder, PLACEHOLDER)
    assert nothing.replaced == ["office"] and nothing.lost == {}, \
        "a file that held no value at all had nothing to lose"


def test_a_value_the_new_profile_no_longer_has_is_named(folder) -> None:
    installed(folder)
    renamed = SECOND.replace('property = ""  ', 'structure = ""').replace(
        'value = "property"', 'value = "structure"')
    report = replace(folder, renamed)
    assert values(folder) == {"office": "OFFICE-2026", "structure": ""}
    assert report.gone == {"office": ["property"]}, \
        "the owner's code has no place in the new profile, and that is said"
    assert report.lost == {}, "nothing can be set again under a name that is gone"
    assert report.kept_values == {"office": ["office"]}
    assert report.todo == {"office": ["structure"]}


def test_a_name_in_a_damaged_profile_reaches_the_report_as_plain_text(folder) -> None:
    path = installed(folder)
    path.write_text('[values]\n"co\\u001b[31mde" = "X"\n"two\\nlines" = "Y"\n')
    report = replace(folder, SECOND)
    assert report.gone == {"office": ["co?[31mde", "two?lines"]}


def test_export_install_says_what_was_kept_and_what_was_lost(tmp_path, monkeypatch) -> None:
    base = command_line(tmp_path, monkeypatch)
    folder, bundle = base / "exports", base / "bundle"
    installed(folder)
    bundle.mkdir()
    (bundle / "office.toml").write_text(SECOND)

    replaced = run("export", "install", str(bundle), "--replace")
    assert replaced.exit_code == 0, replaced.output
    text = flat(replaced.output)
    assert "Profiles replaced: office" in text
    assert ("Profile office kept what you had for office, where the bundle has another value. "
            "If you did not set it yourself, take the bundle's: it is in the bundle's "
            "office.toml, and `rentalkit export set office <value name> <value>` writes it."
            ) in text
    assert "could not be carried over" not in text and "to do:" not in text

    (folder / "office.toml").write_bytes(b"not toml at all [")
    lost = flat(run("export", "install", str(bundle), "--replace").output)
    assert ("Profile office: your office, property could not be carried over. Set it again: "
            "`rentalkit export set office <value name> <your value>`.") in lost
    assert "kept what you had" not in lost
    assert "to do: profile office needs your own property" in lost


def test_the_exports_page_says_what_was_kept_and_what_was_lost(tmp_path, monkeypatch) -> None:
    web: Browser = browser(tmp_path, monkeypatch)
    installed(web.folder)
    assert web.install({"office.toml": SECOND.encode()}, replace=True).status_code == 303
    notices = web.notices()
    assert "1 profile(s) replaced (office); 0 code table(s) written." in notices
    assert ("Profile office kept what you had for office, where the upload has another value. "
            "If you did not set it yourself, take the uploaded one: open the profile file and "
            "write it under [values].") in notices

    (web.folder / "office.toml").write_bytes(b"not toml at all [")
    assert web.install({"office.toml": SECOND.encode()}, replace=True).status_code == 303
    notices = web.notices()
    assert ("Profile office: your office, property could not be carried over. Open the "
            "profile file and write it under [values] again.") in notices
    assert not any("kept what you had" in notice for notice in notices)
