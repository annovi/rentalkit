"""The notices of an install on the Exports page reach the owner, however many there are.

The notices travel in the session cookie, and a browser drops a cookie beyond 4096 bytes
without a word. With one notice for each code table and each profile, a large bundle lost
every one of them, the line that says what was installed included. Tables that the same
profiles read are named together, a long list of names is cut short with a count of the
rest, and when there is still more to say than fits, the page shows the first notices and
counts the others. All data here is synthetic.
"""

from __future__ import annotations

import pytest
from httpx import Response

from rentalkit.services import exports
from tests.unit.exports_harness import DAILY_COUNT, browser

COOKIE_LIMIT = 4096  # what a browser accepts for the name and the value of one cookie
TABLES = [f"codes-{number:02d}.csv" for number in range(1, 13)]
USED = ("now used there too. If that is not meant, give one of the two tables another file "
        "name and change the `file` line that names it.")


def reader(tables: list[str]) -> bytes:
    """A count by origin that looks the origin up in each of these code tables."""
    fields = "".join(
        f'\n[[fields]]\nname = "origin_{number}"\nvalue = "origin"\ntable = "t{number}"\n'
        f'\n[tables.t{number}]\nfile = "{table}"\nkeys = ["{{iso3}}"]\nvalue = "code"\n'
        for number, table in enumerate(tables))
    return f'records = "origin"\nformat = "json"\n{fields}'.encode()


def office(number: int, code: str) -> bytes:
    """The profile of one office that does not exist, with the office's own code."""
    return (f'# office {number}\nrecords = "origin"\nformat = "json"\n\n[values]\n'
            f'office = "{code}"\n\n[[fields]]\nname = "office"\nvalue = "office"\n\n'
            '[[fields]]\nname = "persons"\nvalue = "persons"\n').encode()


def constants(names: list[str], value: str) -> bytes:
    """A count of persons with one constant for each of these names, each set to `value`
    (as it is written in the file)."""
    def key(name: str) -> str:
        return name if name.isascii() else f'"{name}"'  # TOML wants such a name in quotes

    values = "".join(f"{key(name)} = {value}\n" for name in names)
    fields = "".join(f'\n[[fields]]\nname = "{name}"\nvalue = "{name}"\n' for name in names)
    return f'records = "origin"\nformat = "json"\n\n[values]\n{values}{fields}'.encode()


def cookie_size(answer: Response) -> int:
    """The size of the session cookie this answer sets: its name, "=" and its value."""
    header = answer.headers["set-cookie"]
    assert header.startswith("rentalkit_session=")
    return len(header.split(";", 1)[0])


def test_many_code_tables_under_one_profile_are_one_notice(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch)
    first = {name: b"iso3,code\nDEU,A-276\n" for name in TABLES}
    exports.install_files({"mine.toml": reader(TABLES), **first}, web.folder)

    # Only the tables come again, with new codes: the owner's profile now reads them.
    answer = web.install({name: b"iso3,code\nDEU,B-004\n" for name in TABLES})
    assert answer.status_code == 303
    assert cookie_size(answer) <= COOKIE_LIMIT, "a browser would drop the notices"
    notices = web.notices()
    assert "12 code table(s) written." in notices
    assert (f"Code tables {', '.join(TABLES)} are also read outside the upload, by mine: the "
            f"new tables are {USED}") in notices
    assert len([notice for notice in notices if "also read outside" in notice]) == 1


def test_tables_with_other_readers_are_named_apart(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch)
    table = b"iso3,code\nDEU,A-276\n"
    exports.install_files({"mine.toml": reader(TABLES[:2]), "other.toml": reader(TABLES[1:3]),
                           **{name: table for name in TABLES[:3]}}, web.folder)
    assert web.install({name: b"iso3,code\nDEU,B-004\n" for name in TABLES[:3]}
                       ).status_code == 303
    notices = web.notices()
    assert f"Code table {TABLES[0]} is also read outside the upload, by mine: the new table " \
           f"is {USED}" in notices
    assert f"Code table {TABLES[1]} is also read outside the upload, by mine, other: the new " \
           f"table is {USED}" in notices
    assert f"Code table {TABLES[2]} is also read outside the upload, by other: the new table " \
           f"is {USED}" in notices


