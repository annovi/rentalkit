"""One install reads a limited number of rows of code tables.

When a bundle is checked, every profile reads its tables by itself. Two hundred small
profiles over one large table therefore took minutes to install, and so did a new table
that many installed profiles read: the limits for one table and for one profile do not
count the profiles. An install now reads up to a limit of rows over all the profiles it
checks, and says what to do when a bundle needs more. All data here is synthetic.
"""

from __future__ import annotations

import pytest

from rentalkit.errors import RentalkitError
from rentalkit.services import exports
from tests.unit.exports_harness import browser, command_line, flat, run, zipped

PROFILE = (b'records = "origin"\nformat = "json"\n\n'
           b'[[fields]]\nname = "origin"\nvalue = "origin"\ntable = "codes"\n\n'
           b'[tables.codes]\nfile = "countries.csv"\nkeys = ["{iso3}"]\nvalue = "code"\n')
TOO_MUCH = (
    "checking this bundle means reading more than 20 rows of code tables, because every "
    "profile reads its tables by itself. Nothing was installed. Install the bundle in parts: "
    "the code tables with a few of the profiles first, then the others. If very many "
    "installed profiles read one of its tables, move those you do not use out of the exports "
    "folder first.")


def table(rows: int) -> bytes:
    return ("iso3,code\n" + "".join(f"C{number:03d},{number}\n" for number in range(rows))
            ).encode()


def readers(count: int, first: int = 1) -> dict[str, bytes]:
    """This many profiles that each look the origin up in countries.csv."""
    return {f"office-{number:02d}.toml": PROFILE for number in range(first, first + count)}


@pytest.fixture(autouse=True)
def small_limit(monkeypatch) -> None:
    assert exports.MAX_ROWS_CHECKED == 5_000_000, "ten tables of the largest size"
    monkeypatch.setattr(exports, "MAX_ROWS_CHECKED", 20)


def test_the_profiles_of_a_bundle_are_counted_together(tmp_path) -> None:
    target = tmp_path / "exports"
    with pytest.raises(RentalkitError) as refused:
        exports.install_files({**readers(5), "countries.csv": table(5)}, target)
    assert str(refused.value) == TOO_MUCH
    assert not target.exists(), "nothing was installed"

    report = exports.install_files({**readers(4), "countries.csv": table(5)}, target)
    assert len(report.installed) == 4, "four times five rows are within the limit"

    # In parts, as the message says: the other profiles come without the table, which is
    # there and is not read again.
    report = exports.install_files(readers(8, first=5), target)
    assert len(report.installed) == 8


def test_the_installed_profiles_that_read_a_new_table_are_counted(tmp_path) -> None:
    target = tmp_path / "exports"
    exports.install_files({**readers(5), "countries.csv": table(1)}, target)

    # The table alone comes again, larger: each of the five installed profiles reads it.
    with pytest.raises(RentalkitError) as refused:
        exports.install_files({"countries.csv": table(5)}, target)
    assert str(refused.value) == TOO_MUCH
    assert (target / "countries.csv").read_bytes() == table(1), "the old table is still there"

    (target / "office-05.toml").unlink()  # one profile that is not used is moved away
    report = exports.install_files({"countries.csv": table(5)}, target)
    assert report.tables == ["countries.csv"]
    assert report.shared == {"countries.csv": [f"office-{number:02d}" for number in range(1, 5)]}


def test_both_kinds_of_reader_count_towards_the_same_limit(tmp_path) -> None:
    target = tmp_path / "exports"
    exports.install_files({**readers(3), "countries.csv": table(1)}, target)
    # Two new profiles and the three installed ones read the new table: 25 rows.
    with pytest.raises(RentalkitError) as refused:
        exports.install_files({**readers(2, first=4), "countries.csv": table(5)}, target)
    assert str(refused.value) == TOO_MUCH
    assert sorted(path.name for path in target.glob("*.toml")) == sorted(readers(3))


def test_export_install_and_the_exports_page_say_it_in_one_sentence(
    tmp_path, monkeypatch
) -> None:
    bundle = {**readers(5), "countries.csv": table(5)}
    base = command_line(tmp_path, monkeypatch)
    failed = run("export", "install", str(zipped(tmp_path / "bundle.zip", bundle)))
    assert failed.exit_code == 1 and isinstance(failed.exception, SystemExit)
    assert f"error: {TOO_MUCH}" in flat(failed.output)
    assert not (base / "exports").exists()

    web = browser(tmp_path / "web", monkeypatch)
    answer = web.install(bundle)
    assert answer.status_code == 400, "the error page, not a bare Internal Server Error"
    assert TOO_MUCH in flat(answer.text)
    assert not web.folder.exists()
