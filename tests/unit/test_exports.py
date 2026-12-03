"""Export files built from profiles. Uses the example profiles shipped under docs/."""

from __future__ import annotations

import json
import shutil
import stat
from datetime import date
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

ADA = Guest(surname="Éxample-Müller", given_names="Ada", sex="F", birth_date=date(1985, 5, 5),
            birth_country="FRA", birth_place="Springfield NO", nationality="FRA",
            residence_region="N1", document_type="passport", document_number="c01x00t47",
            document_country="FRA")
BEN = Guest(surname="Example", given_names="Ben", sex="M", birth_date=date(2015, 3, 3),
            birth_country="DEU", birth_place="Berlin", nationality="DEU")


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
    """A family of two arriving on 10 March, both registered and checked."""
    reservation = make_reservation("1", "HMSYNTH001", adults=1, children=1, country="FR")
    store.upsert_reservations([reservation])
    guest_service.save_guest(store, vault, reservation.key, ADA)
    guest_service.save_guest(store, vault, reservation.key, BEN)
    return reservation


def run(profiles: Path, name: str, store, vault, **kwargs):
    profile = exports.get_profile(profiles, name)
    return exports.run_export(profile, store, vault, start=MARCH[0], end=MARCH[1],
                              home_country="FRA", **kwargs)


def test_the_shipped_examples_are_valid() -> None:
    found = {p.name: p for p in exports.list_profiles(EXAMPLES)}
    assert set(found) == {"statistics-example", "register-example"}
    assert found["statistics-example"].records == "origin"
    assert found["register-example"].format == "fixed"
    assert exports.list_profiles(EXAMPLES / "missing") == []


def test_head_count_by_origin_has_no_personal_data(profiles, store, vault, stay) -> None:
    result = run(profiles, "statistics-example", store, vault)
    assert result.complete and result.included == ["HMSYNTH001"] and result.records == 2
    assert result.filename == "arrivals_2027-03.json" and result.period == "2027-03"
    records = json.loads(result.content)
    assert records == [
        {"property": "EXAMPLE-0001", "arrival": "20270310", "departure": "20270314",
         "origin": "DEU", "persons": "1"},
        {"property": "EXAMPLE-0001", "arrival": "20270310", "departure": "20270314",
         "origin": "N1", "persons": "1"},
    ], "the guest from the home country is counted by residence region; numbers are text"
    for private in (b"xample", b"Ada", b"Ben", b"1985", b"c01x00t47", b"C01X00T47"):
        assert private not in result.content


def test_a_correction_starts_each_stay_with_its_key_alone(profiles, store, vault, stay) -> None:
    records = json.loads(run(profiles, "statistics-example", store, vault, replace=True).content)
    assert records[0] == {"property": "EXAMPLE-0001", "arrival": "20270310"}
    assert len(records) == 3 and all(len(r) == 5 for r in records[1:])
    profile = exports.get_profile(profiles, "register-example")
    with pytest.raises(RentalkitError, match="does not describe replacement records"):
        exports.run_export(profile, store, vault, start=MARCH[0], end=MARCH[1], replace=True)


def test_an_origin_the_office_does_not_list_is_reported(profiles, store, vault) -> None:
    reservation = make_reservation("2", "HMSYNTH002", adults=2, country="JP")
    store.upsert_reservations([reservation])
    result = run(profiles, "statistics-example", store, vault)
    assert result.included == [] and result.records == 0
    assert result.problems == [("HMSYNTH002", "'JPN' is not in the origins table")]


def test_assumed_origins_are_counted(profiles, store, vault) -> None:
    store.upsert_reservations([make_reservation("3", "HMSYNTH003", adults=3, country="DE")])
    result = run(profiles, "statistics-example", store, vault)
    assert result.assumed == 3 and json.loads(result.content)[0]["persons"] == "3"


