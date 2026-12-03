"""What an installed bundle may cost the machine it runs on.

The limits on a bundle used to count bytes only, while the cost is by row and by line: a
few kilobytes of zip file could hold a table of millions of rows, a profile of hundreds
of thousands of fields, or a line that made saving one value take minutes. A code table
now has a limit of rows and a profile a limit of size, and saving a value takes the same
short time whatever the lines of the profile hold. All data here is synthetic.
"""

from __future__ import annotations

import signal
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from rentalkit.errors import ConfigError, RentalkitError
from rentalkit.services import exports
from tests.unit.exports_harness import EXAMPLES, command_line, flat, run

needs_alarm = pytest.mark.skipif(not hasattr(signal, "SIGALRM"),
                                 reason="this system has no alarm signal")
COUNTS = '''description = "A count"
records = "origin"
format = "json"

[values]
code = ""

[[fields]]
name = "origin"
value = "origin"
table = "countries"

[[fields]]
name = "office"
value = "code"

[tables.countries]
file = "countries.csv"
keys = ["{iso3}"]
value = "code"
'''
TOO_LARGE = "is larger than 1 MB, the limit for a profile"


@contextmanager
def at_most(seconds: float) -> Iterator[None]:
    """Fail when the work inside takes longer, instead of waiting for it: without the
    limit under test it would take hours. Nothing here waits; the alarm only goes off
    when the work is far too slow."""

    def stop(signum, frame):
        raise AssertionError(f"this took more than {seconds:g} seconds")

    before = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def table(rows: int) -> str:
    return "iso3,code\n" + "".join(f"C{number:06d},{number}\n" for number in range(rows))


# ------------------------------------------------------------- saving a value


def slow_lines(length: int) -> str:
    """A profile that holds, as a text some field writes, a line that opens a bracket and
    never closes it: '[', `length` spaces and a letter."""
    line = "[" + " " * length + "x"
    return COUNTS + f'\n[[fields]]\nname = "note"\noptional = true\ntext = """\n{line}\n"""\n'


@needs_alarm
def test_saving_a_value_is_quick_whatever_the_lines_of_the_profile_hold(tmp_path) -> None:
    folder = tmp_path / "exports"
    folder.mkdir()
    (folder / "countries.csv").write_text(table(2))
    path = folder / "p.toml"
    path.write_text(slow_lines(50_000))
    with at_most(10):
        profile = exports.set_value(path, "code", "X1")
    assert profile.values == {"code": "X1"}
    text = path.read_text()
    assert 'code = "X1"\n' in text and "[" + " " * 50_000 + "x\n" in text, \
        "the value is set and the rest of the file is as it was"

    # The same when an install carries the value over into a new version of the profile.
    newer = slow_lines(60_000).encode()
    with at_most(10):
        report = exports.install_files({"p.toml": newer}, folder, replace=True)
    assert report.replaced == ["p"] and not report.lost
    assert exports.load_profile(path).values == {"code": "X1"}


@needs_alarm
def test_a_long_line_that_only_looks_like_the_value_costs_no_time_either(tmp_path) -> None:
    # Inside a longer text among the constants: the name of the value, "=", a number,
    # a long run of blanks and a letter. It is not the value, so nothing is written.
    line = "code = 5" + " " * 50_000 + "x"
    text = COUNTS.replace('code = ""', f'note = """\n{line}\n"""\ncode = ""')
    path = tmp_path / "p.toml"
    path.write_text(text)
    assert exports.load_profile(path).values == {"note": line + "\n", "code": ""}
    with at_most(10), pytest.raises(RentalkitError) as refused:
        exports.set_value(path, "code", "X1")
    assert str(refused.value) == ("cannot set code in p.toml automatically: open the file "
                                  "and write it under [values] by hand")
    assert path.read_text() == text, "nothing was written"


@pytest.mark.parametrize(("line", "after"), [
    ('code = ""', 'code = "X1"'),
    ('code = ""   # yours', 'code = "X1"   # yours'),
    ('code = "old # not a comment"\t# a comment', 'code = "X1"\t# a comment'),
    ("code = 'old'   ", 'code = "X1"'),
    ('  code="old"#c', '  code = "X1"#c'),
])
def test_the_line_of_the_value_keeps_its_comment(tmp_path, line, after) -> None:
    path = tmp_path / "p.toml"
    path.write_text(COUNTS.replace('code = ""', line))
    assert exports.set_value(path, "code", "X1").values == {"code": "X1"}
    assert path.read_text() == COUNTS.replace('code = ""', after)


