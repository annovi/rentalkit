"""What an export profile may hold, and what happens to one that cannot be used.

A profile comes from a bundle or from an upload in the browser. It is checked when it is
loaded, and whatever goes wrong while it or one of its code tables is read or used is one
line that names it, never a stack trace. All data here is synthetic.
"""

from __future__ import annotations

import csv
import io
import json
import re
import shutil
import struct
import zipfile
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from rentalkit.errors import ConfigError, RentalkitError
from rentalkit.models import Guest
from rentalkit.services import exports
from rentalkit.services import guests as guest_service
from rentalkit.services.documents import Vault
from tests.fakes import make_reservation

EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples" / "exports"
MARCH = (date(2027, 3, 1), date(2027, 3, 31))
MISSING = "is missing: install the bundle again, or copy the file next to the profile"

ADA = Guest(surname="Éxample-Müller", given_names="Ada", sex="F", birth_date=date(1985, 5, 5),
            birth_country="FRA", birth_place="Exampleville NO", nationality="FRA",
            residence_region="N1", document_type="passport", document_number="C01X00T47",
            document_country="FRA")
BEN = Guest(surname="Example", given_names="Ben", sex="M", birth_date=date(2015, 3, 3),
            birth_country="DEU", birth_place="Elsewhere", nationality="DEU")

# The kind of profile a registration portal asks for: fixed width, CRLF line endings,
# latin-1, and a town table with ";" that is looked up by name or by name and district.
REGISTER = '''# One fixed-width line per guest. Every code in it is invented.
description = "Guests, one fixed-width line each"
records = "guest"
format = "fixed"
period = "day"
home_country = "FR"
encoding = "latin-1"
line_ending = "\\r\\n"
filename = "guests_{period}.txt"
instructions = """
Upload the file on the site of the office before the end of the next day.
Keep the receipt it gives back."""

[[fields]]
name = "surname"
value = "surname"
width = 20
upper = true
truncate = true

[[fields]]
name = "birth_town"
value = "birth_place"
width = 6
table = "towns"
when = "domestic_birth"
else = { text = " ", width = 6 }

[tables.towns]
file = "towns.csv"
delimiter = ";"
encoding = "latin-1"
keys = ["{name}", "{name} {district}"]
value = "code"
prefer_empty = "valid_until"
'''
TOWNS = ("name;district;code;valid_until\n"
         "Éxampleville;NO;T00001;\n"
         "Éxampleville;SO;T00002;\n"
         "Lakeside;NO;T00005;2020-01-01\n"
         "Lakeside;NO;T00006;\n")


class Untouched:
    """Stands in for the store and the vault where neither may be read."""

    def __getattr__(self, name: str):
        raise AssertionError(f"the data was looked at ({name}) before the profile was refused")


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


@pytest.fixture
def profiles(tmp_path) -> Path:
    target = tmp_path / "exports"
    shutil.copytree(EXAMPLES, target)
    return target


@pytest.fixture
def stay(store, vault):
    """Two guests arriving on 10 March, both registered and checked."""
    reservation = make_reservation("1", "HMSYNTH001", adults=1, children=1, country="FR")
    store.upsert_reservations([reservation])
    guest_service.save_guest(store, vault, reservation.key, ADA)
    guest_service.save_guest(store, vault, reservation.key, BEN)
    return reservation


def toml(value: str) -> str:
    """A string as a TOML file writes it: the escapes of JSON are escapes of TOML too."""
    return json.dumps(value)


def small(top: str = "", field: str = "", tail: str = "") -> str:
    """A profile with one field. `top` adds keys of the profile, `field` keys of the field,
    `tail` what follows the fields."""
    return (f'records = "guest"\nformat = "csv"\n{top}[[fields]]\nname = "a"\nvalue = "sex"\n'
            f"{field}{tail}")


def with_table(extra: str = "", keys: str = '["{x}"]') -> str:
    """The same with a code table t.csv; `extra` adds keys of the table."""
    return small(field='table = "t"\n',
                 tail=f'[tables.t]\nfile = "t.csv"\nkeys = {keys}\nvalue = "x"\n{extra}')


def load(folder: Path, text: str, name: str = "p") -> exports.Profile:
    path = folder / f"{name}.toml"
    path.write_text(text, encoding="utf-8")
    return exports.load_profile(path)


