"""The code tables of one profile have a limit of rows together, not only each by itself.

A profile may read the same file under several table names, and each name keeps its own
copy of the rows at every export. With a limit for one table only, a profile of a few
hundred bytes that names one large table ten times cost ten times the memory. The tables
of a profile now have a limit together: it is checked when a bundle is installed, when a
table is replaced under a profile that is already there, and at every export. All data
here is synthetic.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rentalkit.errors import ConfigError
from rentalkit.services import exports
from tests.unit.exports_harness import browser, command_line, flat, run

TOGETHER = "above 10 rows together, the limit for one profile"


def lookups(names: int) -> str:
    """A count by origin that reads countries.csv under `names` table names."""
    tables = "".join(
        f'\n[[fields]]\nname = "origin{number}"\nvalue = "origin"\ntable = "t{number}"\n'
        f'\n[tables.t{number}]\nfile = "countries.csv"\nkeys = ["{{iso3}}"]\nvalue = "code"\n'
        for number in range(names))
    return f'records = "origin"\nformat = "csv"\nperiod = "day"\n{tables}'


def table(rows: int) -> str:
    return "iso3,code\n" + "".join(f"C{number:03d},{number}\n" for number in range(rows))


@pytest.fixture(autouse=True)
def small_limit(monkeypatch) -> None:
    assert exports.MAX_ROWS_TOGETHER == 1_000_000, "two tables of the largest size"
    monkeypatch.setattr(exports, "MAX_ROWS_TOGETHER", 10)


def test_a_file_read_under_several_names_counts_each_time(tmp_path) -> None:
    (tmp_path / "countries.csv").write_text(table(5))
    (tmp_path / "two.toml").write_text(lookups(2))
    loaded = exports.load_tables(exports.load_profile(tmp_path / "two.toml"))
    assert [found.rows for found in loaded.values()] == [5, 5], "the limit itself is fine"

    (tmp_path / "three.toml").write_text(lookups(3))
    with pytest.raises(ConfigError) as refused:
        exports.load_tables(exports.load_profile(tmp_path / "three.toml"))
    assert str(refused.value) == (
        f"profile three: code table {tmp_path / 'countries.csv'} brings the tables of this "
        f"profile {TOGETHER}")


def test_reading_stops_where_the_limit_is_passed(tmp_path) -> None:
    # Behind the limit the file is not text any more: reading it to its end would stumble
    # there, and reading row by row never gets that far.
    (tmp_path / "countries.csv").write_bytes(table(2000).encode() + b"\xff\xfe broken\n")
    (tmp_path / "one.toml").write_text(lookups(1))
    with pytest.raises(ConfigError, match=TOGETHER):
        exports.load_tables(exports.load_profile(tmp_path / "one.toml"))


def test_a_bundle_whose_profile_passes_the_limit_is_not_installed(tmp_path) -> None:
    target = tmp_path / "exports"
    bundle = {"three.toml": lookups(3).encode(), "countries.csv": table(5).encode()}
    with pytest.raises(ConfigError) as refused:
        exports.install_files(bundle, target)
    assert str(refused.value) == (
        f"profile three: code table countries.csv brings the tables of this profile {TOGETHER}")
    assert not target.exists(), "nothing was installed"

    report = exports.install_files({**bundle, "countries.csv": table(3).encode()}, target)
    assert report.installed == ["three"], "three times three rows are within the limit"


def test_a_new_table_under_an_installed_profile_is_checked_too(tmp_path) -> None:
    target = tmp_path / "exports"
    exports.install_files({"three.toml": lookups(3).encode(),
                           "countries.csv": table(3).encode()}, target)
    # The table alone comes again, larger: the installed profile reads it three times.
    with pytest.raises(ConfigError) as refused:
        exports.install_files({"countries.csv": table(5).encode()}, target)
    assert ("the installed profile three reads, and three cannot use it: code table "
            f"countries.csv brings the tables of this profile {TOGETHER}. Nothing was "
            "installed.") in str(refused.value)
    assert (target / "countries.csv").read_text() == table(3)


def profile_in(folder: Path) -> None:
    """A profile that passes the limit, as somebody put it into the exports folder."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "three.toml").write_text(lookups(3))
    (folder / "countries.csv").write_text(table(5))


def test_export_run_and_the_check_page_refuse_it_in_one_sentence(tmp_path, monkeypatch) -> None:
    base = command_line(tmp_path, monkeypatch)
    profile_in(base / "exports")
    written = run("export", "run", "three", "--date", "2027-03-10")
    text = flat(written.output)
    assert written.exit_code == 1 and isinstance(written.exception, SystemExit)
    assert "error: profile three: code table" in text and TOGETHER in text
    assert list((base / "work").iterdir()) == [], "no file was written"

    web = browser(tmp_path / "web", monkeypatch)
    profile_in(web.folder)
    checked = web.check("three", day="2027-03-10")
    assert checked.status_code == 400, "the error page, not a bare Internal Server Error"
    assert TOGETHER in flat(checked.text)
    assert web.client.get("/exports").status_code == 200, "the list of profiles is still there"
