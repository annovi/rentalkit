"""What a profile calls things is plain text, like its instructions.

A profile comes from a bundle somebody else wrote, and its description, the names of its
values, fields and tables are printed on the terminal. An escape sequence in one of them
would clear the screen or recolour it and so hide the "to do" and "not usable" lines; a
line break would split a one-line message. Such a profile is refused, and the line that
refuses it holds no control character either. All data here is synthetic.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

import pytest

from rentalkit.errors import ConfigError
from rentalkit.services import exports
from tests.unit.exports_harness import EXAMPLES, command_line, flat, run

ESC = "\x1b"
# The way a TOML file writes the escape character inside a basic string.
CLEAR = r"\u001b[2J\u001b[1;31mALERT\u001b[0m"
NAME_RULE = "Value error, a name of at most 200 characters, without control characters"
LINE_RULE = "Value error, one line of at most 200 characters, without control characters"


def counts(description: str = "A count", value_name: str = "code", field_name: str = "origin",
           table_name: str = "countries", table_file: str = "countries.csv",
           extra: str = "") -> str:
    """A head count by origin in which every name a profile can choose is a parameter.
    Names are written as TOML basic strings, so an escape such as \\u001b stands for the
    character."""
    return f'''description = "{description}"
records = "origin"
format = "json"
{extra}
[values]
"{value_name}" = ""

[[fields]]
name = "{field_name}"
value = "origin"
table = "{table_name}"

[[fields]]
name = "office"
value = "{value_name}"

[tables."{table_name}"]
file = "{table_file}"
keys = ["{{iso3}}"]
value = "code"
'''


def load(folder: Path, text: str) -> exports.Profile:
    path = folder / "p.toml"
    path.write_text(text, encoding="utf-8")
    return exports.load_profile(path)


def controls(text: str) -> list[str]:
    return [char for char in text if unicodedata.category(char) == "Cc"]


@pytest.mark.parametrize(("changed", "where", "rule"), [
    ({"description": CLEAR + " an office"}, "description", LINE_RULE),
    ({"description": r"A count\nof two lines"}, "description", LINE_RULE),
    ({"description": r"A count\u009b2J"}, "description", LINE_RULE),
    ({"description": "x" * 201}, "description", LINE_RULE),
    ({"value_name": r"co\u001b[31mde"}, "values", NAME_RULE),
    ({"value_name": r"two\nlines"}, "values", NAME_RULE),
    ({"value_name": "v" * 201}, "values", NAME_RULE),
    ({"table_name": r"count\u001b[2Jries"}, "tables", NAME_RULE),
    ({"table_name": "t" * 201}, "tables", NAME_RULE),
    ({"field_name": r"reg\u001b[2J\u001b[32mion"}, "fields.0.name", NAME_RULE),
    ({"field_name": r"two\nlines"}, "fields.0.name", NAME_RULE),
    ({"field_name": r"tab\there"}, "fields.0.name", NAME_RULE),
    ({"field_name": "f" * 201}, "fields.0.name", NAME_RULE),
    ({"table_file": r"count\u001b[31mries.csv"}, "tables.countries.file", NAME_RULE),
    ({"table_file": "c" * 197 + ".csv"}, "tables.countries.file", NAME_RULE),
])
def test_a_name_that_is_not_plain_text_is_refused(tmp_path, changed, where, rule) -> None:
    with pytest.raises(ConfigError) as refused:
        load(tmp_path, counts(**changed))
    message = str(refused.value)
    assert f"{where}: {rule}" in message
    assert message.startswith(f"invalid export profile {tmp_path / 'p.toml'}: ")
    assert not controls(message), "one line that does nothing to a terminal"


def test_plain_names_are_as_free_as_before(tmp_path) -> None:
    for path in EXAMPLES.glob("*.toml"):
        exports.load_profile(path)
    profile = load(tmp_path, counts(
        description="Ankünfte nach Herkunft: Zählung für das Amt (JSON) " + "x" * 149,
        value_name="código de la casa", field_name="région d'origine (ISO)",
        table_name="país", table_file="countries 2027 (new).csv"))
    assert len(profile.description) == 200
    assert list(profile.values) == ["código de la casa"]
    assert profile.fields[0].name == "région d'origine (ISO)"
    assert profile.tables["país"].file == "countries 2027 (new).csv"
    assert exports.empty_values(profile) == ["código de la casa"]
    load(tmp_path, counts(field_name="f" * 200, value_name="v" * 200, table_name="t" * 200,
                          table_file="c" * 196 + ".csv"))


def test_the_line_that_refuses_a_profile_holds_no_control_character(tmp_path) -> None:
    # Names that never pass a rule, because the profile is refused for them: a setting
    # the tool does not know, and a field of a kind it does not know.
    unknown = counts(extra='"colo\\u001b[31mur" = "red"\n"two\\nlines" = 1\n')
    with pytest.raises(ConfigError) as refused:
        load(tmp_path, unknown)
    message = str(refused.value)
    assert not controls(message) and len(message.splitlines()) == 1
    assert "colo?[31mur: Extra inputs are not permitted" in message
    assert "two?lines: Extra inputs are not permitted" in message

    # A table that is named by a field and not described: the name is quoted as written.
    lost_table = counts().replace('[tables."countries"]', '[tables."other"]').replace(
        'table = "countries"', 'table = "count\\u001b[2Jries"')
    with pytest.raises(ConfigError) as refused:
        load(tmp_path, lost_table)
    assert not controls(str(refused.value))
    assert "unknown table" in str(refused.value)

    # A file in the folder whose own name is not one a profile can have.
    odd = tmp_path / f"bad{ESC}[31mname.toml"
    odd.write_text(counts())
    good, problems = exports.find_profiles(tmp_path)
    assert [problem for problem in problems if "a profile name uses only" in problem] == [
        "bad?[31mname.toml: a profile name uses only letters, digits, - and _"]
    assert not any(controls(problem) for problem in problems)


def test_export_list_and_install_print_no_escape_sequence(tmp_path, monkeypatch) -> None:
    base = command_line(tmp_path, monkeypatch)
    assert run("export", "install", str(EXAMPLES)).exit_code == 0
    folder = base / "exports"
    (folder / "countries.csv").write_text("iso3,code\nDEU,1\n")
    (folder / "loud.toml").write_text(counts(description=CLEAR + " an office"))
    (folder / "sly.toml").write_text(counts(value_name=r"co\u001b[31mde"))
    (folder / "split.toml").write_text(counts(field_name=r"two\nlines"))

    listed = run("export", "list")
    assert listed.exit_code == 0, listed.output
    assert ESC not in listed.output, "nothing that acts on the terminal"
    text = flat(listed.output)
    for name in ("loud", "sly", "split"):
        assert re.search(rf"not usable: invalid export profile \S*{name}\.toml: ", text), name
    assert "ALERT" not in text, "the description of a refused profile is not shown"
    assert "register-example" in text and "statistics-example" in text, \
        "the good profiles are still listed"
    assert listed.output.count("not usable:") == 3, "one line each"

    bundle = base / "bundle"
    bundle.mkdir()
    (bundle / "loud.toml").write_text(counts(description=CLEAR + " an office",
                                             value_name=r"co\u001b[31mde"))
    (bundle / "countries.csv").write_text("iso3,code\nDEU,1\n")
    (folder / "loud.toml").unlink()
    refused = run("export", "install", str(bundle))
    assert refused.exit_code == 1 and ESC not in refused.output
    text = flat(refused.output)
    assert f"error: invalid export profile loud.toml: description: {LINE_RULE}" in text
    assert f"values: {NAME_RULE}" in text
    assert not (folder / "loud.toml").exists(), "nothing was installed"


def test_a_long_name_in_a_profile_that_no_longer_loads_is_cut_in_the_report(tmp_path) -> None:
    folder = tmp_path / "exports"
    folder.mkdir()
    # Installed once, by a version that had no limit: a value with a very long name that
    # the owner filled in, and one of a usual name. The new profile has neither.
    long_name = "n" * 5000
    (folder / "p.toml").write_text(
        counts().replace('"code" = ""', f'"{long_name}" = "mine"\n"usual" = "mine"'))
    (folder / "countries.csv").write_text("iso3,code\nDEU,1\n")
    report = exports.install_files({"p.toml": counts().encode()}, folder, replace=True)
    assert report.replaced == ["p"]
    assert report.gone == {"p": ["n" * 200 + "...", "usual"]}, \
        "named, and no longer than a name may be"
