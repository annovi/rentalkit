"""A code table that an install replaces under a profile which is not part of the bundle.

Code tables lie next to each other in the exports folder, so two bundles can bring a
table of the same file name. An install is refused when a profile that stays as it is
could not use the new table, and it says which other profiles now read it. All data here
is synthetic.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from rentalkit.errors import ConfigError
from rentalkit.services import exports
from rentalkit.services.documents import Vault
from tests.fakes import make_reservation
from tests.unit.exports_harness import browser, command_line, flat, run

MARCH = (date(2027, 3, 1), date(2027, 3, 31))
TABLE_A = b"iso3,code\nDEU,A-276\nFRA,A-250\n"
TABLE_B = b"iso3,code\nDEU,B-004\nFRA,B-006\n"
OTHER_COLUMNS = b"alpha3,code\nDEU,B-004\nFRA,B-006\n"
USED = ("the new table is now used there too. If that is not meant, give one of the two "
        "tables another file name and change the `file` line that names it.")
ADVICE = ("Nothing was installed. If these are two different tables, give one of them another "
          "file name and change the `file` line of its profile.")


def office(column: str = "iso3", note: str = "") -> bytes:
    """A count by origin whose codes come from countries.csv, looked up by `column`."""
    return f'''# Arrivals for an office that does not exist.{note}
records = "origin"
format = "json"

[[fields]]
name = "origin"
value = "origin"
table = "countries"

[[fields]]
name = "persons"
value = "persons"

[tables.countries]
file = "countries.csv"
keys = ["{{{column}}}"]
value = "code"
'''.encode()


BUNDLE_A = {"office-a.toml": office(), "countries.csv": TABLE_A}
BUNDLE_B = {"office-b.toml": office(), "countries.csv": TABLE_B}


@pytest.fixture
def folder(tmp_path) -> Path:
    target = tmp_path / "exports"
    exports.install_files(BUNDLE_A, target)
    return target


def origins(folder: Path, name: str, store, vault) -> list[str]:
    profile = exports.get_profile(folder, name)
    result = exports.run_export(profile, store, vault, start=MARCH[0], end=MARCH[1])
    assert result.complete
    return [record["origin"] for record in json.loads(result.content)]


def test_the_install_says_which_other_profile_reads_the_new_table(
    folder, store, tmp_path, secrets
) -> None:
    vault = Vault(tmp_path / "docs", secrets)
    store.upsert_reservations([make_reservation("1", "HMSYNTH001", adults=2, country="DE")])
    assert origins(folder, "office-a", store, vault) == ["A-276"]

    report = exports.install_files(BUNDLE_B, folder)
    assert report.installed == ["office-b"] and report.tables == ["countries.csv"]
    assert report.shared == {"countries.csv": ["office-a"]}, \
        "office-a was not in the bundle and reads the table the bundle replaced"
    assert origins(folder, "office-a", store, vault) == ["B-004"], \
        "which is why the owner has to be told"

    again = exports.install_files(BUNDLE_B, folder)
    assert again.unchanged == ["office-b"] and again.shared == {}, \
        "the same table again changes nothing for anybody"
    alone = exports.install_files({"countries.csv": TABLE_A}, folder)
    assert alone.tables == ["countries.csv"]
    assert alone.shared == {"countries.csv": ["office-a", "office-b"]}, \
        "a table installed by itself is read by the profiles that are there"


def test_a_table_that_another_profile_cannot_use_is_refused(folder) -> None:
    bundle = {"office-b.toml": office("alpha3"), "countries.csv": OTHER_COLUMNS}
    with pytest.raises(ConfigError) as refused:
        exports.install_files(bundle, folder)
    assert str(refused.value) == (
        "the bundle's code table countries.csv would replace the one that the installed "
        "profile office-a reads, and office-a cannot use it: code table countries.csv has no "
        f"column 'iso3'. {ADVICE}")
    assert sorted(path.name for path in folder.iterdir()) == ["countries.csv", "office-a.toml"]
    assert (folder / "countries.csv").read_bytes() == TABLE_A, "nothing was written"

    with pytest.raises(ConfigError, match="office-a cannot use it: code table countries.csv "
                                          "has no column 'iso3'"):
        exports.install_files({"countries.csv": OTHER_COLUMNS}, folder)
    assert (folder / "countries.csv").read_bytes() == TABLE_A

    # A file there that is not a usable profile reads nothing, so it has no say.
    (folder / "broken.toml").write_text('records = "nonsense"\n')
    (folder / "office-a.toml").unlink()
    report = exports.install_files(bundle, folder)
    assert report.installed == ["office-b"] and report.shared == {}


def test_a_profile_that_is_kept_must_be_able_to_use_the_new_table(folder) -> None:
    newer = {"office-a.toml": office("alpha3", " Second version."),
             "countries.csv": OTHER_COLUMNS}
    with pytest.raises(ConfigError) as refused:
        exports.install_files(newer, folder)
    assert str(refused.value) == (
        "profile office-a is installed in another version than the bundle's, and that "
        "version cannot use the bundle's code table countries.csv: code table countries.csv "
        "has no column 'iso3'. Nothing was installed. Install again and have the profiles "
        "you already have replaced: the values you filled in are carried over.")
    assert (folder / "countries.csv").read_bytes() == TABLE_A
    assert b"Second version" not in (folder / "office-a.toml").read_bytes()

    replaced = exports.install_files(newer, folder, replace=True)
    assert replaced.replaced == ["office-a"] and replaced.shared == {}
    assert exports.load_tables(exports.get_profile(folder, "office-a"))

    # A newer version whose table has the same columns: the profile that is kept reads
    # the refreshed table, as it always did, and nothing has to be said.
    exports.install_files(BUNDLE_A, folder, replace=True)
    kept = exports.install_files({"office-a.toml": office(note=" Third version."),
                                  "countries.csv": TABLE_B}, folder)
    assert kept.kept == ["office-a"] and kept.tables == ["countries.csv"]
    assert kept.shared == {}, "the profile is the bundle's own, in the owner's version"


def test_export_install_says_it_and_refuses_in_one_line(tmp_path, monkeypatch) -> None:
    base = command_line(tmp_path, monkeypatch)
    exports.install_files(BUNDLE_A, base / "exports")
    bundle = base / "bundle-b"
    bundle.mkdir()
    for name, data in BUNDLE_B.items():
        (bundle / name).write_bytes(data)

    installed = run("export", "install", str(bundle))
    assert installed.exit_code == 0, installed.output
    text = flat(installed.output)
    assert "Profiles installed: office-b" in text and "Code tables written: 1" in text
    assert f"Code table countries.csv is also read outside this bundle, by office-a: {USED}" \
        in text

    (bundle / "office-b.toml").write_bytes(office("alpha3"))
    (bundle / "countries.csv").write_bytes(OTHER_COLUMNS)
    refused = run("export", "install", str(bundle))
    assert refused.exit_code == 1
    text = flat(refused.output)
    assert ("error: the bundle's code table countries.csv would replace the one that the "
            "installed profile office-a reads, and office-a cannot use it") in text
    assert ADVICE in text and "Traceback" not in text
    assert (base / "exports" / "countries.csv").read_bytes() == TABLE_B


def test_the_exports_page_says_it_and_refuses_on_the_error_page(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch)
    exports.install_files(BUNDLE_A, web.folder)
    assert web.install(BUNDLE_B).status_code == 303
    notices = web.notices()
    assert "1 profile(s) installed (office-b); 1 code table(s) written." in notices
    assert f"Code table countries.csv is also read outside the upload, by office-a: {USED}" \
        in notices

    refused = web.install({"office-c.toml": office("alpha3"), "countries.csv": OTHER_COLUMNS})
    assert refused.status_code == 400
    assert "and office-a cannot use it: code table countries.csv has no column" in refused.text
    assert '<a href="/exports">Back to Exports</a>' in refused.text
    assert not (web.folder / "office-c.toml").exists()
    assert (web.folder / "countries.csv").read_bytes() == TABLE_B