def test_a_number_keeps_its_comment_too(tmp_path) -> None:
    text = COUNTS.replace('code = ""', "code = 5   # rooms")
    path = tmp_path / "p.toml"
    path.write_text(text)
    assert exports.set_value(path, "code", "7").values == {"code": 7}
    assert path.read_text() == text.replace("code = 5   # rooms", "code = 7   # rooms")


@pytest.mark.parametrize("header", ["[values]", "[ values ]", "  [values]  # yours",
                                    "[values]\t", "[\tvalues ] # a comment"])
def test_the_values_are_found_however_their_heading_is_written(tmp_path, header) -> None:
    path = tmp_path / "p.toml"
    path.write_text(COUNTS.replace("[values]", header))
    assert exports.set_value(path, "code", "X1").values == {"code": "X1"}
    assert path.read_text() == COUNTS.replace("[values]", header).replace(
        'code = ""', 'code = "X1"'), "one line changed and nothing else"


def test_a_line_of_another_section_is_not_taken_for_the_value(tmp_path) -> None:
    # `value` is the name of a constant here, and also a setting of every table.
    text = COUNTS.replace('code = ""', 'value = ""').replace('value = "code"\n\n[tables',
                                                             'value = "value"\n\n[tables')
    path = tmp_path / "p.toml"
    path.write_text(text)
    assert exports.set_value(path, "value", "X1").values == {"value": "X1"}
    assert path.read_text() == text.replace('value = ""', 'value = "X1"')
    assert exports.load_profile(path).tables["countries"].value == "code"


def test_saving_a_value_changes_that_value_and_nothing_else(tmp_path) -> None:
    # The constant is written with a quoted name, which the tool does not edit, and is
    # called like a setting of a field. Saving the value it already has used to rename
    # the first field without a word.
    text = COUNTS.replace('code = ""', '"name" = "x"').replace('value = "code"',
                                                                'value = "name"')
    path = tmp_path / "p.toml"
    path.write_text(text)
    assert exports.load_profile(path).values == {"name": "x"}
    for wanted in ("x", "y"):
        with pytest.raises(RentalkitError) as refused:
            exports.set_value(path, "name", wanted)
        assert str(refused.value) == ("cannot set name in p.toml automatically: open the "
                                      "file and write it under [values] by hand")
        assert path.read_text() == text, "nothing was written"
    assert [spec.name for spec in exports.load_profile(path).fields] == ["origin", "office"]


# ---------------------------------------------------------------- code tables


def test_a_code_table_has_a_limit_of_rows(tmp_path, monkeypatch) -> None:
    assert exports.MAX_TABLE_ROWS == 500_000
    monkeypatch.setattr(exports, "MAX_TABLE_ROWS", 1000)
    (tmp_path / "p.toml").write_text(COUNTS)
    profile = exports.load_profile(tmp_path / "p.toml")
    (tmp_path / "countries.csv").write_text(table(1000))
    assert len(exports.load_tables(profile)["countries"].index) == 1000, "the limit itself is fine"

    (tmp_path / "countries.csv").write_text(table(1001))
    with pytest.raises(ConfigError) as refused:
        exports.load_tables(profile)
    assert str(refused.value) == (f"profile p: code table {tmp_path / 'countries.csv'} has "
                                  "more than 1,000 rows, the limit for a code table")


