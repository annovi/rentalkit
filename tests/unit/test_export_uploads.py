"""Two bundles that are fine and used to be refused with a message about something else.

A code table whose text happens to begin with the letters PK was taken for a zip file when
it was uploaded, and a zip file that holds only code tables (the way to refresh them) was
answered with "no profile or code table found". All data here is synthetic.
"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import date
from pathlib import Path

import pytest

from rentalkit.errors import RentalkitError
from rentalkit.services import exports
from tests.fakes import make_reservation
from tests.unit.exports_harness import EXAMPLES, browser, command_line, flat, run, zipped

# A table whose first column is named PK, as a primary key often is.
PK_TABLE = b"PK;name\nDEU;Germany\nFRA;France\n"
BY_PK = b'''description = "Arrivals by the name of the country"
records = "origin"
format = "json"

[[fields]]
name = "origin"
value = "origin"
table = "names"

[[fields]]
name = "persons"
value = "persons"

[tables.names]
file = "pk.csv"
delimiter = ";"
keys = ["{PK}"]
value = "name"
'''
TOWNS = (EXAMPLES / "towns-example.csv").read_bytes()
NOTHING_FOUND = "no profile (.toml) or code table (.csv)"


def archive(members: dict[str, bytes]) -> bytes:
    """A zip file with these members, as the bytes a browser hands over."""
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w") as written:
        for name, data in members.items():
            written.writestr(name, data)
    return held.getvalue()


def test_an_uploaded_table_that_begins_with_PK_is_a_table() -> None:
    assert PK_TABLE.startswith(b"PK"), "what a zip file begins with, too"
    files = exports.uploaded_files([("by-pk.toml", BY_PK), ("pk.csv", PK_TABLE)])
    assert files == {"by-pk.toml": BY_PK, "pk.csv": PK_TABLE}
    # The name says what a file is: one that is named as a profile is read as a profile.
    assert exports.uploaded_files([("odd.toml", b"PK = 1\n")]) == {"odd.toml": b"PK = 1\n"}


def test_such_a_table_installs_from_the_exports_page_and_is_used(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch, [
        make_reservation("1", "HMSYNTH001", adults=2, country="DE",
                         arrival=date(2027, 3, 10), departure=date(2027, 3, 14))])
    answer = web.install({"by-pk.toml": BY_PK, "pk.csv": PK_TABLE})
    assert answer.status_code == 303, flat(answer.text)
    assert "1 profile(s) installed (by-pk); 1 code table(s) written." in web.notices()
    assert (web.folder / "pk.csv").read_bytes() == PK_TABLE
    written = web.download("by-pk", month="2027-03")
    assert written.status_code == 200
    assert json.loads(written.content) == [{"origin": "Germany", "persons": 2}]


@pytest.mark.parametrize("inside", ["towns-example.csv", "tables/towns-example.csv",
                                    "bundle/2027/towns-example.csv"])
def test_a_zip_file_that_holds_only_code_tables_is_a_bundle(tmp_path, inside) -> None:
    source = zipped(tmp_path / "tables.zip", {inside: TOWNS, "README.md": b"# Notes\n"})
    assert exports.bundle_files(source) == {"towns-example.csv": TOWNS}
    assert exports.uploaded_files([("tables.zip", source.read_bytes())]) == {
        "towns-example.csv": TOWNS}


def test_without_a_profile_the_tables_of_the_top_level_are_taken(tmp_path) -> None:
    source = zipped(tmp_path / "tables.zip", {
        "old/towns-example.csv": b"code,town\n1,Old\n",
        "towns-example.csv": TOWNS,
        "countries-example.csv": b"iso3,code\nDEU,1\n",
        "old/deeper/origins-example.csv": b"country,code\nDE,1\n",
    })
    assert sorted(exports.bundle_files(source)) == ["countries-example.csv", "towns-example.csv"]
    assert exports.bundle_files(source)["towns-example.csv"] == TOWNS, \
        "the one at the top, not the copy in a folder below"

    # With a profile it is as it was: the files next to the first profile, nothing else.
    beside = zipped(tmp_path / "bundle.zip", {
        "towns-example.csv": TOWNS,
        "office/by-pk.toml": BY_PK,
        "office/pk.csv": PK_TABLE,
    })
    assert sorted(exports.bundle_files(beside)) == ["by-pk.toml", "pk.csv"]


def test_refreshing_the_tables_from_a_zip_file_works_on_both_surfaces(
    tmp_path, monkeypatch
) -> None:
    base = command_line(tmp_path, monkeypatch)
    assert run("export", "install", str(EXAMPLES)).exit_code == 0
    newer = TOWNS + b"99999,Newtown Example\n"
    source = zipped(base / "tables.zip", {"tables/towns-example.csv": newer})
    refreshed = run("export", "install", str(source))
    assert refreshed.exit_code == 0, refreshed.output
    assert "Code tables written: 1" in flat(refreshed.output)
    assert (base / "exports" / "towns-example.csv").read_bytes() == newer

    web = browser(tmp_path / "web", monkeypatch)
    answer = web.install({"tables.zip": source.read_bytes()})
    assert answer.status_code == 303, flat(answer.text)
    assert "1 code table(s) written." in web.notices()
    assert (web.folder / "towns-example.csv").read_bytes() == newer


def test_what_is_no_bundle_is_still_refused_with_the_right_words(tmp_path, monkeypatch) -> None:
    notes = zipped(tmp_path / "notes.zip", {"README.md": b"# Notes\n", "run.sh": b"true\n"})
    with pytest.raises(RentalkitError, match=r"no profile \(\.toml\) or code table \(\.csv\) "
                                             "found in"):
        exports.bundle_files(notes)
    with pytest.raises(RentalkitError, match="was found in the upload"):
        exports.uploaded_files([("notes.zip", notes.read_bytes())])

    # A file that begins like a zip file, is named like one and is not one.
    damaged = tmp_path / "damaged.zip"
    damaged.write_bytes(b"PK\x03\x04 this is not an archive")
    with pytest.raises(RentalkitError, match="cannot read the zip file damaged.zip"):
        exports.uploaded_files([("damaged.zip", damaged.read_bytes())])
    with pytest.raises(RentalkitError, match="cannot read the zip file upload"):
        exports.uploaded_files([("", b"PK\x03\x04 no name and no archive")])

    web = browser(tmp_path, monkeypatch)
    for files, said in (({"notes.zip": notes.read_bytes()}, NOTHING_FOUND),
                        ({"damaged.zip": damaged.read_bytes()}, "cannot read the zip file")):
        refused = web.install(files)
        assert refused.status_code == 400 and said in flat(refused.text)
    assert not Path(web.folder).exists(), "nothing was installed"
