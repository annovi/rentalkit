"""Names that are too long for a file are names of files that are not there.

A file system holds names of about 255 bytes. A profile that is asked for by a longer
name does not exist, which says nothing about the exports folder. A code table of such a
name is a missing table, and must not cost the page that lists every profile. A bundle
cannot bring a file of such a name. All data here is synthetic.
"""

from __future__ import annotations

import pytest

from rentalkit.errors import RentalkitError
from rentalkit.services import exports
from tests.unit.exports_harness import DAILY_COUNT, browser, command_line, flat, run, zipped

# A name a profile may give a table (at most 200 characters) that no file system holds as
# a file name: each of its characters takes four bytes.
LONG_TABLE = "\U0001D49C" * 150 + ".csv"
LOOKUP = ('records = "origin"\nformat = "csv"\n\n[[fields]]\nname = "origin"\n'
          'value = "origin"\ntable = "codes"\n\n[tables.codes]\n'
          f'file = "{LONG_TABLE}"\nkeys = ["{{iso3}}"]\nvalue = "code"\n')
MISSING = (f"code table {LONG_TABLE} is missing: install the bundle again, or copy the file "
           "next to the profile")


def test_a_profile_name_too_long_for_a_file_is_an_unknown_profile(tmp_path, monkeypatch) -> None:
    base = command_line(tmp_path, monkeypatch)
    folder = base / "exports"
    exports.install_files({"count.toml": DAILY_COUNT.encode()}, folder)
    name = "n" * 300
    with pytest.raises(RentalkitError) as refused:
        exports.get_profile(folder, name)
    assert str(refused.value) == (
        f"no export profile named {name!r} in {folder} (available: count)")

    asked = run("export", "run", name, "--date", "2027-03-10")
    text = flat(asked.output)
    assert asked.exit_code == 1 and "error: no export profile named" in text
    assert "cannot look into the exports folder" not in text, \
        "the folder is fine: it is the name that does not exist"


def test_a_table_name_too_long_for_a_file_is_a_missing_table(tmp_path, monkeypatch) -> None:
    base = command_line(tmp_path, monkeypatch)
    folder = base / "exports"
    exports.install_files({"count.toml": DAILY_COUNT.encode()}, folder)
    (folder / "lookup.toml").write_text(LOOKUP)

    profile = exports.load_profile(folder / "lookup.toml")
    assert exports.table_problems(profile) == [MISSING]

    listed = run("export", "list")
    text = flat(listed.output)
    assert listed.exit_code == 0, "the list of profiles is still there"
    assert "count" in text and f"to do: profile lookup: {MISSING}" in text
    written = run("export", "run", "lookup", "--date", "2027-03-10")
    assert written.exit_code == 1 and isinstance(written.exception, SystemExit)
    assert f"error: profile lookup: {MISSING}" in flat(written.output)

    web = browser(tmp_path / "web", monkeypatch)
    exports.install_files({"count.toml": DAILY_COUNT.encode()}, web.folder)
    (web.folder / "lookup.toml").write_text(LOOKUP)
    page = web.client.get("/exports")
    assert page.status_code == 200, "one profile must not cost the page of all of them"
    assert f"Not ready: {MISSING}." in web.notices()
    assert "<h2>count</h2>" in page.text


def test_a_bundle_that_needs_such_a_table_is_refused_in_one_sentence(tmp_path) -> None:
    folder = tmp_path / "exports"
    exports.install_files({"count.toml": DAILY_COUNT.encode()}, folder)
    with pytest.raises(RentalkitError) as refused:
        exports.install_files({"lookup.toml": LOOKUP.encode()}, folder)
    assert str(refused.value) == (
        f"profile lookup needs the code table {LONG_TABLE}, which is neither in the bundle "
        f"nor in {folder}")
    assert not (folder / "lookup.toml").exists()


def test_a_bundle_cannot_bring_a_file_name_that_long(tmp_path, monkeypatch) -> None:
    name = "t" * 300 + ".csv"
    rule = "the file name of a profile or a code table has at most 200 characters"
    bundle = zipped(tmp_path / "bundle.zip", {"count.toml": DAILY_COUNT.encode(),
                                               name: b"iso3,code\nDEU,1\n"})
    with pytest.raises(RentalkitError) as refused:
        exports.install_profiles(bundle, tmp_path / "exports")
    assert str(refused.value) == f"{name[:200]!r}...: {rule}"
    assert not (tmp_path / "exports").exists()

    web = browser(tmp_path / "web", monkeypatch)
    answer = web.install({name: b"iso3,code\nDEU,1\n"})
    assert answer.status_code == 400, "the error page, not a bare Internal Server Error"
    assert rule in flat(answer.text)
    assert not web.folder.exists(), "nothing was installed"
