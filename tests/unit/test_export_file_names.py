"""The name a profile gives its file ends in .json, .csv or .txt.

`export run` writes into the folder it is run from, often the checkout of a public
repository. With these three endings every name a profile can choose is one that git
ignores there, and no profile can name a file such as README.md, which the command would
replace. All data here is synthetic.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import pytest

from rentalkit.errors import ConfigError
from rentalkit.services import exports
from tests.fakes import make_reservation
from tests.unit.exports_harness import EXAMPLES, command_line, flat, run

ROOT = Path(__file__).resolve().parents[2]
RULE = "filename: Value error, a file name ends in .json, .csv or .txt"


def counts(filename: str) -> str:
    """A head count by origin whose file gets this name."""
    return ('records = "origin"\nformat = "json"\n'
            f'filename = "{filename}"\n'
            '[[fields]]\nname = "origin"\nvalue = "origin"\n'
            '[[fields]]\nname = "persons"\nvalue = "persons"\n')


def load(folder: Path, filename: str) -> exports.Profile:
    path = folder / "p.toml"
    path.write_text(counts(filename))
    return exports.load_profile(path)


@pytest.mark.parametrize("filename", [
    "guests_{period}.dat", "guests_{period}", "{period}", "notes", "export.xml", "README.md",
    "pyproject.toml", "config.toml", "arrivals_{period}.json.bak", "arrivals.{period}",
    "arrivals_{period}.JSON", "guests_{period}.Txt", "arrivals_{period}.json ", "x" * 120,
])
def test_a_file_name_with_another_ending_is_refused(tmp_path, filename) -> None:
    with pytest.raises(ConfigError, match=re.escape(RULE)) as refused:
        load(tmp_path, filename)
    assert str(refused.value) == f"invalid export profile {tmp_path / 'p.toml'}: {RULE}"


def test_the_three_endings_and_the_default_name_are_fine(tmp_path) -> None:
    for filename, written in (("arrivals_{period}.json", "arrivals_2027-03.json"),
                              ("{period}.csv", "2027-03.csv"),
                              ("guests_{period}.txt", "guests_2027-03.txt"),
                              ("x" * 116 + ".txt", "x" * 116 + ".txt"),
                              ("", "p_2027-03.json")):
        assert exports._file_name(load(tmp_path, filename), "2027-03") == written
    for path in EXAMPLES.glob("*.toml"):
        assert exports.load_profile(path).filename.endswith((".json", ".txt")), path.name


def test_such_a_profile_is_not_installed_and_replaces_no_file(tmp_path, monkeypatch) -> None:
    arrival = date(2027, 3, 10)
    base = command_line(tmp_path, monkeypatch, [
        make_reservation("1", "HMSYNTH001", adults=2, country="DE", arrival=arrival,
                         departure=date(2027, 3, 14))])
    with pytest.raises(ConfigError, match=f"invalid export profile odd.toml: {re.escape(RULE)}"):
        exports.install_files({"odd.toml": counts("README.md").encode()}, base / "exports")
    assert not (base / "exports").exists()

    # A profile somebody put into the folder by hand, and a file of that name where the
    # command is run.
    (base / "exports").mkdir()
    (base / "exports" / "odd.toml").write_text(counts("README.md"))
    readme = base / "work" / "README.md"
    readme.write_text("# The notes of this folder\n")
    refused = run("export", "run", "odd", "--month", "2027-03")
    assert refused.exit_code == 1
    text = flat(refused.output)
    assert "error: invalid export profile" in text and "a file name ends in .json, .csv or .txt" \
        in text
    assert readme.read_text() == "# The notes of this folder\n", "the file there is untouched"
    assert [path.name for path in (base / "work").iterdir()] == ["README.md"]
    listed = flat(run("export", "list").output)
    assert "not usable: invalid export profile" in listed and "odd.toml: filename" in listed


def test_git_ignores_every_name_an_export_file_can_have() -> None:
    lines = (ROOT / ".gitignore").read_text().splitlines()
    for rule in ("*.csv", "/*.json", "/*.txt"):
        assert rule in lines, "at the top of the checkout, where `export run` is usually run"
    # The folder of the examples is the other place the README runs a command for. Only
    # the example tables are kept there: an export file written next to them is ignored.
    for rule in ("!docs/examples/exports/*-example.csv", "/docs/examples/exports/*.json",
                 "/docs/examples/exports/*.txt"):
        assert rule in lines
    assert not any(line.startswith("!") and line.endswith("*.csv")
                   and "-example" not in line for line in lines), \
        "no exception that would let any .csv back in"
    tables = sorted(path.name for path in EXAMPLES.glob("*.csv"))
    assert tables and all(name.endswith("-example.csv") for name in tables)
