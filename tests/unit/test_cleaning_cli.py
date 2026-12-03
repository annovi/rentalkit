"""The `rentalkit cleaning` commands, run against a config file and a database in a temp
dir. The recogniser of pictures is replaced by a function that returns fixed text."""

from __future__ import annotations

import stat
from datetime import date
from pathlib import Path

import pytest
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.secrets import MemorySecrets
from rentalkit.services import cleaning, idscan
from rentalkit.store import Store
from tests.fakes import JPG, make_reservation

TODAY = date(2026, 12, 15)
runner = CliRunner()
SHEET = "3/11 - 60+15\n8/11 - 60+30\n14/11 - 60+15\n---------\n180+60 = 240 €\n"
RULE = "[cleaning]\nbase = 60\nincluded_guests = 0\nper_extra_guest = 15\n"


@pytest.fixture
def env(tmp_path, monkeypatch) -> Path:
    """A config file with a rule, three stays in the database, and no way out: a command
    of this group needs neither a platform nor a secret."""
    (tmp_path / "config.toml").write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n{RULE}', encoding="utf-8")
    monkeypatch.setenv("RENTALKIT_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("COLUMNS", "250")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    monkeypatch.setattr(cli, "default_secrets", MemorySecrets)
    monkeypatch.setattr(cli, "build_backend", lambda *args, **more: pytest.fail("no platform"))
    store = Store(load_config().db_path)
    store.upsert_reservations([
        make_reservation("1", "HMSYNTH001", arrival=date(2026, 10, 30),
                         departure=date(2026, 11, 3), adults=1),
        make_reservation("2", "HMSYNTH002", arrival=date(2026, 11, 4),
                         departure=date(2026, 11, 8), adults=2),
        make_reservation("3", "HMSYNTH003", arrival=date(2026, 11, 10),
                         departure=date(2026, 11, 14), adults=2),
        make_reservation("4", "HMSYNTH004", arrival=date(2026, 11, 20),
                         departure=date(2026, 11, 24), adults=3),
    ])
    store.close()
    return tmp_path


def run(*args: str):
    return runner.invoke(cli.app, list(args))


def said(result) -> str:
    return " ".join(result.output.split())


def opened() -> Store:
    return Store(load_config().db_path)


def sheet(folder: Path, text: str = SHEET, name: str = "november.txt") -> str:
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_the_group_and_its_commands(env) -> None:
    result = run("cleaning", "--help")
    assert result.exit_code == 0
    assert "The cleaner's monthly statement, checked against the stays." in said(result)
    for name in ("import", "read", "check", "list", "show", "remove", "fees"):
        assert f" {name} " in result.output


def test_import_stores_the_statement_and_prints_the_check(env) -> None:
    result = run("cleaning", "import", sheet(env))
    text = said(result)
    assert result.exit_code == 0, result.output
    assert "Stored the statement of 2026-11: 3 line(s), 240.00 EUR in all." in text
    assert "One cleaning costs 60.00 plus 15.00 for each guest, in EUR." in text
    assert "Cleaning statement of 2026-11 (EUR)" in text
    assert "2026-11-03 │ 75.00 (60+15) │ ok │ HMSYNTH001, 2026-10-30 to 2026-11-03 │ 1 │ " \
           "HMSYNTH002, 2026-11-04 │ 2 │ 75.00 │ 0.00 │" in text
    assert "2026-11-14 │ 75.00 (60+15) │ differs │ HMSYNTH003, 2026-11-10 to 2026-11-14 │ 2 │ " \
           "HMSYNTH004, 2026-11-20 │ 3 │ 90.00 │ -15.00 │ 75.00 is the fee for 1 guest; the " \
           "booking has 2" in text
    assert "Stays that ended in 2026-11 and have no line" in text
    assert "HMSYNTH004, 2026-11-20 to 2026-11-24 │ 3 │ │ │ 105.00 │" in text
    assert "3 line(s) charge 240.00 EUR; 4 stay(s) ended in 2026-11." in text
    assert "The 3 line(s) with an expected fee charge 240.00 EUR, where 255.00 EUR were " \
           "expected: 1 line(s) differ, 1 charges 15.00 EUR less; in all, 15.00 EUR less than " \
           "expected." in text
    assert "1 stay(s) that ended in 2026-11 have no line, so their cleaning is not on this " \
           "statement: 105.00 EUR were expected for them." in text
    assert text.count("The lines add up to the statement's own total of 240.00 EUR.") == 1
    store = opened()
    stored = store.cleaning_statement("2026-11")
    assert stored.source == "csv"
    assert [line.parts for line in stored.lines] == ["60+15", "60+30", "60+15"]
    assert [entry["detail"] for entry in store.audit_actions("cleaning.import")] == [
        {"month": "2026-11", "lines": 3, "replaced": False, "source": "csv"}]


def test_a_month_that_is_stored_is_replaced_only_when_asked(env) -> None:
    assert run("cleaning", "import", sheet(env)).exit_code == 0
    other = sheet(env, "date;amount\n03/11/2026;75,00\ntotal;80\n", "again.csv")
    refused = run("cleaning", "import", other)
    assert refused.exit_code == 1
    assert "error: a statement of 2026-11 is stored already (3 line(s)), so nothing was " \
           "stored. To put these lines in its place, import them with --replace" in said(refused)
    assert len(opened().cleaning_statement("2026-11").lines) == 3

    replaced = run("cleaning", "import", other, "--replace", "--month", "2026-11")
    text = said(replaced)
    assert replaced.exit_code == 0, replaced.output
    assert "Stored the statement of 2026-11, in the place of the one that was stored: 1 " \
           "line(s), 75.00 EUR in all." in text
    assert "The lines add up to 75.00 EUR, but the statement's own total is 80.00 EUR: a line " \
           "may have been lost or misread." in text
    store = opened()
    assert [line.amount for line in store.cleaning_statement("2026-11").lines] == [75]
    assert store.audit_actions("cleaning.import")[0]["detail"]["replaced"] is True


def test_import_takes_the_month_given_and_says_what_it_did_not_use(env) -> None:
    path = sheet(env, "date;hours;amount\n30/10;2;75\n3/11;2;75\n", "october.csv")
    result = run("cleaning", "import", path, "--month", "2026-11")
    assert result.exit_code == 0, result.output
    assert 'note: Not used: the column "hours".' in said(result)
    assert "Stored the statement of 2026-11: 2 line(s)" in said(result)
    assert opened().cleaning_statement("2026-11").lines[0].day == date(2026, 10, 30)


@pytest.mark.parametrize("data", [JPG, b"%PDF-1.7 synthetic"])
def test_a_picture_handed_to_import_is_sent_to_read_first(env, data: bytes) -> None:
    path = env / "statement.jpg"
    path.write_bytes(data)
    result = run("cleaning", "import", str(path))
    assert result.exit_code == 1
    assert (f"error: {path} is a picture or a PDF, and a reading has to be looked over "
            f"before it counts. Read it into lines first with `rentalkit cleaning read {path} "
            "--out lines.csv`, check them against the picture, then import that file"
            ) in said(result)
    assert opened().cleaning_statements() == []


def test_rows_that_cannot_be_read_are_all_named_and_nothing_is_stored(env) -> None:
    path = sheet(env, "date;amount\n03/11/2026;soon\n31/02/2026;50\n07/11/2026;60\n", "bad.csv")
    result = run("cleaning", "import", path)
    text = said(result)
    assert result.exit_code == 1
    assert "error: 2 line(s) of the statement cannot be read, so nothing was taken:" in text
    assert 'line 2: "soon" is not an amount' in text and "line 3: " in text
    assert opened().cleaning_statements() == []
    (env / "long.csv").write_text("03/11/2026;50\n" + "x" * 200_001, encoding="utf-8")
    result = run("cleaning", "import", str(env / "long.csv"))
    assert result.exit_code == 1 and "long.csv is larger than 200 kB" in said(result)


def test_a_file_as_a_spreadsheet_saves_it_is_read_and_the_guess_is_said(env) -> None:
    """A spreadsheet's plain "CSV" is Windows-1252 and its "Unicode text" is UTF-16:
    both are what an owner has when a cleaner sends a sheet."""
    (env / "latin.csv").write_bytes("03/11/2026;75;;caf\xe9 \u20ac\n".encode("cp1252"))
    result = run("cleaning", "import", str(env / "latin.csv"))
    assert result.exit_code == 0, result.output
    assert ("note: The file is not UTF-8: it was read as Windows-1252, as a spreadsheet saves "
            'it. Check the letters with accents in the notes, or save the file as "CSV UTF-8".'
            ) in said(result)
    stored = opened().cleaning_statement("2026-11")
    assert [line.note for line in stored.lines] == ["caf\xe9 \u20ac"]

    (env / "wide.txt").write_bytes("03/11/2026\t75\t\tcaf\xe9\n".encode("utf-16"))
    result = run("cleaning", "import", str(env / "wide.txt"), "--replace")
    assert result.exit_code == 0, result.output
    assert "is not UTF-8" not in said(result), "the file says itself how it is written"
    assert [line.note for line in opened().cleaning_statement("2026-11").lines] == ["caf\xe9"]


@pytest.mark.parametrize(("head", "why"), [
    (b"PK\x03\x04", "book.xlsx: this is a workbook (.xlsx, .xls or .ods), not text: in the "
                     'spreadsheet, save the sheet as "CSV UTF-8", or copy its lines and paste '
                     "them"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "book.xlsx: this is a workbook"),
    (b"03/11/2026;75\x00\x00", "book.xlsx: this is not a text file: give the lines as CSV "
                               "saved as UTF-8, a picture or a PDF of the statement, or paste "
                               "the lines"),
])
def test_a_workbook_or_another_file_that_is_no_text_is_refused_with_what_to_do(
        env, head: bytes, why: str) -> None:
    (env / "book.xlsx").write_bytes(head + b"\x14\x00\x06\x00 and more")
    result = run("cleaning", "import", str(env / "book.xlsx"))
    assert result.exit_code == 1 and why in said(result)
    assert opened().cleaning_statements() == []


def test_check_shows_the_latest_month_or_the_one_asked_for(env) -> None:
    nothing = run("cleaning", "check")
    assert nothing.exit_code == 1
    assert "error: no cleaning statement is stored yet. Import one with `rentalkit cleaning " \
           "import FILE`, or on the Cleaning page" in said(nothing)
    run("cleaning", "import", sheet(env))
    run("cleaning", "import", sheet(env, "2026-10-05;75\n", "october.csv"))
    latest = said(run("cleaning", "check"))
    assert "Cleaning statement of 2026-11 (EUR)" in latest
    asked = run("cleaning", "check", "--month", "2026-10")
    assert asked.exit_code == 0 and "Cleaning statement of 2026-10 (EUR)" in said(asked)
    assert "2026-10-05 │ 75.00 │ no stay │" in said(asked)
    missing = run("cleaning", "check", "--month", "2026-09")
    assert missing.exit_code == 1
    assert "error: no cleaning statement is stored for 2026-09. Import one with `rentalkit " \
           "cleaning import FILE --month 2026-09`, or on the Cleaning page. Stored: 2026-10, " \
           "2026-11." in said(missing)
    assert "is not a month written as YYYY-MM" in said(run("cleaning", "check", "--month", "x"))


def test_the_check_prints_what_the_statement_says_and_what_is_to_be_said(env) -> None:
    # The columns for the statement's own number of guests and for its notes stand only
    # in a table that has something to put into them.
    plain = said(run("cleaning", "import", sheet(env)))
    assert "Guests said" not in plain and "┃ Note" not in plain
    lines = "3/11 - 60+15\n8/11 - 60+30\n14/11 - 90 - 2 guests - late checkout\n24/11 - 105\n"
    text = said(run("cleaning", "import", sheet(env, lines), "--replace"))
    assert "┃ Amount ┃ Guests said ┃ Note ┃ Status ┃" in text
    assert "│ 2026-11-14 │ 90.00 │ 2 │ late checkout │ ok │ HMSYNTH003, 2026-11-10 to" in text
    assert "Every stay that ended in 2026-11 has its line." in text
    assert "have no line" not in text

    # A stay that ended in the last days of the month and has no line carries its remark.
    store = opened()
    store.upsert_reservations([make_reservation(
        "5", "HMSYNTH005", arrival=date(2026, 11, 25), departure=date(2026, 11, 29), adults=2)])
    store.close()
    text = said(run("cleaning", "check"))
    assert "Every stay" not in text
    assert ("│ HMSYNTH005, 2026-11-25 to 2026-11-29 │ 2 │ │ │ 90.00 │ it ended in the last days "
            "of the month: its cleaning may be on the next statement │") in text

    # What is to be said about a check as a whole comes after its totals.
    text = said(run("cleaning", "import", sheet(env, "3/3 - 60+15\n", "march.txt"),
                    "--month", "2026-03"))
    assert ('No line could be compared with an expected fee. No confirmed stay is stored for '
            'the days of these lines. Read the reservations first: `rentalkit reservations '
            'sync`, or "Sync now" on the Overview page.') in text


def narrow(monkeypatch, columns: int) -> None:
    """The console of the commands at another width: it is made when the module is
    loaded, so its width is set where it stands."""
    monkeypatch.setattr(cli.out, "_width", columns)


@pytest.mark.parametrize("columns", [40, 80, 100, 120, 140, 150, 151, 152, 160, 196, 197])
def test_the_check_is_never_cut_whatever_the_width_of_the_console(
        env, monkeypatch, columns: int) -> None:
    """At 80 columns the table gave "202…", "60.…" and "dif…" for the day, the amount and
    the status. Now the table is printed where it fits, and the same in lines of words
    where it does not: either way whole."""
    run("cleaning", "import", sheet(env))
    narrow(monkeypatch, columns)
    result = run("cleaning", "check")
    assert result.exit_code == 0, result.output
    assert "…" not in result.output
    for whole in ("2026-11-03", "2026-11-08", "2026-11-14", "75.00 (60+15)", "90.00 (60+30)",
                  "differs", "-15.00", "105.00", "HMSYNTH004"):
        assert whole in result.output, whole
    drawn = [line for line in result.output.splitlines() if line[:1] in "┏┃┡│└"]
    assert all(len(line) <= columns for line in drawn), "no table is wider than the console"
    assert ("┃ Day" in result.output) == (columns >= 151)


def test_on_a_narrow_console_the_check_is_printed_line_by_line_in_words(
        env, monkeypatch) -> None:
    lines = "3/11 - 60+15\n8/11 - 60+30\n14/11 - 75 - 1 guest - late checkout\n"
    run("cleaning", "import", sheet(env, lines))
    narrow(monkeypatch, 80)
    printed = run("cleaning", "check").output
    assert ("Cleaning statement of 2026-11 (EUR), line by line:\n"
            "2026-11-03  75.00 (60+15)  ok\n"
            "    expected 75.00, difference 0.00\n"
            "    stay HMSYNTH001, 2026-10-30 to 2026-11-03, 1 guest(s)\n"
            "    next to arrive HMSYNTH002, 2026-11-04, 2 guest(s)\n") in printed
    assert ("2026-11-14  75.00  differs\n"
            "    expected 90.00, difference -15.00\n"
            "    stay HMSYNTH003, 2026-11-10 to 2026-11-14, 2 guest(s)\n"
            "    next to arrive HMSYNTH004, 2026-11-20, 3 guest(s)\n"
            "    on the statement: 1 guest(s); note: late checkout\n"
            "    75.00 is the fee for 1 guest; the booking has 2\n") in printed
    # The stays without a line are few columns: their table fits and stays a table.
    assert "Stays that ended in 2026-11 and have no line" in printed
    narrow(monkeypatch, 60)
    printed = run("cleaning", "check").output
    assert ("Stays that ended in 2026-11 and have no line:\n"
            "HMSYNTH004, 2026-11-20 to 2026-11-24, 3 guest(s)\n"
            "    expected 105.00\n") in printed


def test_a_stay_code_with_square_brackets_is_printed_as_it_is(env, monkeypatch) -> None:
    """Square brackets are markup to the console: a code like [b]X[/b] vanished or
    changed the look of the line."""
    store = opened()
    store.upsert_reservations([make_reservation(
        "9", "[b]HM[/b][red]", arrival=date(2026, 11, 25), departure=date(2026, 11, 28),
        adults=2)])
    store.close()
    run("cleaning", "import", sheet(env, "28/11 - 90\n"))
    for columns in (250, 80):
        narrow(monkeypatch, columns)
        assert "[b]HM[/b][red], 2026-11-25 to 2026-11-28" in said(run("cleaning", "check"))


def test_check_writes_the_check_as_a_private_csv_file(env) -> None:
    run("cleaning", "import", sheet(env))
    target = env / "check.csv"
    result = run("cleaning", "check", "--csv", str(target))
    assert result.exit_code == 0, result.output
    assert f"Wrote the check to {target}." in said(result)
    assert "Cleaning statement of 2026-11 (EUR)" in said(result), "the check is printed too"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    store = opened()
    assert target.read_text(encoding="utf-8") == cleaning.check_csv(
        cleaning.check(store, load_config(), "2026-11", today=TODAY))
    assert target.read_text(encoding="utf-8").splitlines()[1].startswith(
        "2026-11-03,75.00,60+15,,,ok,HMSYNTH001,")
    failed = run("cleaning", "check", "--csv", str(env / "no-such-folder" / "check.csv"))
    assert failed.exit_code == 1 and "cannot be written (" in said(failed)


def test_check_never_writes_over_a_file_or_through_a_link(env) -> None:
    """`--csv` wrote over whatever stood there and followed a link: a file of the owner
    was replaced by the check, and its mode set to 0600, without a word."""
    run("cleaning", "import", sheet(env))
    mine = env / "accounts.csv"
    mine.write_text("something of mine", encoding="utf-8")
    mine.chmod(0o644)
    link, nowhere = env / "check.csv", env / "dangling.csv"
    link.symlink_to(mine)
    nowhere.symlink_to(env / "not-there.csv")
    for target in (mine, link, nowhere, env):
        refused = run("cleaning", "check", "--csv", str(target))
        assert refused.exit_code == 1, target
        assert (f"error: {target} exists already and is not overwritten: give another name, "
                "or delete it first") in said(refused)
        assert "Cleaning statement of 2026-11" not in said(refused), "said before any work"
    assert mine.read_text(encoding="utf-8") == "something of mine"
    assert stat.S_IMODE(mine.stat().st_mode) == 0o644
    assert link.is_symlink() and nowhere.is_symlink() and not (env / "not-there.csv").exists()


def test_a_private_file_that_replaces_another_never_follows_a_link(tmp_path) -> None:
    """Where a file is written in the place of one that exists, the new file is made
    beside it and moved over the name: a link at that name is replaced, not followed."""
    aimed_at = tmp_path / "elsewhere.txt"
    aimed_at.write_text("not to be touched", encoding="utf-8")
    aimed_at.chmod(0o644)
    target = tmp_path / "out.csv"
    target.symlink_to(aimed_at)
    cleaning.write_private(target, "a,b\n", overwrite=True)
    assert not target.is_symlink() and target.read_text(encoding="utf-8") == "a,b\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert aimed_at.read_text(encoding="utf-8") == "not to be touched"
    assert stat.S_IMODE(aimed_at.stat().st_mode) == 0o644
    assert sorted(path.name for path in tmp_path.iterdir()) == ["elsewhere.txt", "out.csv"]
    with pytest.raises(FileExistsError):
        cleaning.write_private(target, "c\n", overwrite=False)


def test_list_shows_the_stored_statements(env) -> None:
    empty = run("cleaning", "list")
    assert empty.exit_code == 0
    assert "No statement is stored yet. Import one with `rentalkit cleaning import FILE`." \
        in said(empty)
    run("cleaning", "import", sheet(env))
    run("cleaning", "import", sheet(env, "2026-10-05;75\n2026-10-09;90,50\n", "october.csv"))
    text = said(run("cleaning", "list"))
    assert "2026-10 │ 2 │ 165.50 EUR │ │ csv │" in text
    assert "2026-11 │ 3 │ 240.00 EUR │ 240.00 │ csv │" in text


def test_list_gives_the_day_of_storing_in_the_time_of_the_property(env, monkeypatch) -> None:
    """As the page does: half past eleven at night in UTC is the next day two hours east."""
    config = env / "config.toml"
    config.write_text('property_timezone = "Etc/GMT-2"\n' + config.read_text(encoding="utf-8"),
                      encoding="utf-8")
    monkeypatch.setattr("rentalkit.store._now", lambda: "2026-11-30T23:30:00+00:00")
    assert run("cleaning", "import", sheet(env)).exit_code == 0
    assert "│ 240.00 │ csv │ 2026-12-01 │" in said(run("cleaning", "list"))


def test_show_prints_the_lines_as_csv_that_can_be_corrected_and_imported_again(env) -> None:
    run("cleaning", "import", sheet(env))
    shown = run("cleaning", "show", "--month", "2026-11")
    assert shown.exit_code == 0
    assert shown.stdout == ("date,amount,guests,note\n2026-11-03,60+15,,\n2026-11-08,60+30,,\n"
                            "2026-11-14,60+15,,\ntotal,240.00,,\n")
    corrected = shown.stdout.replace("2026-11-14,60+15", "2026-11-14,60+30").replace(
        "240.00", "255.00")
    again = run("cleaning", "import", sheet(env, corrected, "corrected.csv"), "--replace")
    assert again.exit_code == 0, again.output
    assert [line.parts for line in opened().cleaning_statement("2026-11").lines] == [
        "60+15", "60+30", "60+30"]
    assert "The lines add up to the statement's own total of 255.00 EUR." in said(again)
    missing = run("cleaning", "show", "--month", "2026-01")
    assert missing.exit_code == 1 and missing.stdout == ""
    assert "no cleaning statement is stored for 2026-01" in said(missing)


def test_remove_deletes_the_statement_of_a_month(env) -> None:
    run("cleaning", "import", sheet(env))
    result = run("cleaning", "remove", "--month", "2026-11")
    assert result.exit_code == 0
    assert "Removed the statement of 2026-11: 3 line(s)." in said(result)
    store = opened()
    assert store.cleaning_statements() == []
    assert [entry["detail"] for entry in store.audit_actions("cleaning.remove")] == [
        {"month": "2026-11"}]
    again = run("cleaning", "remove", "--month", "2026-11")
    assert again.exit_code == 1 and "no cleaning statement is stored for 2026-11" in said(again)
    assert run("cleaning", "remove").exit_code == 2, "the month has to be named"


def test_fees_gives_the_rule_in_words_and_the_fee_for_one_to_eight_guests(env) -> None:
    text = said(run("cleaning", "fees"))
    assert "One cleaning costs 60.00 plus 15.00 for each guest, in EUR. The number that " \
           "counts is that of the guests who left" in text
    assert "Fee of one cleaning (EUR)" in text
    for number, fee in ((1, "75.00"), (2, "90.00"), (5, "135.00"), (8, "180.00")):
        assert f"│ {number} │ {fee} │" in text
    assert "│ 9 │" not in text

    (env / "config.toml").write_text(
        (env / "config.toml").read_text(encoding="utf-8").replace(RULE, ""), encoding="utf-8")
    without = run("cleaning", "fees")
    assert without.exit_code == 0
    assert "No fee is set. Write what was agreed under [cleaning] in the config file, for " \
           'example base = 50 and per_extra_guest = 10 (README, "Cleaning statement").' \
        in said(without)
    assert "Fee of one cleaning" not in said(without)


# ----------------------------------------------------------------- reading a picture


class Page:
    def rotate(self, angle: int, expand: bool = False) -> Page:
        return self


@pytest.fixture
def recogniser(monkeypatch) -> dict:
    """The recogniser replaced by a function that returns the text in `["text"]`."""
    state = {"text": "Cleaning, November\n" + SHEET + "thank you\n", "calls": 0}

    def recognise(image, *, language):
        state["calls"] += 1
        return state["text"]

    monkeypatch.setattr(idscan, "availability", lambda: None)
    monkeypatch.setattr(idscan, "pages", lambda data, ext: [Page()])
    monkeypatch.setattr(idscan, "prepare", lambda image: image)
    monkeypatch.setattr(idscan, "recognise", recognise)
    return state


def picture(folder: Path) -> str:
    path = folder / "statement.jpg"
    path.write_bytes(JPG)
    return str(path)


def test_read_prints_the_lines_as_csv_and_ends_with_what_has_to_be_done(env, recogniser) -> None:
    result = run("cleaning", "read", picture(env))
    assert result.exit_code == 0, result.output
    assert result.stdout == ("date,amount,guests,note\n2026-11-03,60+15,,\n2026-11-08,60+30,,\n"
                             "2026-11-14,60+15,,\ntotal,240.00,,\n"), "the lines and no more"
    beside = " ".join(result.stderr.split())
    assert beside.startswith("The picture is read on this machine.")
    assert "2 piece(s) of text were not understood: Cleaning, November thank you" in beside
    assert "3 line(s) of 2026-11, 240.00 EUR in all. The lines add up to the statement's own " \
           "total of 240.00 EUR." in beside
    assert beside.endswith(
        "A reading can miss a line or mistake a digit: check every line against the picture "
        "before the file is imported with `rentalkit cleaning import FILE`.")
    store = opened()
    assert store.cleaning_statements() == [] and store.audit_log() == [], "a proposal only"
    assert sorted(path.name for path in env.iterdir() if path.is_file()) == [
        "config.toml", "statement.jpg"], "no file is written beside the picture"


def test_read_writes_a_private_file_and_never_over_one_that_exists(env, recogniser) -> None:
    target = env / "lines.csv"
    result = run("cleaning", "read", picture(env), "--out", str(target), "--month", "2026-11")
    text = said(result)
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert target.read_text(encoding="utf-8").splitlines()[1:] == [
        "2026-11-03,60+15,,", "2026-11-08,60+30,,", "2026-11-14,60+15,,", "total,240.00,,"]
    assert f"Wrote the lines to {target}. Nothing is stored yet." in text
    assert text.endswith("check every line against the picture before the file is imported "
                         f"with `rentalkit cleaning import {target}`.")
    assert "2026-11-03" not in result.stdout, "the lines are in the file, not on the screen"

    calls = recogniser["calls"]
    target.write_text("mine", encoding="utf-8")
    refused = run("cleaning", "read", picture(env), "--out", str(target))
    assert refused.exit_code == 1
    assert f"error: {target} exists already and is not overwritten: give another name, or " \
           "delete it first" in said(refused)
    assert target.read_text(encoding="utf-8") == "mine" and recogniser["calls"] == calls
    # A link that leads nowhere is there too: the picture was read (and, with the model as
    # the reader, sent) before the refusal came.
    dangling = env / "dangling.csv"
    dangling.symlink_to(env / "not-there.csv")
    refused = run("cleaning", "read", picture(env), "--out", str(dangling))
    assert refused.exit_code == 1 and recogniser["calls"] == calls, "refused before reading"
    assert f"error: {dangling} exists already and is not overwritten" in said(refused)
    assert "The picture is read" not in said(refused) and not (env / "not-there.csv").exists()
    # What it wrote is what import takes.
    target.unlink()
    run("cleaning", "read", picture(env), "--out", str(target))
    assert run("cleaning", "import", str(target)).exit_code == 0
    assert opened().cleaning_statement("2026-11").stated_total == 240


def test_read_points_out_the_lines_whose_amount_is_not_clear(env, recogniser) -> None:
    recogniser["text"] = "3/11 - 60 15\n8/11 - 60+30\n14/11 - 60+15\n"
    result = run("cleaning", "read", picture(env))
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[1] == "2026-11-03,15.00,,60"
    assert ("More than one number could be the amount in the line(s) of 2026-11-03: the last "
            "one was taken.") in " ".join(result.stderr.split())


def test_read_lists_twenty_pieces_it_did_not_understand_and_counts_the_rest(
        env, recogniser) -> None:
    recogniser["text"] = SHEET + "".join(f"smudge {number}\n" for number in range(1, 26))
    result = run("cleaning", "read", picture(env))
    beside = " ".join(result.stderr.split())
    assert result.exit_code == 0, result.output
    assert "25 piece(s) of text were not understood: smudge 1 smudge 2 " in beside
    assert "smudge 20 and 5 more 3 line(s) of 2026-11, 240.00 EUR in all." in beside
    assert "smudge 21" not in beside


def test_read_says_so_when_the_picture_gives_no_line(env, recogniser) -> None:
    recogniser["text"] = "Dear all\nsee you in spring\n"
    target = env / "lines.csv"
    result = run("cleaning", "read", picture(env), "--out", str(target))
    text = said(result)
    assert result.exit_code == 1 and not target.exists()
    assert "2 piece(s) of text were not understood: Dear all see you in spring" in text
    assert "error: no line of a statement was found in the picture, so nothing was written. " \
           "Type the lines into a file instead, one for each cleaning, as date, amount, " \
           "guests, note" in text


def test_read_without_the_recogniser_says_what_is_missing(env, monkeypatch) -> None:
    monkeypatch.setattr(idscan, "availability", lambda: "the `tesseract` program is not installed")
    result = run("cleaning", "read", picture(env))
    assert result.exit_code == 1 and result.stdout == ""
    assert "error: a picture cannot be read on this machine: the `tesseract` program is not " \
           "installed. The lines can be typed or pasted instead" in said(result)
    text = sheet(env, SHEET, "lines.txt")
    result = run("cleaning", "read", text)
    assert result.exit_code == 1 and "error: this is not a picture or a PDF" in said(result)