def test_one_fixed_width_line_per_guest(profiles, store, vault, stay) -> None:
    result = run(profiles, "register-example", store, vault)
    assert result.complete and result.records == 2 and result.filename == "guests_2027-03.txt"
    text = result.content.decode("ascii")
    assert not text.endswith("\n"), "no line break after the last line"
    head, member = text.split("\r\n")
    assert len(head) == len(member) == 111
    assert head == (
        "FH" "10/03/2027" "04"
        + "EXAMPLE-MULLER".ljust(30) + "ADA".ljust(20)
        + "2" "05/05/1985" "T00001" "C006" "C006"
        + "PAS" + "C01X00T47".ljust(15) + "C006"
    )
    assert member == (
        "FM" "10/03/2027" "04"
        + "EXAMPLE".ljust(30) + "BEN".ljust(20)
        + "1" "03/03/2015" + " " * 6 + "C004" "C004"
        + " " * 3 + " " * 15 + " " * 4
    ), "born abroad: no town code; not the lead guest: no document"

    group = run(profiles, "register-example", store, vault, party="group").content.decode()
    assert group.startswith("GH") and group.split("\r\n")[1].startswith("GM")
    with pytest.raises(RentalkitError, match="party must be"):
        run(profiles, "register-example", store, vault, party="crowd")


def test_a_single_guest_and_one_day(profiles, store, vault) -> None:
    reservation = make_reservation("4", "HMSYNTH004", adults=1, country="FR")
    store.upsert_reservations([reservation])
    guest_service.save_guest(store, vault, reservation.key, ADA)
    profile = exports.get_profile(profiles, "register-example")
    day = exports.run_export(profile, store, vault, start=date(2027, 3, 10),
                             end=date(2027, 3, 10), home_country="FRA")
    assert day.period == "2027-03-10" and day.content.decode().startswith("SG")
    other = exports.run_export(profile, store, vault, start=date(2027, 3, 11),
                               end=date(2027, 3, 11), home_country="FRA")
    assert other.records == 0 and other.content == b""


def test_stays_that_are_not_ready_are_left_out_with_a_reason(profiles, store, vault) -> None:
    unread = make_reservation("5", "HMSYNTH005", adults=1, country="FR")
    partial = make_reservation("6", "HMSYNTH006", adults=2, country="FR")
    unknown_town = make_reservation("7", "HMSYNTH007", adults=1, country="FR")
    ambiguous = make_reservation("8", "HMSYNTH008", adults=1, country="FR")
    empty = make_reservation("9", "HMSYNTH009", adults=1, country="FR")
    store.upsert_reservations([unread, partial, unknown_town, ambiguous, empty])
    guest_service.save_guest(store, vault, unread.key, ADA, confirmed=False)
    guest_service.save_guest(store, vault, partial.key, ADA)
    guest_service.save_guest(store, vault, unknown_town.key,
                             ADA.model_copy(update={"birth_place": "Atlantis"}))
    guest_service.save_guest(store, vault, ambiguous.key,
                             ADA.model_copy(update={"birth_place": "Springfield"}))

    result = run(profiles, "register-example", store, vault)
    assert result.included == [] and not result.complete
    assert dict(result.problems) == {
        "HMSYNTH005": "guest 1 was read from a document and not reviewed yet",
        "HMSYNTH006": "only 1 of 2 guests registered",
        "HMSYNTH007": "guest 1: 'Atlantis' is not in the towns table",
        "HMSYNTH008": "guest 1: 'Springfield' matches several rows of the towns table: "
                      "write it more precisely",
        "HMSYNTH009": "no guest registered",
    }
    only = run(profiles, "register-example", store, vault, res_key="HMSYNTH006")
    assert [key for key, _ in only.problems] == ["HMSYNTH006"]


def test_code_tables_prefer_the_row_that_is_still_valid(profiles, store, vault) -> None:
    reservation = make_reservation("10", "HMSYNTH010", adults=1, country="FR")
    store.upsert_reservations([reservation])
    guest_service.save_guest(store, vault, reservation.key,
                             ADA.model_copy(update={"birth_place": "lakeside"}))
    line = run(profiles, "register-example", store, vault).content.decode()
    assert "T00006" in line and "T00005" not in line