def refused(folder: Path, text: str, why: str) -> None:
    with pytest.raises(ConfigError, match=re.escape(why)) as caught:
        load(folder, text)
    assert "p.toml" in str(caught.value), "the message names the profile"


def run(profile: exports.Profile, store, vault, **kwargs) -> exports.ExportResult:
    return exports.run_export(profile, store, vault, start=MARCH[0], end=MARCH[1], **kwargs)


# ------------------------------------------------- profiles that must keep loading


def test_the_shipped_examples_still_load_and_say_what_they_are() -> None:
    good, problems = exports.find_profiles(EXAMPLES)
    assert [profile.name for profile in good] == ["register-example", "statistics-example"]
    assert problems == []
    register, statistics = good
    assert "no office accepts this file" in statistics.instructions
    assert "\n" in statistics.instructions, "instructions may have several lines"
    assert register.instructions == ""
    for profile in good:
        assert exports.missing_tables(profile) == []
        assert set(exports.load_tables(profile)) == set(profile.tables)
    for path in EXAMPLES.glob("*.toml"):
        head = " ".join(path.read_text(encoding="utf-8").split("\n\n")[0].replace("#", "").split())
        assert "This is an example" in head, path.name
        assert "`rentalkit export install docs/examples/exports`" in head, path.name
        assert "installed the same way and used as it is, not rewritten" in head, path.name


def test_a_fixed_width_latin1_profile_with_a_town_table_still_works(
    tmp_path, store, vault, stay
) -> None:
    (tmp_path / "towns.csv").write_bytes(TOWNS.encode("latin-1"))
    profile = load(tmp_path, REGISTER, "register")
    assert profile.line_ending == "\r\n" and profile.home_country == "FRA"
    assert profile.tables["towns"].keys == ["{name}", "{name} {district}"]
    assert profile.instructions == ("Upload the file on the site of the office before the end "
                                    "of the next day.\nKeep the receipt it gives back.")

    result = run(profile, store, vault)
    assert result.complete and result.filename == "guests_2027-03.txt"
    assert result.content == (
        "ÉXAMPLE-MÜLLER".ljust(20) + "T00001" + "\r\n"
        + "EXAMPLE".ljust(20) + " " * 6 + "\r\n"
    ).encode("latin-1"), "name and district find the town; born abroad: no town code"

    # A name alone is enough when it is not ambiguous, and the row still valid wins.
    for place, outcome in (("lakeside", "T00006"), ("Exampleville SO", "T00002")):
        guest_service.save_guest(store, vault, stay.key,
                                 ADA.model_copy(update={"birth_place": place}))
        assert outcome in run(profile, store, vault).content.decode("latin-1")
        last = guest_service.entries(store, vault, stay.key)[-1]
        guest_service.remove_guest(store, stay.key, last.id)
    guest_service.save_guest(store, vault, stay.key,
                             ADA.model_copy(update={"birth_place": "Exampleville"}))
    assert run(profile, store, vault).problems == [
        ("HMSYNTH001", "guest 3: 'Exampleville' matches several rows of the towns table: "
                       "write it more precisely")]


def test_csv_delimiters_that_offices_use_still_work(tmp_path, store, vault, stay) -> None:
    for delimiter in (";", ",", "\t", "|"):
        profile = load(tmp_path, f'records = "origin"\nformat = "csv"\nheader = true\n'
                                 f"delimiter = {toml(delimiter)}\n"
                                 '[[fields]]\nname = "origin"\nvalue = "origin"\n'
                                 '[[fields]]\nname = "persons"\nvalue = "persons"\n')
        lines = run(profile, store, vault, home_country="FRA").content.decode().splitlines()
        assert lines == [f"origin{delimiter}persons", f"DEU{delimiter}1", f"N1{delimiter}1"]
        assert load(tmp_path, with_table(f"delimiter = {toml(delimiter)}\n")).tables[
            "t"].delimiter == delimiter


# ------------------------------------------------------------------- the limits