def test_more_notices_than_fit_are_counted_not_lost(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch)
    names = [f"office-{number:02d}" for number in range(1, 41)]
    exports.install_files({f"{name}.toml": office(number, "OFFICE-2026")
                           for number, name in enumerate(names)}, web.folder)
    newer = {f"{name}.toml": office(number, "OFFICE-2027") for number, name in enumerate(names)}

    # Every profile comes again with another office code. Without "replace" all are kept.
    answer = web.install(newer)
    assert answer.status_code == 303 and cookie_size(answer) <= COOKIE_LIMIT
    assert ("Kept as they are, because yours differ from the upload: "
            f"{', '.join(names)}. Tick \"replace\" to take the uploaded ones; the values you "
            "filled in are carried over.") in web.notices()

    # With it, each one keeps the code it had, and says so.
    answer = web.install(newer, replace=True)
    assert answer.status_code == 303
    assert cookie_size(answer) <= COOKIE_LIMIT, "a browser would drop the notices"
    notices = web.notices()
    assert notices[0] == f"40 profile(s) replaced ({', '.join(names)}); 0 code table(s) written."
    kept = [notice for notice in notices if "kept what you had for office" in notice]
    assert kept and kept[0].startswith("Profile office-01 kept what you had for office, where")
    assert (f"{40 - len(kept)} more notice(s) about this install do not fit on the page. For a "
            "bundle this large, `rentalkit export install` on the command line prints every "
            "notice.") == notices[-1]
    profile = exports.load_profile(web.folder / "office-40.toml")
    assert profile.values == {"office": "OFFICE-2026"}, "what is not shown was still done"


def test_a_long_list_of_names_is_cut_short_and_the_notice_stays(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch)
    tables = [f"codes-{number:03d}.csv" for number in range(1, 151)]
    exports.install_files({"mine.toml": reader(tables),
                           **{name: b"iso3,code\nDEU,A-276\n" for name in tables}}, web.folder)

    answer = web.install({name: b"iso3,code\nDEU,B-004\n" for name in tables})
    assert answer.status_code == 303 and cookie_size(answer) <= COOKIE_LIMIT
    notices = web.notices()
    assert notices[0] == "150 code table(s) written."
    # The notice is there, with what to do about it, and not only a count of notices.
    assert notices[1] == (
        f"Code tables {', '.join(tables[:40])} and 110 more are also read outside the upload, "
        f"by mine: the new tables are {USED}")
    assert not [notice for notice in notices if "do not fit on the page" in notice]


ACCENTED = "\u00e9"  # a letter outside ASCII: six bytes in the cookie
NAMES = [f"v{number:03d}" for number in range(120)]
FIRST = f"{', '.join(NAMES[:100])} and 20 more"


@pytest.mark.parametrize(("old", "new", "notice"), [
    # A date is a value no profile can hold, so nothing of it can be carried over.
    (constants(NAMES, "2026-01-01"), constants(NAMES, '""'),
     f"Profile p: your {FIRST} could not be carried over. Open the profile file and write it "
     "under [values] again."),
    (constants(NAMES, '"X"'), DAILY_COUNT.encode(),
     f"Profile p: what you had for {FIRST} was not carried over, because the new profile has "
     "no value of that name. If it asks for the same thing under another name, set it there."),
    (constants(NAMES, '"X"'), constants(NAMES, '"Y"'),
     f"Profile p kept what you had for {FIRST}, where the upload has another value. If you "
     "did not set it yourself, take the uploaded one: open the profile file and write it "
     "under [values]."),
], ids=["not carried over", "no longer there", "kept"])
def test_the_values_of_a_notice_are_named_up_to_a_length(
    tmp_path, monkeypatch, old: bytes, new: bytes, notice: str
) -> None:
    web = browser(tmp_path, monkeypatch)
    web.folder.mkdir(parents=True)
    (web.folder / "p.toml").write_bytes(old)

    answer = web.install({"p.toml": new}, replace=True)
    assert answer.status_code == 303 and cookie_size(answer) <= COOKIE_LIMIT
    assert web.notices()[:2] == ["1 profile(s) replaced (p); 0 code table(s) written.", notice]