def test_csv_with_a_header_and_missing_values(tmp_path, store, vault, stay) -> None:
    (tmp_path / "list.toml").write_text('''
records = "guest"
format = "csv"
header = true
delimiter = ";"
require_confirmed = false

[[fields]]
name = "arrival"
value = "arrival"

[[fields]]
name = "name"
value = "surname"
upper = true

[[fields]]
name = "place"
value = "document_place"
optional = true

[[fields]]
name = "nights"
value = "nights"
''')
    profile = exports.get_profile(tmp_path, "list")
    result = exports.run_export(profile, store, vault, start=MARCH[0], end=MARCH[1])
    assert result.content.decode().splitlines() == [
        "arrival;name;place;nights", "2027-03-10;ÉXAMPLE-MÜLLER;;4", "2027-03-10;EXAMPLE;;4"]

    (tmp_path / "strict.toml").write_text(
        'records = "guest"\nformat = "csv"\n[[fields]]\nname = "place"\n'
        'value = "document_place"\n')
    strict = exports.run_export(exports.get_profile(tmp_path, "strict"), store, vault,
                                start=MARCH[0], end=MARCH[1])
    assert strict.problems == [("HMSYNTH001", "guest 1: place is missing")]


def test_a_field_can_fall_back_on_another_value(tmp_path, store, vault) -> None:
    reservation = make_reservation("1", "HMSYNTH001", adults=2, country="FR")
    store.upsert_reservations([reservation])
    guest_service.save_guest(store, vault, reservation.key, ADA)
    guest_service.save_guest(store, vault, reservation.key,
                             BEN.model_copy(update={"birth_country": ""}))
    (tmp_path / "born.toml").write_text(
        'records = "guest"\nformat = "csv"\n[[fields]]\nname = "born_in"\n'
        'value = "birth_country"\nfallback = "nationality"\n')
    result = exports.run_export(exports.get_profile(tmp_path, "born"), store, vault,
                                start=MARCH[0], end=MARCH[1])
    assert result.content.decode().split() == ["FRA", "DEU"], \
        "the second guest has no country of birth on file: the nationality stands in"

    (tmp_path / "wrong.toml").write_text(
        'records = "guest"\nformat = "csv"\n[[fields]]\nname = "born_in"\n'
        'value = "birth_country"\nfallback = "citizenship"\n')
    with pytest.raises(ConfigError, match="unknown value 'citizenship'"):
        exports.get_profile(tmp_path, "wrong")


def test_a_profile_can_name_its_own_country(profiles, store, vault, stay) -> None:
    """A profile is written for one country: it need not rely on a setting elsewhere."""
    for name in ("register-example", "statistics-example"):
        path = profiles / f"{name}.toml"
        path.write_text('home_country = "fr"\n' + path.read_text())
        profile = exports.get_profile(profiles, name)
        assert profile.home_country == "FRA"
        alone = exports.run_export(profile, store, vault, start=MARCH[0], end=MARCH[1])
        assert alone.complete and alone.content == run(profiles, name, store, vault).content
        other = exports.run_export(profile, store, vault, start=MARCH[0], end=MARCH[1],
                                   home_country="DEU")
        assert other.content == alone.content, "the profile's country wins over the config's"

    (profiles / "bad.toml").write_text(
        'home_country = "Atlantis"\nrecords = "guest"\nformat = "csv"\n[[fields]]\n'
        'name = "a"\nvalue = "sex"\n')
    with pytest.raises(ConfigError, match="unknown country"):
        exports.get_profile(profiles, "bad")