@pytest.mark.parametrize(("filename", "why"), [
    ("{period.__class__}.json", "a placeholder is a plain name in braces"),
    ("{period.__class__.__mro__[1]}.json", "a placeholder is a plain name in braces"),
    ("{period[0]}.json", "a placeholder is a plain name in braces"),
    ("{period!r}.json", "a placeholder is a plain name in braces"),
    ("{period:>40}.json", "a placeholder is a plain name in braces"),
    ("{}.json", "a placeholder is a plain name in braces"),
    ("{0}.json", "a placeholder is a plain name in braces"),
    ("{other}_{period}.json", "the only placeholder a file name may hold is {period}"),
    ("{period", "is not a usable pattern"),
    ("period}.json", "is not a usable pattern"),
    ("out/{period}.json", "a file name, not a path"),
    ("/elsewhere/{period}.json", "a file name, not a path"),
    ("..\\{period}.json", "a file name, not a path"),
    (".hidden_{period}.json", "a file name, not a path"),
    ("x" * 121, "at most 120 characters"),
    ("bell\x07_{period}.json", "without control characters"),
])
def test_a_file_name_is_a_name_that_may_hold_the_period(tmp_path, filename, why) -> None:
    with pytest.raises(ConfigError, match=re.escape(why)) as caught:
        load(tmp_path, small(top=f"filename = {toml(filename)}\n"))
    message = str(caught.value)
    assert message.startswith(f"invalid export profile {tmp_path / 'p.toml'}: filename: ")
    assert "\n" not in message and "\x07" not in message, "one line, whatever the name held"


def test_file_names_that_are_fine(tmp_path, store, vault) -> None:
    for filename, written in (("", "p_2027-03.csv"),
                              ("arrivals_{period}.json", "arrivals_2027-03.json"),
                              ("{period}.txt", "2027-03.txt"),
                              ("{{draft}}_{period}.csv", "{draft}_2027-03.csv"),
                              ("x" * 116 + ".txt", "x" * 116 + ".txt")):
        profile = load(tmp_path, small(top=f"filename = {toml(filename)}\n"))
        assert run(profile, store, vault).filename == written


@pytest.mark.parametrize("encoding", ["", "utf 8", "latin\r\n1", "../utf-8", "utf-8;q", "nope",
                                      "hex", "rot_13", "base64", "zlib", "undefined"])
def test_an_encoding_is_a_text_codec_by_its_plain_name(tmp_path, encoding) -> None:
    refused(tmp_path, small(top=f"encoding = {toml(encoding)}\n"), "encoding: Value error, ")
    refused(tmp_path, with_table(f"encoding = {toml(encoding)}\n"),
            "tables.t.encoding: Value error, ")


def test_encodings_that_are_fine(tmp_path) -> None:
    for encoding in ("utf-8", "utf-8-sig", "latin-1", "iso-8859-1", "cp1252", "windows-1252",
                     "ascii", "UTF8", "ISO8859_15", "utf_16"):
        assert load(tmp_path, small(top=f'encoding = "{encoding}"\n')).encoding == encoding
        assert load(tmp_path, with_table(f'encoding = "{encoding}"\n')).tables[
            "t"].encoding == encoding


@pytest.mark.parametrize("delimiter", ["", ";;", ", ", '"', "\n", "\r", "\x00"])
def test_a_delimiter_is_exactly_one_character(tmp_path, delimiter) -> None:
    why = "a delimiter is exactly one character, and not a quote or a line break"
    refused(tmp_path, small(top=f"delimiter = {toml(delimiter)}\n"),
            f"delimiter: Value error, {why}")
    refused(tmp_path, with_table(f"delimiter = {toml(delimiter)}\n"),
            f"tables.t.delimiter: Value error, {why}")


def test_a_width_has_a_ceiling(tmp_path) -> None:
    assert load(tmp_path, small(field="width = 10000\n")).fields[0].width == exports.MAX_WIDTH
    for width in (10_001, 1_000_000_000_000, 0, -3):
        refused(tmp_path, small(field=f"width = {width}\n"), "fields.0.width: ")
    refused(tmp_path, small(field='when = "lead"\nelse = { text = " ", width = 10001 }\n'),
            "fields.0.else.width: Input should be less than or equal to 10000")


@pytest.mark.parametrize("pattern", [
    "{name.__class__}", "{name.__class__.__init__.__globals__}", "{name[0]}", "{name!r}",
    "{name:>10}", "{}", "{0}", "{name", "name}"])
def test_a_table_key_only_names_columns(tmp_path, pattern) -> None:
    refused(tmp_path, with_table(keys=f"[{toml(pattern)}]"), "tables.t.keys: Value error, ")
    refused(tmp_path, with_table(keys=f'["{{x}}", {toml(pattern)}]'),
            "tables.t.keys: Value error, ")


def test_table_keys_that_are_fine(tmp_path) -> None:
    keys = ["{name}", "{name} {district}", "{code}-{name}", "{{name}} {name}"]
    assert load(tmp_path, with_table(keys=json.dumps(keys))).tables["t"].keys == keys