def test_reading_stops_at_the_limit(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(exports, "MAX_TABLE_ROWS", 10)
    (tmp_path / "p.toml").write_text(COUNTS)
    profile = exports.load_profile(tmp_path / "p.toml")
    # Far behind the limit the file is not text any more. Reading it to its end would
    # stumble there; reading row by row never gets that far.
    (tmp_path / "countries.csv").write_bytes(table(20_000).encode() + b"\xff\xfe broken\n")
    with pytest.raises(ConfigError, match="has more than 10 rows, the limit for a code table"):
        exports.load_tables(profile)


def test_a_bundle_with_such_a_table_is_not_installed(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(exports, "MAX_TABLE_ROWS", 1000)
    target = tmp_path / "exports"
    bundle = {"p.toml": COUNTS.encode(), "countries.csv": table(1001).encode()}
    with pytest.raises(ConfigError) as refused:
        exports.install_files(bundle, target)
    assert str(refused.value) == ("profile p: code table countries.csv has more than 1,000 "
                                  "rows, the limit for a code table")
    assert not target.exists(), "nothing was installed"

    # Under an installed profile that is not part of the bundle it is refused as well.
    exports.install_files({**bundle, "countries.csv": table(5).encode()}, target)
    with pytest.raises(ConfigError, match="p cannot use it: code table countries.csv has more "
                                          "than 1,000 rows, the limit for a code table"):
        exports.install_files({"countries.csv": table(1001).encode()}, target)
    assert (target / "countries.csv").read_text() == table(5)


# ------------------------------------------------------------------- profiles


def padded(size: int) -> bytes:
    """The count above as a file of exactly `size` bytes: the rest is a comment."""
    data = COUNTS.encode()
    return data + b"# " + b"x" * (size - len(data) - 3) + b"\n"


def test_a_profile_file_has_a_limit_of_size(tmp_path) -> None:
    assert exports.MAX_PROFILE_BYTES == 1_000_000
    path = tmp_path / "p.toml"
    path.write_bytes(padded(1_000_000))
    assert exports.load_profile(path).values == {"code": ""}, "the limit itself is fine"

    path.write_bytes(padded(1_000_001))
    with pytest.raises(ConfigError) as refused:
        exports.load_profile(path)
    assert str(refused.value) == f"export profile {path} {TOO_LARGE}"
    with pytest.raises(ConfigError) as refused:
        exports.set_value(path, "code", "X1")
    assert str(refused.value) == f"export profile {path} {TOO_LARGE}"
    assert path.read_bytes() == padded(1_000_001)

    # It never hides the profiles that are fine, and it is not read to be listed.
    (tmp_path / "good.toml").write_text(COUNTS)
    good, problems = exports.find_profiles(tmp_path)
    assert [profile.name for profile in good] == ["good"]
    assert problems == [f"export profile {path} {TOO_LARGE}"]


def test_a_bundle_with_such_a_profile_is_not_installed(tmp_path) -> None:
    target = tmp_path / "exports"
    bundle = {"big.toml": padded(1_000_001), "countries.csv": table(2).encode()}
    with pytest.raises(ConfigError) as refused:
        exports.install_files(bundle, target)
    assert str(refused.value) == f"export profile big.toml {TOO_LARGE}"
    assert not target.exists(), "nothing was installed"


def test_replacing_a_profile_that_is_too_large_says_which_values_to_set_again(tmp_path) -> None:
    target = tmp_path / "exports"
    exports.install_files({"p.toml": COUNTS.encode(), "countries.csv": table(2).encode()},
                          target)
    # Put there by hand, or installed before there was a limit.
    (target / "p.toml").write_bytes(padded(1_000_001).replace(b'code = ""', b'code = "M1"'))
    report = exports.install_files({"p.toml": COUNTS.encode()}, target, replace=True)
    assert report.replaced == ["p"]
    assert report.lost == {"p": ["code"]}, "the old file was not read, so it may have held one"
    assert report.todo == {"p": ["code"]}


def test_the_command_line_says_both_in_one_line(tmp_path, monkeypatch) -> None:
    base = command_line(tmp_path, monkeypatch)
    assert run("export", "install", str(EXAMPLES)).exit_code == 0
    folder = base / "exports"
    (folder / "big.toml").write_bytes(padded(1_000_001))
    listed = run("export", "list")
    assert listed.exit_code == 0, listed.output
    text = flat(listed.output)
    assert "not usable: export profile" in text and f"big.toml {TOO_LARGE}" in text
    assert "statistics-example" in text
    (folder / "big.toml").unlink()

    bundle = base / "bundle"
    bundle.mkdir()
    (bundle / "big.toml").write_bytes(padded(1_000_001))
    refused = run("export", "install", str(bundle))
    assert refused.exit_code == 1
    assert f"error: export profile big.toml {TOO_LARGE}" in flat(refused.output)

    monkeypatch.setattr(exports, "MAX_TABLE_ROWS", 1000)
    (bundle / "big.toml").write_text(COUNTS)
    (bundle / "countries.csv").write_text(table(1001))
    refused = run("export", "install", str(bundle))
    assert refused.exit_code == 1
    assert ("error: profile big: code table countries.csv has more than 1,000 rows, the "
            "limit for a code table") in flat(refused.output)
    assert sorted(path.name for path in folder.iterdir()) == sorted(
        path.name for path in Path(EXAMPLES).iterdir()), "nothing was installed"