@pytest.mark.parametrize(("body", "why"), [
    ('records = "guest"\nformat = "fixed"\n[[fields]]\nname = "a"\nvalue = "surname"\n',
     "needs a width"),
    ('records = "origin"\nformat = "json"\n[[fields]]\nname = "a"\nvalue = "surname"\n',
     "unknown value 'surname'"),
    ('records = "guest"\nformat = "csv"\n[[fields]]\nname = "a"\nvalue = "sex"\ntext = "x"\n',
     "exactly one of value or text"),
    ('records = "guest"\nformat = "csv"\n[[fields]]\nname = "a"\nvalue = "sex"\n'
     'table = "nowhere"\n', "unknown table"),
    ('records = "guest"\nformat = "csv"\n[[fields]]\nname = "a"\nvalue = "sex"\n'
     'when = "sometimes"\n', "unknown condition"),
    ('records = "guest"\nformat = "csv"\nreplace_fields = ["a"]\n[[fields]]\nname = "a"\n'
     'value = "sex"\n', "only works with format"),
    ('records = "guest"\nformat = "xml"\n[[fields]]\nname = "a"\nvalue = "sex"\n', "format"),
    ('records = "guest"\nformat = "csv"\nsurprise = 1\n[[fields]]\nname = "a"\n'
     'value = "sex"\n', "surprise"),
    ("not toml at all [", "cannot read export profile"),
])
def test_a_wrong_profile_is_refused_with_a_reason(tmp_path, body, why) -> None:
    (tmp_path / "bad.toml").write_text(body)
    with pytest.raises(ConfigError, match=why):
        exports.load_profile(tmp_path / "bad.toml")


def test_profiles_are_found_by_name_only(profiles) -> None:
    with pytest.raises(RentalkitError, match="available: register-example, statistics-example"):
        exports.get_profile(profiles, "nope")
    with pytest.raises(RentalkitError, match="no export profile"):
        exports.get_profile(profiles, "../register-example")
    (profiles / "missing-table.toml").write_text(
        'records = "guest"\nformat = "csv"\n[[fields]]\nname = "a"\nvalue = "sex"\n'
        'table = "t"\n[tables.t]\nfile = "nowhere.csv"\nkeys = ["{x}"]\nvalue = "x"\n')
    profile = exports.get_profile(profiles, "missing-table")
    with pytest.raises(ConfigError, match="code table nowhere.csv is missing"):
        exports.run_export(profile, None, None, start=MARCH[0], end=MARCH[1])


def test_month_window() -> None:
    assert exports.month_window("2028-02") == (date(2028, 2, 1), date(2028, 2, 29))
    for bad in ("2027-13", "March", "2027-3"):
        with pytest.raises(RentalkitError, match="YYYY-MM"):
            exports.month_window(bad)


def test_the_written_file_is_private_and_the_audit_holds_counts_only(
    profiles, store, vault, stay, tmp_path
) -> None:
    result = run(profiles, "register-example", store, vault)
    target = exports.write_export(result, tmp_path / result.filename, store)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert target.read_bytes() == result.content
    entry = store.audit_log()[0]
    assert entry["action"] == "export.run"
    assert entry["detail"] == {"profile": "register-example", "period": "2027-03",
                               "records": 2, "reservations": 1, "left_out": 0}


# ------------------------------------------------------------- install and settings

NEEDS_A_CODE = '''# A profile whose owner still has to give a code.
records = "origin"
format = "json"

[values]
account = ""          # your account at the office
spare = ""            # not used by any field
year = 2027

[[fields]]
name = "account"
value = "account"

[[fields]]
name = "persons"
value = "persons"
'''


def zipped(path: Path, members: dict[str, bytes]) -> Path:
    import zipfile

    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


def example_files() -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(EXAMPLES.iterdir())}


def test_a_bundle_installs_from_a_folder_or_a_zip(tmp_path) -> None:
    """Nobody has to write a profile that already exists: a bundle is installed in one step."""
    bundle = tmp_path / "bundle"
    shutil.copytree(EXAMPLES, bundle / "exports")
    (bundle / "README.md").write_text("notes")
    (bundle / "pyproject.toml").write_text("[project]\nname = 'not a profile'\n")
    target = tmp_path / "config" / "exports"

    report = exports.install_profiles(bundle, target)
    assert report.installed == ["register-example", "statistics-example"]
    assert sorted(report.tables) == ["countries-example.csv", "origins-example.csv",
                                     "towns-example.csv"]
    assert report.kept == report.replaced == report.unchanged == [] and report.todo == {}
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in target.iterdir())
    assert not (target / "pyproject.toml").exists(), "only the exports folder is looked at"
    assert {p.name for p in exports.list_profiles(target)} == {
        "register-example", "statistics-example"}

    members = {f"bundle-1.0/exports/{name}": data for name, data in example_files().items()}
    members |= {"bundle-1.0/README.md": b"notes", "bundle-1.0/install.sh": b"#!/bin/sh\n",
                "__MACOSX/bundle-1.0/exports/._statistics-example.toml": b"\x00junk"}
    again = exports.install_profiles(zipped(tmp_path / "bundle.zip", members), target)
    assert again.installed == [] and again.unchanged == ["register-example",
                                                         "statistics-example"]
    assert len(again.tables) == 3, "code tables are always refreshed"

    flat = tmp_path / "flat"
    shutil.copytree(EXAMPLES, flat)
    other = exports.install_profiles(flat, tmp_path / "other")
    assert other.installed == ["register-example", "statistics-example"]
    single = exports.install_profiles(EXAMPLES / "origins-example.csv", tmp_path / "other")
    assert single.tables == ["origins-example.csv"] and single.installed == []