def test_instructions_are_plain_text_of_a_bounded_length(tmp_path) -> None:
    assert load(tmp_path, small()).instructions == ""
    spoken = load(tmp_path, small(
        top=f"instructions = {toml('  Upload it on the site.' + chr(13) + chr(10))}\n"))
    assert spoken.instructions == "Upload it on the site."
    lines = load(tmp_path, small(
        top=f"instructions = {toml('First this.' + chr(13) + chr(10) + 'Then that.')}\n"))
    assert lines.instructions == "First this.\nThen that.", "line breaks are kept, as \\n"
    markup = '<a href="https://office.example">here</a> & [bold]there[/bold]'
    assert load(tmp_path, small(top=f"instructions = {toml(markup)}\n")).instructions == markup, \
        "markup is text like any other: it is escaped where it is shown"

    limit = exports.MAX_INSTRUCTIONS_LENGTH
    assert limit == 2000
    assert len(load(tmp_path, small(
        top=f"instructions = {toml('x' * limit)}\n")).instructions) == limit
    refused(tmp_path, small(top=f"instructions = {toml('x' * (limit + 1))}\n"),
            "instructions: Value error, at most 2000 characters")
    for odd in ("a\tb", "\x1b[31mred", "a\x00b", "a\rb", "a\x7fb"):
        text = small(top=f"instructions = {toml(odd)}\n").replace("\x7f", "\\u007f")
        refused(tmp_path, text, "instructions: Value error, plain text only")
    refused(tmp_path, small(top="instructions = 5\n"), "instructions: ")
    refused(tmp_path, small(top='instructions = ["a", "b"]\n'), "instructions: ")


# ------------------------------------------- whatever goes wrong names the profile


@pytest.mark.parametrize("fault", [
    LookupError("boom"), KeyError("boom"), IndexError("boom"), csv.Error("boom"),
    TypeError("boom"), AttributeError("boom"), ValueError("boom"), UnicodeError("boom"),
    RecursionError("boom")], ids=lambda fault: type(fault).__qualname__)
def test_a_fault_while_a_profile_is_used_is_one_line_that_names_it(
    profiles, store, vault, stay, monkeypatch, fault
) -> None:
    profile = exports.get_profile(profiles, "statistics-example")

    def broken(*args, **kwargs):
        raise fault

    for step in ("_record", "_serialise"):
        with monkeypatch.context() as patch:
            patch.setattr(exports, step, broken)
            with pytest.raises(ConfigError) as caught:
                run(profile, store, vault, home_country="FRA")
        message = str(caught.value)
        assert message.startswith("export profile statistics-example cannot be used: "), step
        assert "\n" not in message and "Traceback" not in message
    assert run(profile, store, vault, home_country="FRA").records == 2, "and it works again"


def test_a_profile_nested_without_end_is_refused(tmp_path) -> None:
    nested = '{ text = " " }'
    for _ in range(1000):
        nested = '{ text = " ", else = ' + nested + " }"
    with pytest.raises(ConfigError, match="nested too deeply|cannot read export profile") as caught:
        load(tmp_path, small(field=f'when = "lead"\nelse = {nested}\n'))
    assert "p.toml" in str(caught.value)
    deep = '{ text = " " }'
    for _ in range(20):
        deep = '{ text = " ", when = "lead", else = ' + deep + " }"
    assert len(load(tmp_path, small(field=f'when = "lead"\nelse = {deep}\n')).fields[0].every()) \
        == 22, "a profile may nest as far as a real one ever does"


def test_a_code_table_that_cannot_be_read_names_the_profile(tmp_path) -> None:
    profile = load(tmp_path, with_table(), "codes")
    table = tmp_path / "t.csv"

    table.write_text("x\n" + "y" * 200_000 + "\n")
    with pytest.raises(ConfigError, match="field larger than field limit") as caught:
        exports.load_tables(profile)
    assert str(caught.value).startswith(f"profile codes: cannot read code table {table}: ")

    table.write_bytes(b"x\n\xff\xfe\n")
    with pytest.raises(ConfigError, match="profile codes: cannot read code table"):
        exports.load_tables(profile)
    table.write_text("y\n1\n")
    with pytest.raises(ConfigError, match="profile codes: code table .* has no column 'x'"):
        exports.load_tables(profile)
    with pytest.raises(ConfigError, match="profile codes: code table .* has no column 'x'"):
        run(profile, Untouched(), Untouched())

    table.write_text("x\nA1\n")
    assert exports.load_tables(profile)["t"].lookup("a1", None) == "A1"