def test_names_take_the_room_they_take_in_the_cookie(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch)
    web.folder.mkdir(parents=True)
    # A letter outside ASCII takes six bytes there, so fewer of these names fit.
    names = [f"{ACCENTED * 18}{number:02d}" for number in range(20)]
    (web.folder / "p.toml").write_bytes(constants(names, '"X"'))
    answer = web.install({"p.toml": DAILY_COUNT.encode()}, replace=True)
    assert answer.status_code == 303 and cookie_size(answer) <= COOKIE_LIMIT
    assert web.notices()[1].startswith(
        f"Profile p: what you had for {', '.join(names[:5])} and 15 more was not carried over")

    # One name is always given, also one that is longer than the room for a whole list.
    long = ACCENTED * 150
    (web.folder / "p.toml").write_bytes(constants([long], '"X"'))
    answer = web.install({"p.toml": DAILY_COUNT.encode()}, replace=True)
    assert answer.status_code == 303 and cookie_size(answer) <= COOKIE_LIMIT
    assert web.notices()[1].startswith(f"Profile p: what you had for {long} was not carried")


def test_notices_take_the_room_they_take_in_the_cookie_too(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch)
    web.folder.mkdir(parents=True)
    long = ACCENTED * 150
    names = [f"p{number}" for number in range(1, 7)]
    for name in names:
        (web.folder / f"{name}.toml").write_bytes(constants([long], '"X"'))

    answer = web.install({f"{name}.toml": DAILY_COUNT.encode() for name in names}, replace=True)
    assert answer.status_code == 303
    assert cookie_size(answer) <= COOKIE_LIMIT, "a browser would drop the notices"
    gone = ("was not carried over, because the new profile has no value of that name. If it "
            "asks for the same thing under another name, set it there.")
    assert web.notices()[:4] == [
        "6 profile(s) replaced (p1, p2, p3, p4, p5, p6); 0 code table(s) written.",
        f"Profile p1: what you had for {long} {gone}",
        f"Profile p2: what you had for {long} {gone}",
        "4 more notice(s) about this install do not fit on the page. For a bundle this large, "
        "`rentalkit export install` on the command line prints every notice."]


def test_a_table_that_many_profiles_read_names_the_first_of_them(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch)
    names = [f"reader-{number:02d}" for number in range(1, 71)]
    exports.install_files({**{f"{name}.toml": reader(TABLES[:1]) for name in names},
                           TABLES[0]: b"iso3,code\nDEU,A-276\n"}, web.folder)

    answer = web.install({TABLES[0]: b"iso3,code\nDEU,B-004\n"})
    assert answer.status_code == 303 and cookie_size(answer) <= COOKIE_LIMIT
    assert web.notices()[:2] == [
        "1 code table(s) written.",
        f"Code table {TABLES[0]} is also read outside the upload, by {', '.join(names[:54])} "
        f"and 16 more: the new table is {USED}"]


def test_what_was_done_is_said_first_with_the_longest_names_too(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch)

    def group(letter: str) -> list[str]:
        return [f"office-{letter * 180}-{number:02d}" for number in range(1, 13)]

    new, changed, same = group("a"), group("b"), group("c")
    exports.install_files(
        {**{f"{name}.toml": office(1, "OFFICE-2026") for name in changed},
         **{f"{name}.toml": office(2, "OFFICE-2027") for name in same}}, web.folder)

    answer = web.install({f"{name}.toml": office(2, "OFFICE-2027") for name in changed})
    assert answer.status_code == 303 and cookie_size(answer) <= COOKIE_LIMIT
    assert web.notices()[:2] == [
        "0 code table(s) written.",
        f"Kept as they are, because yours differ from the upload: {', '.join(changed[:3])} "
        "and 9 more. Tick \"replace\" to take the uploaded ones; the values you filled in are "
        "carried over."]

    answer = web.install({f"{name}.toml": office(2, "OFFICE-2027")
                          for name in new + changed + same}, replace=True)
    assert answer.status_code == 303
    assert cookie_size(answer) <= COOKIE_LIMIT, "a browser would drop the notices"
    assert web.notices()[0] == (
        f"12 profile(s) installed ({', '.join(new[:3])} and 9 more); "
        f"12 profile(s) replaced ({', '.join(changed[:3])} and 9 more); "
        f"12 profile(s) already there ({', '.join(same[:3])} and 9 more); "
        "0 code table(s) written.")