def test_a_profile_you_changed_is_kept_unless_you_ask(tmp_path) -> None:
    target = tmp_path / "exports"
    exports.install_profiles(EXAMPLES, target)
    mine = target / "statistics-example.toml"
    exports.set_value(mine, "property_code", "MY-CODE-7")
    assert exports.load_profile(mine).values == {"property_code": "MY-CODE-7"}

    kept = exports.install_profiles(EXAMPLES, target)
    assert kept.kept == ["statistics-example"] and kept.unchanged == ["register-example"]
    assert exports.load_profile(mine).values == {"property_code": "MY-CODE-7"}

    replaced = exports.install_profiles(EXAMPLES, target, replace=True)
    assert replaced.replaced == ["statistics-example"]
    assert exports.load_profile(mine).values == {"property_code": "MY-CODE-7"}, \
        "the value the owner had filled in is carried over"
    text = mine.read_text()
    assert text.replace('"MY-CODE-7"', '"EXAMPLE-0001"') == \
        (EXAMPLES / "statistics-example.toml").read_text(), "the rest is the bundle's file"


def test_a_value_that_cannot_be_carried_over_is_named(tmp_path) -> None:
    target = tmp_path / "exports"
    exports.install_profiles(EXAMPLES, target)
    mine = target / "statistics-example.toml"
    exports.set_value(mine, "property_code", "MY-CODE-7")

    # The new version of the profile writes its values in one line, which this package
    # does not edit by itself.
    before, _, after = (EXAMPLES / "statistics-example.toml").read_text().partition("[values]\n")
    inline = before + 'values = { property_code = "" }\n' + after.partition("\n")[2]
    assert exports._parse_profile(inline, mine).values == {"property_code": ""}

    report = exports.install_files(
        example_files() | {"statistics-example.toml": inline.encode()}, target, replace=True)
    assert report.replaced == ["statistics-example"]
    assert report.lost == {"statistics-example": ["property_code"]}
    assert report.todo == {"statistics-example": ["property_code"]}, "and it is asked for again"
    assert mine.read_text() == inline, "the new profile is in place, whole"


def test_installing_checks_everything_before_writing_anything(tmp_path) -> None:
    target = tmp_path / "exports"
    files = example_files()

    broken = files | {"broken.toml": b'records = "nonsense"\n'}
    with pytest.raises(ConfigError, match="invalid export profile broken.toml") as refused:
        exports.install_files(broken, target)
    assert "rentalkit-exports-" not in str(refused.value), "no temporary path in the message"
    assert not target.exists(), "one invalid file and nothing is installed"

    alone = {name: data for name, data in files.items() if name.endswith(".toml")}
    with pytest.raises(RentalkitError, match="needs the code table"):
        exports.install_files(alone, target)
    bad_table = files | {"origins-example.csv": b"wrong,columns\n1,2\n"}
    with pytest.raises(ConfigError, match="has no column"):
        exports.install_files(bad_table, target)
    assert not target.exists()

    with pytest.raises(RentalkitError, match="not a usable file name"):
        exports.uploaded_files([("my profile.toml", b"x")])
    with pytest.raises(RentalkitError, match="not a usable file name"):
        exports.uploaded_files([("notes.txt", b"x")])
    with pytest.raises(RentalkitError, match="two files named"):
        exports.uploaded_files([("a.csv", b"x"), ("sub/a.csv", b"y")])
    with pytest.raises(RentalkitError, match="no profile"):
        exports.install_profiles(zipped(tmp_path / "empty.zip", {"README.md": b"x"}), target)
    with pytest.raises(RentalkitError, match="not a folder, a zip file"):
        exports.install_profiles(tmp_path / "nowhere", target)
    (tmp_path / "fake.zip").write_bytes(b"PK\x03\x04 this is not a zip")
    with pytest.raises(RentalkitError, match="cannot read the zip file"):
        exports.uploaded_files([("fake.zip", (tmp_path / "fake.zip").read_bytes())])
    with pytest.raises(RentalkitError, match="larger than"):
        exports.uploaded_files([("huge.csv", b"x" * (exports.MAX_BUNDLE_FILE_BYTES + 1))])