def test_data_the_encoding_cannot_hold_names_the_profile(tmp_path, store, vault, stay) -> None:
    latin = load(tmp_path, 'records = "guest"\nformat = "csv"\nencoding = "latin-1"\n'
                           '[[fields]]\nname = "surname"\nvalue = "surname"\n', "latin")
    assert run(latin, store, vault).content == "Éxample-Müller\nExample\n".encode("latin-1")
    guest_service.save_guest(store, vault, stay.key,
                             ADA.model_copy(update={"surname": "Exampłe"}))
    with pytest.raises(RentalkitError, match="profile latin: the export cannot be written as "
                                             "latin-1: UnicodeEncodeError. Set ascii = true"):
        run(latin, store, vault)

    # A text codec Python knows, which refuses a word of more than 63 letters.
    odd = load(tmp_path, 'records = "guest"\nformat = "csv"\nencoding = "idna"\n'
                         f'[[fields]]\nname = "a"\ntext = "{"a" * 70}"\n', "odd")
    with pytest.raises(RentalkitError, match="profile odd") as caught:
        run(odd, store, vault)
    assert "\n" not in str(caught.value)


def test_a_profile_that_reaches_outside_is_not_installed(tmp_path) -> None:
    target = tmp_path / "exports"
    for name, text, why in (
        ("path", small(top='filename = "../../outside_{period}.csv"\n'),
         "a file name, not a path"),
        ("attribute", small(top='filename = "{period.__class__}.csv"\n'),
         "a placeholder is a plain name in braces"),
        ("codec", small(top='encoding = "hex"\n'), "unknown text encoding 'hex'"),
        ("key", with_table(keys='["{x.__class__}"]'), "a placeholder is a plain name in braces"),
        ("wide", small(field="width = 99999999\n"), "less than or equal to 10000"),
    ):
        files = {f"{name}.toml": text.encode(), "t.csv": b"x\nA1\n"}
        with pytest.raises(ConfigError, match=f"invalid export profile {name}.toml: .*{why}"):
            exports.install_files(files, target)
        assert not target.exists(), "one refused profile and nothing is installed"

    big = {"big.toml": with_table().encode(), "t.csv": b"x\n" + b"y" * 200_000 + b"\n"}
    with pytest.raises(ConfigError) as caught:
        exports.install_files(big, target)
    assert str(caught.value) == ("profile big: cannot read code table t.csv: field larger than "
                                 "field limit (131072)")
    assert not target.exists()


def test_a_damaged_zip_is_refused_in_one_line() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("bundle/exports/codes.csv", b"code,name\n" + b"A1,Example\n" * 5000)
    data = bytearray(buffer.getvalue())
    name_length, extra_length = struct.unpack("<HH", data[26:30])
    start = 30 + name_length + extra_length  # where the compressed bytes of the file begin
    data[start:start + 4] = b"\xff\xff\xff\xff"
    with pytest.raises(RentalkitError, match="cannot read the zip file bundle.zip") as caught:
        exports.uploaded_files([("bundle.zip", bytes(data))])
    assert "\n" not in str(caught.value)
    assert exports.uploaded_files([("bundle.zip", buffer.getvalue())]).keys() == {"codes.csv"}


# ------------------------------------------------------------ missing code tables


def test_missing_code_tables_are_named_before_any_reservation_is_read(profiles) -> None:
    register = exports.get_profile(profiles, "register-example")
    assert exports.missing_tables(register) == [] and exports.table_problems(register) == []
    exports.require_tables(register)

    (profiles / "towns-example.csv").unlink()
    assert exports.missing_tables(register) == ["towns-example.csv"]
    sentence = f"code table towns-example.csv {MISSING}"
    assert exports.table_problems(register) == [sentence]
    for refuse in (lambda: exports.require_tables(register),
                   lambda: exports.load_tables(register),
                   lambda: run(register, Untouched(), Untouched())):
        with pytest.raises(ConfigError) as caught:
            refuse()
        assert str(caught.value) == f"profile register-example: {sentence}"

    (profiles / "countries-example.csv").unlink()
    (profiles / "countries-example.csv").mkdir()
    assert exports.missing_tables(register) == ["countries-example.csv", "towns-example.csv"], \
        "each file once, in order; a folder of that name is not the table"
    with pytest.raises(ConfigError) as caught:
        run(register, Untouched(), Untouched())
    assert str(caught.value) == (f"profile register-example: code table countries-example.csv "
                                 f"{MISSING}; {sentence}")
    statistics = exports.get_profile(profiles, "statistics-example")
    assert exports.missing_tables(statistics) == [], "the other profile is not touched by it"


# --------------------------------------------------- the list of installed profiles


def test_a_stray_or_broken_file_does_not_hide_the_good_profiles(profiles) -> None:
    (profiles / "._statistics-example.toml").write_bytes(b"\x00\x05\x16\x07junk")
    (profiles / ".hidden.toml").write_text('records = "nonsense"\n')
    (profiles / "broken.toml").write_text('records = "nonsense"\n')
    (profiles / "my profile.toml").write_text(small())
    (profiles / "folder.toml").mkdir()
    (profiles / "notes.txt").write_text("not a profile")

    good, problems = exports.find_profiles(profiles)
    assert [profile.name for profile in good] == ["register-example", "statistics-example"]
    assert len(problems) == 3, "one line for each file that is not a usable profile"
    assert problems[0].startswith(f"invalid export profile {profiles / 'broken.toml'}: records")
    assert problems[1].startswith(f"cannot read export profile {profiles / 'folder.toml'}")
    assert problems[2] == "my profile.toml: a profile name uses only letters, digits, - and _"
    assert not any("._statistics" in line or ".hidden" in line or "\n" in line
                   for line in problems), "names that start with a dot are skipped silently"
    assert [profile.name for profile in exports.list_profiles(profiles)] == [
        "register-example", "statistics-example"]
    with pytest.raises(RentalkitError, match="no export profile named 'nope'") as caught:
        exports.get_profile(profiles, "nope")
    assert str(caught.value).endswith("(available: register-example, statistics-example)"), \
        "only a profile that can be used is offered"

    assert exports.find_profiles(profiles / "nowhere") == ([], [])
    assert exports.find_profiles(profiles / "notes.txt") == ([], [])
    assert exports.list_profiles(profiles / "nowhere") == []


def test_a_folder_that_cannot_be_read_is_one_problem_line(profiles, monkeypatch) -> None:
    def denied(self, pattern, **kwargs):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "glob", denied)
    good, problems = exports.find_profiles(profiles)
    assert good == [] and len(problems) == 1
    assert problems[0].startswith(f"cannot read the exports folder {profiles}: ")
    assert exports.list_profiles(profiles) == [] and exports.home_country(profiles) == ""


def test_the_home_country_is_the_one_the_profiles_agree_on(profiles) -> None:
    assert exports.home_country(profiles / "nowhere") == ""
    assert exports.home_country(profiles) == "", "no profile names a country"

    def name_country(profile: str, code: str) -> None:
        path = profiles / f"{profile}.toml"
        lines = [line for line in path.read_text().splitlines()
                 if not line.startswith("home_country")]
        path.write_text(f'home_country = "{code}"\n' + "\n".join(lines) + "\n")

    name_country("statistics-example", "fr")
    assert exports.home_country(profiles) == "FRA", "one profile names it, as ISO alpha-3"
    name_country("register-example", "FRA")
    assert exports.home_country(profiles) == "FRA", "two that agree"
    (profiles / "broken.toml").write_text('home_country = "NL"\nrecords = "nonsense"\n')
    (profiles / "._copy.toml").write_text(small(top='home_country = "ES"\n'))
    assert exports.home_country(profiles) == "FRA", "a broken or a stray file has no say"
    name_country("register-example", "de")
    assert exports.home_country(profiles) == "", "two that disagree: nobody decides for you"


# -------------------------------------------------------- months and last written


def test_the_last_complete_month_and_the_month_before() -> None:
    assert exports.last_complete_month(date(2027, 4, 2)) == "2027-03"
    assert exports.last_complete_month(date(2027, 3, 31)) == "2027-02"
    assert exports.last_complete_month(date(2027, 1, 1)) == "2026-12"
    assert exports.last_complete_month(date(2028, 3, 15)) == "2028-02"
    assert exports.month_window(exports.last_complete_month(date(2028, 3, 15)))[1] == \
        date(2028, 2, 29)
    assert exports.month_before("2027-03") == "2027-02"
    assert exports.month_before("2027-01") == "2026-12"
    assert exports.month_before("0001-01") == "" == exports.last_complete_month(date(1, 1, 9))
    for bad in ("0000-05", "2027-00", "11/2026", ""):
        with pytest.raises(RentalkitError, match="YYYY-MM"):
            exports.month_before(bad)