def test_a_zip_cannot_write_outside_the_exports_folder(tmp_path) -> None:
    target = tmp_path / "config" / "exports"
    hostile = {f"../../{name}": data for name, data in example_files().items()}
    report = exports.install_profiles(zipped(tmp_path / "hostile.zip", hostile), target)
    assert report.installed == ["register-example", "statistics-example"]
    assert sorted(path.name for path in target.iterdir()) == sorted(example_files())
    outside = [path for path in tmp_path.rglob("*.toml") if target not in path.parents]
    assert outside == [], "member paths are ignored: only the file names are used"


def test_values_the_owner_still_has_to_fill_in(tmp_path) -> None:
    path = tmp_path / "counts.toml"
    path.write_text(NEEDS_A_CODE)
    profile = exports.load_profile(path)
    assert exports.empty_values(profile) == ["account"], \
        "an empty value no field uses is nobody's problem"
    assert exports.install_files({"counts.toml": NEEDS_A_CODE.encode()},
                                 tmp_path / "t").todo == {"counts": ["account"]}

    saved = exports.set_value(path, "account", '  AB-12 "x" #7  ')
    assert saved.values["account"] == 'AB-12 "x" #7' and exports.empty_values(saved) == []
    text = path.read_text()
    assert 'account = "AB-12 \\"x\\" #7"          # your account at the office' in text
    assert text.startswith("# A profile whose owner") and "spare = \"\"" in text, \
        "comments and the other lines stay as they were"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    assert exports.set_value(path, "year", "2028").values["year"] == 2028
    with pytest.raises(RentalkitError, match="year is a number"):
        exports.set_value(path, "year", "next")
    with pytest.raises(RentalkitError, match="no value named 'iban'.*account, spare, year"):
        exports.set_value(path, "iban", "x")
    for bad in ("two\nlines", "x" * 201):
        with pytest.raises(RentalkitError, match="one line of at most"):
            exports.set_value(path, "account", bad)
    assert exports.load_profile(path).values["account"] == 'AB-12 "x" #7'

    inline = tmp_path / "inline.toml"
    inline.write_text('records = "origin"\nformat = "json"\nvalues = { account = "" }\n'
                      '[[fields]]\nname = "a"\nvalue = "account"\n')
    with pytest.raises(RentalkitError, match="by hand"):
        exports.set_value(inline, "account", "x")
    assert 'account = ""' in inline.read_text(), "a file that cannot be edited safely is left"


def test_a_profile_names_files_not_paths(tmp_path, profiles, store, vault, stay) -> None:
    (tmp_path / "escape.toml").write_text(
        'records = "guest"\nformat = "csv"\n[[fields]]\nname = "a"\nvalue = "sex"\n'
        'table = "t"\n[tables.t]\nfile = "../secrets.csv"\nkeys = ["{x}"]\nvalue = "x"\n')
    with pytest.raises(ConfigError, match="a file name, next to the profile"):
        exports.load_profile(tmp_path / "escape.toml")

    path = profiles / "statistics-example.toml"
    path.write_text(path.read_text().replace('filename = "arrivals_{period}.json"',
                                             'filename = "../../outside_{period}.json"'))
    assert 'outside_' in path.read_text()
    with pytest.raises(ConfigError, match="a file name, not a path"):
        run(profiles, "statistics-example", store, vault)