def test_last_written_is_read_from_the_audit_records(profiles, store, vault, stay) -> None:
    east = timezone(timedelta(hours=10))
    assert exports.last_written(store, east) == {} and store.audit_actions("export.run") == []

    def at(ts: str, detail: object) -> None:
        store._db.execute("INSERT INTO audit (ts, backend, action, detail) VALUES (?,?,?,?)",
                          (ts, "", exports.EXPORT_ACTION, json.dumps(detail)))
        store._db.commit()

    at("2027-03-02T09:00:00+00:00", {"profile": "statistics-example", "period": "2027-02",
                                     "records": 7, "reservations": 4, "left_out": 0})
    at("2027-04-01T20:30:00+00:00", {"profile": "statistics-example", "period": "2027-03",
                                     "records": 12, "reservations": 5, "left_out": 1})
    at("2027-04-01T08:00:00+00:00", {"profile": "register-example", "period": "2027-03-31",
                                     "records": 1, "reservations": 1, "left_out": 0})
    store.audit("fake", "prices.push", {"profile": "statistics-example", "period": "2030-01",
                                        "records": 99})
    for odd in ({"period": "2027-05", "records": 1}, {"profile": 7, "period": "x", "records": 1},
                {"profile": "odd", "records": 1}, {"profile": "odd", "period": "2027-05",
                                                   "records": "many"}, ["not", "a", "record"]):
        at("2027-05-01T08:00:00+00:00", odd)
    at("not a time", {"profile": "odd", "period": "2027-05", "records": 1})

    newest = store.audit_actions("export.run")
    assert len(newest) == 9 and all(entry["action"] == "export.run" for entry in newest)
    assert [entry["id"] for entry in newest] == sorted((e["id"] for e in newest), reverse=True)
    assert len(store.audit_actions("export.run", limit=2)) == 2
    assert [entry["detail"]["period"] for entry in store.audit_actions("prices.push")] == [
        "2030-01"]

    written = exports.last_written(store, east)
    assert set(written) == {"statistics-example", "register-example"}, "odd records are skipped"
    assert written["statistics-example"].text == "2027-03, on 2027-04-02, 12 records", \
        "the newest one, and the day is the day at the property"
    assert written["register-example"].text == "2027-03-31, on 2027-04-01, 1 record"
    assert exports.last_written(store, UTC)["statistics-example"].day == date(2027, 4, 1)

    result = run(exports.get_profile(profiles, "statistics-example"), store, vault,
                 home_country="FRA")
    before = datetime.now(UTC).date()
    exports.record_export(result, store)
    again = exports.last_written(store, UTC)["statistics-example"]
    assert (again.period, again.records) == ("2027-03", 2), "an export made now is the newest"
    assert before <= again.day <= datetime.now(UTC).date()


def test_the_result_says_how_many_arrive_and_how_many_are_registered(
    profiles, store, vault
) -> None:
    statistics = exports.get_profile(profiles, "statistics-example")
    nothing = run(statistics, store, vault)
    assert (nothing.arrivals, nothing.registered, nothing.records) == (0, 0, 0)

    first = make_reservation("1", "HMSYNTH001", adults=2, country="DE")
    second = make_reservation("2", "HMSYNTH002", adults=1, country="DE",
                              arrival=date(2027, 3, 20), departure=date(2027, 3, 22))
    later = make_reservation("3", "HMSYNTH003", adults=1, country="DE",
                             arrival=date(2027, 4, 2), departure=date(2027, 4, 5))
    store.upsert_reservations([first, second, later])
    nobody = run(statistics, store, vault)
    assert (nobody.arrivals, nobody.registered) == (2, 0)
    assert nobody.included == ["HMSYNTH001", "HMSYNTH002"] and nobody.assumed == 3, \
        "the booking's country stands in, and the result says nobody is registered"

    guest_service.save_guest(store, vault, first.key, BEN)
    guest_service.save_guest(store, vault, first.key, BEN)
    some = run(statistics, store, vault)
    assert (some.arrivals, some.registered) == (2, 2)
    only = run(statistics, store, vault, res_key=second.key)
    assert (only.arrivals, only.registered) == (1, 0)
