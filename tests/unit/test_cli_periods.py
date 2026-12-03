"""The price periods on the command line: `prices push` with the new reader, and the
`prices periods` commands. All values are invented.

Today is pinned to Thursday 3 December 2026. July 2027 begins on a Thursday: 2 and 3, 9
and 10, 16 and 17 are the nights of Friday and Saturday.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.backends.base import CalendarDefaults
from rentalkit.backends.util import daterange
from rentalkit.config import Config, load_config
from rentalkit.errors import WriteError
from rentalkit.models import CalendarDay, PricePeriod
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan, prices
from rentalkit.store import Store
from tests.fakes import FakeBackend

D = Decimal
TODAY = date(2026, 12, 3)
runner = CliRunner()

# The shape the owner's own tooling writes: other header names, a weekend price, columns
# that are not for the reader.
PERIOD_FILE = """\
from,to,period,price_sun_thu_eur,price_fri_sat_eur,kept_per_night_sun_thu_eur,min_nights,current_price,action
2027-07-05,2027-07-18,Summer,150,180,120,3,90,raise
2027-12-20,2028-01-06,Christmas,220,220,180,4,95,keep
"""
NIGHT_FILE = """\
date,weekday,suggested_price_eur,min_nights,period,current_price_eur,status,holiday
2027-07-08,Thu,120,2,Long weekend,60,free,
2027-07-09,Fri,150,2,Long weekend,60,free,
2027-07-10,Sat,150,2,Long weekend,60,free,
"""


class Platform:
    """What a test holds on to: the fake platform, and whether a command asked for it."""

    def __init__(self) -> None:
        self.backend = FakeBackend()
        self.built = 0


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "250")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    platform = Platform()

    def build(config, secrets, name=None):
        platform.built += 1
        return platform.backend

    monkeypatch.setattr(cli, "build_backend", build)
    monkeypatch.setattr(cli, "default_secrets", lambda: MemorySecrets())
    return platform, tmp_path


def run(*args: str, input: str | None = None):
    return runner.invoke(cli.app, list(args), input=input)


def flat(text: str) -> str:
    return " ".join(text.split())


def store() -> Store:
    return Store(load_config().db_path)


def saved() -> list[tuple[str, str, str, str, str | None, int | None, str, str]]:
    return [(p.name, p.start.isoformat(), p.end.isoformat(), str(p.price),
             None if p.weekend_price is None else str(p.weekend_price), p.min_stay, p.moves,
             p.origin) for p in store().periods()]


def day(text: str) -> date:
    return date.fromisoformat(text)


def period(start: str, end: str, price: str = "100", weekend: str | None = None,
           **more) -> PricePeriod:
    return PricePeriod(start=day(start), end=day(end), price=D(price),
                       weekend_price=D(weekend) if weekend else None, **more)


def paint(backend: FakeBackend, start: str, end: str, price: str, weekend: str | None = None,
          min_stay: int | None = 2) -> None:
    """Fill the calendar: `weekend` on the nights of Friday and Saturday, `price` on the
    others (and on all of them without `weekend`)."""
    for night in daterange(day(start), day(end)):
        amount = weekend if weekend and night.weekday() in (4, 5) else price
        backend.calendar[night] = CalendarDay(day=night, price=D(amount), min_stay=min_stay)


def with_defaults(platform: Platform, **defaults) -> FakeBackend:
    """A platform that says its ordinary prices, with an ordinary calendar: 100 a night,
    120 on the nights of Friday and Saturday, two nights at least."""
    platform.backend = FakeBackend(calendar_defaults=True)
    platform.backend.defaults = CalendarDefaults(**defaults)
    paint(platform.backend, "2026-12-01", "2028-01-31", "100", "120")
    return platform.backend


RATES = dict(nightly=D("100"), weekend=D("120"), min_stay=(2,) * 7)
SUMMER = ("Summer", "2027-07-05", "2027-07-18", "150", "180", 3, "date")
CHRISTMAS = ("Christmas", "2027-12-20", "2028-01-06", "220", None, 4, "date")


def write(tmp_path: Path, text: str, name: str = "prices.csv") -> str:
    path = tmp_path / name
    path.write_text(text)
    return str(path)


# ----------------------------------------------------------------- prices push


def test_the_dry_run_says_how_the_file_was_read_and_saves_nothing(env) -> None:
    platform, tmp_path = env
    paint(platform.backend, "2027-07-01", "2028-01-31", "100")
    result = run("prices", "push", write(tmp_path, PERIOD_FILE))
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert ("Read: the first night from 'from', the last night from 'to', the price from "
            "'price_sun_thu_eur', the weekend price from 'price_fri_sat_eur', the minimum "
            "stay from 'min_nights', the name from 'period'.") in text
    assert "Not used: 'kept_per_night_sun_thu_eur', 'current_price', 'action'." in text
    assert "2 periods, 1 with a price of its own for the nights of Friday and Saturday." in text
    assert "Dry run" in text and "32 of 32 date(s) would change" in text
    assert "150.00" in text and "180.00" in text and "220.00" in text
    assert "90.00" not in text and "95.00" not in text, "current_price is never the price"
    assert platform.backend.price_writes == [] and saved() == []


def test_a_file_with_the_first_header_is_read_without_a_word_about_it(env) -> None:
    platform, tmp_path = env
    paint(platform.backend, "2027-07-01", "2027-07-31", "100")
    result = run("prices", "push", write(
        tmp_path, "start_date,end_date,price,min_stay\n2027-07-05,2027-07-18,150,3\n"))
    assert result.exit_code == 0 and "Read:" not in result.output
    assert "Not used" not in result.output and "period" not in result.output


def test_a_write_the_platform_took_saves_the_periods_of_the_file(env) -> None:
    platform, tmp_path = env
    backend = platform.backend
    paint(backend, "2027-07-01", "2028-01-31", "100")
    path = write(tmp_path, PERIOD_FILE)

    refused = run("prices", "push", path, "--apply", input="yes\n")
    assert refused.exit_code == 1 and "nothing was changed" in refused.output
    assert backend.price_writes == [] and saved() == [], "a wrong word writes and saves nothing"

    applied = run("prices", "push", path, "--apply", input="apply\n")
    assert applied.exit_code == 0, applied.output
    text = flat(applied.output)
    assert "Prices written and verified on every date." in text
    assert "2 periods of the file are saved: `rentalkit prices periods` lists them." in text
    # Friday 9 and Saturday 10 July cost the weekend price, Sunday 11 the other one.
    assert [backend.calendar[day(d)].price for d in ("2027-07-08", "2027-07-09", "2027-07-10",
                                                     "2027-07-11")] == [
        D("150"), D("180"), D("180"), D("150")]
    assert backend.calendar[day("2027-07-09")].min_stay == 3
    assert saved() == [(*SUMMER, "push"), (*CHRISTMAS, "push")]
    detail = store().audit_log()[0]["detail"]
    assert detail["origin"] == "csv" and "Summer" not in str(detail)

    again = run("prices", "push", path, "--apply")
    assert "Nothing to change: fake already shows these prices." in flat(again.output)
    assert len(backend.price_writes) == 1 and len(saved()) == 2


EASTER_FILE = """\
from,to,period,price_sun_thu_eur,price_fri_sat_eur,min_nights
2027-03-25,2027-03-30,Easter,150,180,3
2027-07-05,2027-07-18,Summer,150,180,3
"""


def test_a_second_push_keeps_what_was_set_on_the_list_and_the_file_does_not_say(env) -> None:
    platform, tmp_path = env
    paint(platform.backend, "2027-01-01", "2028-01-31", "100")
    path = write(tmp_path, EASTER_FILE)
    assert run("prices", "push", path, "--apply", input="apply\n").exit_code == 0
    assert run("prices", "periods", "set", "Easter", "--moves", "easter").exit_code == 0
    easter = ("Easter", "2027-03-25", "2027-03-30", "150", "180", 3, "easter", "push")
    assert saved()[0] == easter

    # The same file again: nothing to write, and the list still says how Easter moves.
    again = run("prices", "push", path, "--apply")
    assert again.exit_code == 0, again.output
    text = flat(again.output)
    assert "Nothing to change: fake already shows these prices." in text
    assert ("2 periods of the file are saved: `rentalkit prices periods` lists them. 1 of "
            "them keeps the way it moves to another year (easter) from the list: the file has "
            "no column for it.") in text
    assert saved()[0] == easter

    # A real write over the same nights keeps it as well; so does an import.
    dearer = write(tmp_path, EASTER_FILE.replace("Easter,150", "Easter,160"), "dearer.csv")
    assert run("prices", "push", dearer, "--apply", input="apply\n").exit_code == 0
    assert saved()[0] == ("Easter", "2027-03-25", "2027-03-30", "160", "180", 3, "easter",
                          "push")
    taken = run("prices", "periods", "import", path)
    assert "1 of them keeps the way it moves to another year (easter) from the list" in flat(
        taken.output)
    assert saved()[0] == (*easter[:-1], "file")

    # A file that says how its periods move is taken at its word.
    with_moves = write(tmp_path, EASTER_FILE.replace("min_nights\n", "min_nights,moves\n")
                       .replace(",3\n", ",3,\n"), "moves.csv")
    said = run("prices", "push", with_moves, "--apply", input="apply\n")
    assert said.exit_code == 0 and "keeps" not in flat(said.output)
    assert ("1 of them moves to another year as the file says (date), not as it was set on the "
            "list.") in flat(said.output)
    assert saved()[0] == (*easter[:-2], "date", "push")


def test_a_name_of_the_file_takes_the_place_of_one_set_on_the_list_and_the_command_says_so(
        env) -> None:
    platform, tmp_path = env
    paint(platform.backend, "2027-01-01", "2028-01-31", "100")
    path = write(tmp_path, EASTER_FILE)
    assert run("prices", "push", path, "--apply", input="apply\n").exit_code == 0
    assert run("prices", "periods", "set", "Easter", "--name", "Long weekend", "--moves",
               "easter").exit_code == 0
    assert saved()[0][0] == "Long weekend"
    again = flat(run("prices", "push", path, "--apply").output)
    assert ("2 periods of the file are saved: `rentalkit prices periods` lists them. 1 of them "
            "keeps the way it moves to another year (easter) from the list: the file has no "
            "column for it. 1 of them has the name of the file, not the one set on the "
            "list.") in again
    assert [(row[0], row[6]) for row in saved()] == [("Easter", "easter"), ("Summer", "date")]
    # Nothing was set since then: the same file a third time has nothing to say but that.
    third = flat(run("prices", "push", path, "--apply").output)
    assert "the name of the file" not in third and "keeps the way it moves" in third


def test_a_file_without_names_keeps_the_names_given_on_the_list(env) -> None:
    platform, tmp_path = env
    paint(platform.backend, "2027-07-05", "2027-07-18", "150", min_stay=3)
    path = write(tmp_path, "start_date,end_date,price,min_stay\n2027-07-05,2027-07-18,150,3\n")
    assert run("prices", "push", path, "--apply").exit_code == 0
    assert run("prices", "periods", "set", "--id", "1", "--name", "Summer").exit_code == 0
    again = run("prices", "push", path, "--apply")
    assert ("1 period of the file is saved: `rentalkit prices periods` lists them. It keeps "
            "its name from the list: the file has no column for it.") in flat(again.output)
    assert [row[0] for row in saved()] == ["Summer"]


def test_nothing_to_change_with_apply_still_puts_the_periods_on_the_list(env) -> None:
    """The calendar holds what the file says (written by an earlier version, say): the
    list can say so without a write."""
    platform, tmp_path = env
    paint(platform.backend, "2027-07-05", "2027-07-18", "150", "180", min_stay=3)
    path = write(tmp_path, "from,to,price,weekend_price,min_stay,name\n"
                           "2027-07-05,2027-07-18,150,180,3,Summer\n")
    dry = run("prices", "push", path)
    assert "0 of 14 date(s) would change" in dry.output and saved() == []
    result = run("prices", "push", path, "--apply")
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "Nothing to change: fake already shows these prices." in text
    assert "1 period of the file is saved: `rentalkit prices periods` lists them." in text
    assert platform.backend.price_writes == [] and saved() == [(*SUMMER, "push")]
    assert store().audit_log() == [], "no write, no audit record"


def test_a_write_that_fails_saves_nothing(env) -> None:
    platform, tmp_path = env
    paint(platform.backend, "2027-07-01", "2028-01-31", "100")
    platform.backend.ignore_writes = True  # the platform answers and changes nothing
    result = run("prices", "push", write(tmp_path, PERIOD_FILE), "--apply", input="apply\n")
    assert result.exit_code == 1 and "do not match after re-reading" in flat(result.output)
    assert "saved" not in result.output and saved() == []
    assert "Traceback" not in result.output


def test_a_write_taken_and_not_shown_yet_saves_the_periods(env) -> None:
    platform, tmp_path = env
    platform.backend = FakeBackend(write_settle_seconds=0.02)
    paint(platform.backend, "2027-07-01", "2028-01-31", "100")
    platform.backend.ignore_writes = True
    result = run("prices", "push", write(tmp_path, PERIOD_FILE), "--apply", input="apply\n")
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "fake took the prices and applies them in the background" in text
    assert "2 periods of the file are saved" in text and len(saved()) == 2


def test_the_columns_named_in_the_configuration_are_read(env) -> None:
    platform, tmp_path = env
    paint(platform.backend, "2027-07-01", "2027-07-31", "100")
    path = write(tmp_path, NIGHT_FILE)
    refused = run("prices", "push", path)
    assert refused.exit_code == 1
    text = flat(refused.output)
    assert "missing header column(s): the price" in text
    assert "named under [prices.columns] in the configuration" in text
    assert "Traceback" not in refused.output

    config = tmp_path / "config.toml"
    config.write_text(config.read_text()
                      + '\n[prices.columns]\nprice = ["suggested_price_eur", "price"]\n')
    result = run("prices", "push", path)
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert ("Read: the night from 'date', the price from 'suggested_price_eur', the minimum "
            "stay from 'min_nights', the name from 'period'.") in text
    assert "Not used: 'weekday', 'current_price_eur', 'status', 'holiday'." in text
    assert "1 period, 1 with a price of its own for the nights of Friday and Saturday." in text
    assert "3 of 3 date(s) would change" in text and "60.00" not in text


@pytest.mark.parametrize("command", [("prices", "push"), ("prices", "periods", "import")])
def test_a_file_that_cannot_be_read_is_one_line(env, command) -> None:
    _, tmp_path = env
    missing = run(*command, str(tmp_path / "nope.csv"))
    assert missing.exit_code == 1
    assert flat(missing.output) == f"error: cannot read {tmp_path / 'nope.csv'}: No such file " \
                                   "or directory"
    folder = run(*command, str(tmp_path))
    assert folder.exit_code == 1 and "cannot read" in folder.output
    odd = tmp_path / "odd.csv"
    odd.write_bytes(b"start_date,end_date,price\n2027-07-01,2027-07-02,\xff\xfe\n")
    binary = run(*command, str(odd))
    assert binary.exit_code == 1 and "is not UTF-8" in binary.output
    for result in (missing, folder, binary):
        assert "Traceback" not in result.output
    assert saved() == []


# ---------------------------------------------------------------------- the list


def test_the_list_says_how_periods_get_there_when_there_are_none(env) -> None:
    platform, _ = env
    result = run("prices", "periods")
    assert result.exit_code == 0
    text = flat(result.output)
    assert text.startswith("No period is saved yet.")
    for way in ("`rentalkit prices push FILE --apply`", "`rentalkit prices periods import FILE`",
                "`rentalkit prices periods adopt`"):
        assert way in text
    assert platform.built == 0, "no platform call"


def test_the_list_is_grouped_by_name_and_year(env) -> None:
    platform, _ = env
    store().save_periods([
        period("2026-12-20", "2027-01-06", "200", name="Christmas", min_stay=4),
        period("2027-07-05", "2027-07-18", "150", "180", name="Summer", min_stay=3),
        period("2027-12-20", "2028-01-06", "220", name="christmas", moves="weekday"),
        period("2027-03-26", "2027-03-29", "160", moves="easter"),
    ], origin="file")
    result = run("prices", "periods")
    assert result.exit_code == 0, result.output
    rows = [flat(line.replace("│", " ")) for line in result.output.splitlines() if "│" in line]
    assert rows == [
        "Christmas 2026 1 2026-12-20 2027-01-06 18 200.00 4 date file",
        "Christmas 2027 3 2027-12-20 2028-01-06 18 220.00 weekday file",
        "Summer 2027 2 2027-07-05 2027-07-18 14 150.00 180.00 3 date file",
        "(no name) 2027 4 2027-03-26 2027-03-29 4 160.00 easter file",
    ]
    for column in ("name", "year", "id", "from", "to", "nights", "price", "weekend price",
                   "min stay", "moves", "origin"):
        assert column in result.output
    assert "4 periods, 54 nights." in flat(result.output)
    assert platform.built == 0, "no platform call"

    of_year = run("prices", "periods", "--year", "2026")
    assert "2026-12-20" in of_year.output and "Summer" not in of_year.output
    assert "1 period, 18 nights." in flat(of_year.output)
    named = run("prices", "periods", "--name", " CHRISTMAS ")
    assert "2026-12-20" in named.output and "2027-12-20" in named.output
    assert "Summer" not in named.output
    both = run("prices", "periods", "--name", "christmas", "--year", "2027")
    assert "2027-12-20" in both.output and "2026-12-20" not in both.output
    unnamed = run("prices", "periods", "--name", "")
    assert "2027-03-26" in unnamed.output and "Summer" not in unnamed.output


def test_a_name_or_a_year_that_matches_nothing_says_what_there_is(env) -> None:
    store().save_periods([period("2026-12-20", "2027-01-06", name="Christmas"),
                          period("2027-07-05", "2027-07-18", name="Summer")], origin="file")
    for command in (("prices", "periods", "--name", "Easter"),
                    ("prices", "periods", "set", "Easter", "--moves", "easter"),
                    ("prices", "periods", "remove", "Easter"),
                    ("prices", "periods", "forget", "Easter")):
        result = run(*command)
        assert result.exit_code == 1, command
        assert ("error: No saved period is named 'Easter'. The names there are: Christmas, "
                "Summer.") in flat(result.output), command
    year = run("prices", "periods", "--year", "2030")
    assert year.exit_code == 1
    assert ("No saved period is listed under 2030. There are saved periods under 2026, 2027."
            ) in flat(year.output)
    other = run("prices", "periods", "forget", "Summer", "--year", "2026")
    assert other.exit_code == 1
    assert "'Summer' has no period in 2026. It has periods in 2027." in flat(other.output)
    nobody = run("prices", "periods", "forget")
    assert nobody.exit_code == 1 and "Say which periods" in nobody.output
    missing = run("prices", "periods", "forget", "--id", "99")
    assert missing.exit_code == 1 and "no saved period with the id 99" in flat(missing.output)
    assert len(saved()) == 2


def test_a_list_option_before_a_command_is_refused_and_nothing_is_done(env) -> None:
    platform, _ = env
    store().save_periods([period("2025-12-20", "2026-01-06", "180", name="Christmas"),
                          period("2026-12-20", "2027-01-06", "200", name="Christmas"),
                          period("2027-07-05", "2027-07-18", "150", name="Summer"),
                          period("2027-12-20", "2028-01-06", "220", name="Christmas")],
                         origin="push")
    before = saved()
    for options, command, said in (
        (("--year", "2025"), ("forget", "Christmas"), "--year stands"),
        (("--year", "2025"), ("set", "Christmas", "--moves", "weekday"), "--year stands"),
        (("--year", "2027"), ("remove", "Christmas", "--price", "100", "--apply"),
         "--year stands"),
        (("--name", "Summer"), ("forget", "Christmas"), "--name stands"),
        (("--name", ""), ("check",), "--name stands"),
        (("--year", "2027", "--name", "Summer"), ("forget", "--id", "1"),
         "--year and --name stand"),
    ):
        result = run("prices", "periods", *options, *command, input="apply\n")
        assert result.exit_code == 1, (options, command)
        both = len(options) == 4
        assert (f"error: {said} before the command `{command[0]}`: there "
                f"{'they only choose' if both else 'it only chooses'} what the list shows, and "
                f"`{command[0]}` would not see {'them' if both else 'it'}. Write the options "
                f"of a command after its name; `rentalkit prices periods {command[0]} --help` "
                "lists them.") in flat(result.output), (options, command)
    assert saved() == before, "nothing was forgotten, changed or removed"
    assert platform.built == 0 and platform.backend.price_writes == []
    # After the command they are its own.
    one = run("prices", "periods", "forget", "Christmas", "--year", "2025")
    assert one.exit_code == 0 and "1 period taken off the list." in flat(one.output)
    assert len(saved()) == 3


# ------------------------------------------------------------------------ import


def test_import_saves_the_periods_of_a_file_and_writes_nothing(env) -> None:
    platform, tmp_path = env
    past = ("start_date,end_date,price,weekend_price,min_stay,name,moves\n"
            "2025-12-20,2026-01-06,200,,4,Christmas,date\n"
            "2026-04-03,2026-04-06,160,190,,Easter,easter\n")
    result = run("prices", "periods", "import", write(tmp_path, past))
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "2 periods saved. Nothing was written to the platform" in text
    assert "`rentalkit prices periods check` compares the list with it." in text
    assert "Read: the first night from 'start_date'" in text
    assert saved() == [
        ("Christmas", "2025-12-20", "2026-01-06", "200", None, 4, "date", "file"),
        ("Easter", "2026-04-03", "2026-04-06", "160", "190", None, "easter", "file"),
    ]
    assert platform.built == 0, "the platform is not even asked for"
    # The same file is refused by `prices push`: its first nights are in the past.
    pushed = run("prices", "push", write(tmp_path, past))
    assert pushed.exit_code == 1 and "in the past" in pushed.output

    bad = run("prices", "periods", "import", write(
        tmp_path, "from,to,price,moves\n2027-07-01,2027-07-05,9999,sideways\n", "bad.csv"))
    assert bad.exit_code == 1 and "line 2" in bad.output and "guard rails" in bad.output
    assert "is not one of date, easter, weekday" in flat(bad.output)
    assert len(saved()) == 2 and "Traceback" not in bad.output


# ------------------------------------------------------------------------- check


def test_check_compares_the_list_with_the_calendar(env) -> None:
    platform, _ = env
    backend = with_defaults(platform, **RATES)
    paint(backend, "2027-07-05", "2027-07-18", "150", "180", min_stay=3)
    paint(backend, "2027-08-02", "2027-08-08", "170")
    # Christmas was saved at 220 and the calendar shows the ordinary price.
    store().save_periods([period("2027-07-05", "2027-07-18", "150", "180", name="Summer",
                                 min_stay=3),
                          period("2027-12-20", "2027-12-26", "220", name="Christmas")],
                         origin="push")
    result = run("prices", "periods", "check", "--days", "400")
    assert result.exit_code == 0, result.output
    text = flat(result.output.replace("│", " "))
    assert "The calendar of fake from 2026-12-03 to 2028-01-06." in text
    assert "Ordinary price: 100.00 a night, 120.00 on the nights of Friday and Saturday." in text
    assert "Summer 1 2027-07-05 2027-07-18 150.00 180.00 3 14 as saved" in text
    assert ("Christmas 2 2027-12-20 2027-12-26 220.00 7 7 of 7 nights differ, first 2027-12-20 "
            "2027-12-20..2027-12-23: 100.00, min stay 2; 2027-12-24..2027-12-25: 120.00, min "
            "stay 2; 2027-12-26: 100.00, min stay 2") in text
    assert "Other prices: nights outside every saved period that do not cost the ordinary" in text
    assert "2027-08-02 2027-08-08 7 170.00 2" in text
    assert "`rentalkit prices periods adopt --other` saves these as periods" in text
    assert "Rule-sets" not in text, "a platform without such a note gets no such line"
    assert backend.price_writes == [] and len(saved()) == 2, "nothing is changed"


def test_check_takes_the_ordinary_price_from_the_options_where_the_platform_has_none(
        env) -> None:
    platform, _ = env
    backend = platform.backend
    paint(backend, "2026-12-01", "2027-01-31", "100", "120")
    paint(backend, "2026-12-24", "2026-12-26", "190")
    unknown = run("prices", "periods", "check", "--days", "30")
    assert unknown.exit_code == 0, unknown.output
    text = flat(unknown.output)
    assert "No saved period has a night in this span." in text
    assert "Ordinary price:" not in text
    assert ("note: The ordinary price of fake is not known here, so the nights at that price "
            "are in the list of other prices too. Give it with --base") in text
    assert "adopt --other` saves" not in text

    given = run("prices", "periods", "check", "--days", "30", "--base", "100",
                "--weekend-base", "120")
    text = flat(given.output.replace("│", " "))
    assert "Ordinary price: 100.00 a night, 120.00 on the nights of Friday and Saturday." in text
    assert "2026-12-24 2026-12-26 3 190.00 2" in text and "not known" not in text
    paint(backend, "2026-12-24", "2026-12-26", "100", "120")
    quiet = run("prices", "periods", "check", "--days", "30", "--base", "100",
                "--weekend-base", "120")
    assert ("No other prices: outside the saved periods the calendar shows the ordinary price "
            "only.") in flat(quiet.output)

    wrong = run("prices", "periods", "check", "--base", "a lot")
    assert wrong.exit_code == 1
    assert "error: --base 'a lot' is not a number. Use a decimal point." in flat(wrong.output)
    assert run("prices", "periods", "check", "--weekend-base", "0").exit_code == 1


def test_check_says_what_the_platform_cannot_show_through_its_api(env) -> None:
    platform, _ = env
    backend = with_defaults(platform, **RATES)
    backend.capabilities().notes["price_rules"] = (
        "Rule-sets made in the calendar of this platform can be listed only there.")
    result = run("prices", "periods", "check", "--days", "10")
    assert result.exit_code == 0, result.output
    assert ("Rule-sets made in the calendar of this platform can be listed only there."
            ) in flat(result.output)
    info = flat(run("backend", "info").output)
    assert "calendar_defaults" in info and "price_rules: Rule-sets made in the calendar" in info


def test_check_passes_on_what_the_platform_could_not_say(env) -> None:
    platform, _ = env
    with_defaults(platform, problems=("The base price could not be read (HTTP 404).",))
    result = run("prices", "periods", "check", "--days", "10")
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "note: The base price could not be read (HTTP 404)." in text
    assert "note: The ordinary price of fake is not known here" in text


# ------------------------------------------------------------------------- adopt


def test_adopt_takes_a_span_of_the_calendar_over(env) -> None:
    platform, _ = env
    backend = platform.backend
    paint(backend, "2027-07-05", "2027-07-18", "150", "180", min_stay=3)
    result = run("prices", "periods", "adopt", "--from", "2027-07-01", "--to", "2027-07-31",
                 "--name", "Summer")
    assert result.exit_code == 0, result.output
    assert "1 period saved. fake was only read: nothing was written." in flat(result.output)
    assert saved() == [("Summer", "2027-07-05", "2027-07-18", "150", "180", 3, "date",
                        "calendar")]
    assert backend.price_writes == []

    empty = run("prices", "periods", "adopt", "--from", "2029-01-01", "--to", "2029-01-31")
    assert empty.exit_code == 0
    assert ("fake shows no price between 2029-01-01 and 2029-01-31: nothing was saved."
            ) in flat(empty.output)
    assert len(saved()) == 1


def test_adopt_other_takes_every_other_price_over(env) -> None:
    platform, _ = env
    backend = with_defaults(platform, **RATES)
    paint(backend, "2027-07-05", "2027-07-18", "150", "180", min_stay=3)
    paint(backend, "2027-08-02", "2027-08-08", "170")
    result = run("prices", "periods", "adopt", "--other", "--name", "From the calendar")
    assert result.exit_code == 0, result.output
    assert "2 periods saved. fake was only read: nothing was written." in flat(result.output)
    assert saved() == [
        ("From the calendar", "2027-07-05", "2027-07-18", "150", "180", 3, "date", "calendar"),
        ("From the calendar", "2027-08-02", "2027-08-08", "170", None, 2, "date", "calendar"),
    ]
    again = run("prices", "periods", "adopt", "--other")
    assert again.exit_code == 0
    assert ("fake shows no other price between 2026-12-03 and 2027-12-02: nothing was saved."
            ) in flat(again.output)
    assert backend.price_writes == [] and len(saved()) == 2


def test_adopt_other_needs_the_ordinary_price(env) -> None:
    platform, _ = env
    paint(platform.backend, "2026-12-01", "2027-12-31", "100", "120")
    paint(platform.backend, "2027-08-02", "2027-08-08", "170")
    refused = run("prices", "periods", "adopt", "--other")
    assert refused.exit_code == 1
    text = flat(refused.output)
    assert "error: The ordinary price of fake is not known here" in text
    assert "Give it with --base (and --weekend-base" in text and saved() == []

    with_defaults(platform, problems=("The base price could not be read (HTTP 404).",))
    why = run("prices", "periods", "adopt", "--other")
    assert why.exit_code == 1
    assert "note: The base price could not be read (HTTP 404)." in flat(why.output)

    platform.backend = FakeBackend()
    paint(platform.backend, "2026-12-01", "2027-12-31", "100", "120")
    paint(platform.backend, "2027-08-02", "2027-08-08", "170")
    given = run("prices", "periods", "adopt", "--other", "--base", "100", "--weekend-base",
                "120", "--days", "300")
    assert given.exit_code == 0, given.output
    assert saved() == [("", "2027-08-02", "2027-08-08", "170", None, 2, "date", "calendar")]


def test_adopt_wants_a_span_or_the_other_prices(env) -> None:
    for options in ((), ("--from", "2027-07-01"), ("--to", "2027-07-31"),
                    ("--other", "--from", "2027-07-01", "--to", "2027-07-31")):
        result = run("prices", "periods", "adopt", *options)
        assert result.exit_code == 1, options
        assert "Say what to take over: the prices of one span with --from and --to, or with " \
               "--other" in flat(result.output), options
    mixed = run("prices", "periods", "adopt", "--from", "2027-07-01", "--to", "2027-07-31",
                "--base", "100")
    assert mixed.exit_code == 1
    assert "--days, --base and --weekend-base go with --other" in flat(mixed.output)
    backwards = run("prices", "periods", "adopt", "--from", "2027-07-31", "--to", "2027-07-01")
    assert backwards.exit_code == 1 and "is before the first night" in backwards.output
    assert saved() == []


# --------------------------------------------------------------------------- set


def test_set_gives_another_name_and_another_way_to_move(env) -> None:
    platform, _ = env
    store().save_periods([period("2026-04-03", "2026-04-06", "160", name="Spring"),
                          period("2027-03-26", "2027-03-29", "170", name="Spring"),
                          period("2027-07-05", "2027-07-18", "150")], origin="file")
    result = run("prices", "periods", "set", "spring", "--name", "Easter", "--moves", "easter")
    assert result.exit_code == 0, result.output
    assert ("2 periods changed. Only the list changed: the calendar was not touched."
            ) in flat(result.output)
    assert [(row[0], row[6]) for row in saved()] == [
        ("Easter", "easter"), ("Easter", "easter"), ("", "date")]

    one = run("prices", "periods", "set", "Easter", "--year", "2026", "--moves", "date")
    assert one.exit_code == 0 and "1 period changed." in flat(one.output)
    by_id = run("prices", "periods", "set", "--id", "3", "--id", "2", "--name", "Summer")
    assert by_id.exit_code == 0 and "2 periods changed." in flat(by_id.output)
    assert [(row[0], row[6]) for row in saved()] == [
        ("Easter", "date"), ("Summer", "easter"), ("Summer", "date")]

    sideways = run("prices", "periods", "set", "Summer", "--moves", "sideways")
    assert sideways.exit_code == 1
    assert "A period moves in one of these ways: date, easter, weekday." in flat(sideways.output)
    nothing = run("prices", "periods", "set", "Summer")
    assert nothing.exit_code == 1 and "Nothing to change" in nothing.output
    both = run("prices", "periods", "set", "Summer", "--id", "1", "--moves", "date")
    assert both.exit_code == 1 and "either their name or --id" in flat(both.output)
    long = run("prices", "periods", "set", "Summer", "--name", "x" * 81)
    assert long.exit_code == 1 and "longer than 80 characters" in long.output
    assert platform.built == 0, "only the list changes"


# ------------------------------------------------------------------------- reuse


def test_reuse_writes_the_file_for_the_year_after(env) -> None:
    platform, tmp_path = env
    # Easter is saved after Spring and so cuts it in two: no two saved periods share a night.
    store().save_periods([
        period("2026-12-20", "2027-01-06", "200", "230", name="Christmas", min_stay=4),
        period("2027-03-20", "2027-04-10", "120", name="Spring", min_stay=2),
        period("2027-03-26", "2027-03-29", "160", name="Easter", moves="easter"),
        period("2027-07-05", "2027-07-18", "150", "180", name="Summer", min_stay=3),
    ], origin="push")
    out_file = tmp_path / "next.csv"
    result = run("prices", "periods", "reuse", "--year", "2028", "--raise", "3", "--round", "5",
                 "--out", str(out_file))
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert f"Wrote 4 periods to {out_file}." in text
    assert "in place of the file" not in text
    # Easter 2028 lies after Spring: nothing is cut, and the nights Easter lay on are
    # nights of Spring again.
    assert text.count("note:") == 2
    assert ("note: 'Christmas' (2027-12-20..2028-01-06) reaches over the edge of the span "
            "2028-01-01..2028-12-31: its nights 2027-12-20..2027-12-31 are not in this file."
            ) in text
    assert ("note: The nights 2028-03-26..2028-03-29, where 'Easter' (2027-03-26..2027-03-29) "
            "lay a year before, are nights of 'Spring' again: it lies on both sides of "
            "them.") in text
    assert ("Nothing was written to the platform. Look at the file, then see what it would "
            f"change: `rentalkit prices push {out_file}` (a dry run).") in text
    assert out_file.read_text() == (
        "start_date,end_date,price,weekend_price,min_stay,name,moves\n"
        "2028-01-01,2028-01-06,205,235,4,Christmas,date\n"
        "2028-03-20,2028-04-10,125,,2,Spring,date\n"
        "2028-04-14,2028-04-17,165,,,Easter,easter\n"
        "2028-07-05,2028-07-18,155,185,3,Summer,date\n")
    # What was written is a price file like any other.
    read = prices.read_price_file(out_file.read_text(), min_price=D("50"), max_price=D("500"),
                                  today=TODAY)
    assert [p.name for p in read.periods] == ["Christmas", "Spring", "Easter", "Summer"]
    assert platform.built == 0 and len(saved()) == 5, "the platform and the list are as before"

    again = run("prices", "periods", "reuse", "--from", "2028-07-01", "--to", "2028-07-31",
                "--out", str(out_file))
    assert again.exit_code == 0, again.output
    assert f"Wrote 1 period to {out_file}, in place of the file that was there." in flat(
        again.output)
    assert out_file.read_text() == (
        "start_date,end_date,price,weekend_price,min_stay,name,moves\n"
        "2028-07-05,2028-07-18,150,180,3,Summer,date\n")


def test_reuse_prints_the_notes(env) -> None:
    _, tmp_path = env
    store().save_periods([
        period("2026-03-20", "2026-04-10", "120", name="Spring"),
        period("2026-04-03", "2026-04-06", "160", name="Easter", moves="easter"),
        period("2026-12-20", "2027-01-06", "200", name="Christmas"),
    ], origin="push")
    result = run("prices", "periods", "reuse", "--year", "2027", "--out",
                 str(tmp_path / "next.csv"))
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert ("note: 'Easter' (2027-03-26..2027-03-29) takes the nights 2027-03-26..2027-03-29 "
            "from 'Spring' (2027-03-20..2027-04-02): a period that moves with Easter comes "
            "first.") in text
    assert ("note: The nights 2027-04-03..2027-04-06, where 'Easter' (2026-04-03..2026-04-06) "
            "lay a year before, are nights of 'Spring' again: it lies on both sides of "
            "them.") in text
    assert "Wrote 4 periods" in text
    assert (tmp_path / "next.csv").read_text().splitlines()[1:4] == [
        "2027-03-20,2027-03-25,120,,,Spring,date", "2027-03-26,2027-03-29,160,,,Easter,easter",
        "2027-03-30,2027-04-10,120,,,Spring,date"]
    # This year's file: the nights that are over are left out, and a note says so.
    now = run("prices", "periods", "reuse", "--year", "2026", "--years", "0", "--out",
              str(tmp_path / "now.csv"))
    assert now.exit_code == 0, now.output
    assert "before today (2026-12-03) were left out." in flat(now.output)
    assert (tmp_path / "now.csv").read_text().splitlines()[1:] == [
        "2026-12-20,2026-12-31,200,,,Christmas,date"]


@pytest.mark.parametrize("options", [("--round", "1e-30"), ("--raise", "1e30")])
def test_reuse_with_a_number_it_cannot_reckon_with_is_one_line_and_no_file(env, options) -> None:
    _, tmp_path = env
    store().save_periods([period("2027-07-05", "2027-07-18", "150", "180", name="Summer")],
                         origin="push")
    out_file = tmp_path / "next.csv"
    result = run("prices", "periods", "reuse", "--year", "2028", *options, "--out", str(out_file))
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
    text = flat(result.output)
    assert text.startswith("error: ") and "too many digits" in text
    assert "Traceback" not in result.output and not out_file.exists()


def test_a_saved_period_at_the_end_of_the_calendar_does_not_stop_reuse_or_a_push(env) -> None:
    platform, tmp_path = env
    far = write(tmp_path, "start_date,end_date,price,name\n9999-12-20,9999-12-31,150,Far\n"
                          "2027-07-05,2027-07-18,150,Summer\n")
    taken = run("prices", "periods", "import", far)
    assert taken.exit_code == 0, taken.output
    out_file = tmp_path / "next.csv"
    result = run("prices", "periods", "reuse", "--year", "2028", "--out", str(out_file))
    assert result.exit_code == 0, result.output
    assert "note: 1 saved period lies too near the end of the calendar" in flat(result.output)
    assert out_file.read_text().splitlines()[1:] == ["2028-07-05,2028-07-18,150,,,Summer,date"]
    # Written, the file gets as far as the platform: here a dry run of both periods.
    dry = run("prices", "push", far)
    assert dry.exit_code == 0 and isinstance(dry.exception, type(None)), dry.output
    assert "26 of 26 date(s) would change" in flat(dry.output)


def test_reuse_with_nothing_to_reuse_names_the_years_there_are(env) -> None:
    _, tmp_path = env
    out_file = tmp_path / "next.csv"
    empty = run("prices", "periods", "reuse", "--year", "2028", "--out", str(out_file))
    assert empty.exit_code == 1
    assert "error: Nothing to reuse: no period is saved yet. No file was written." in flat(
        empty.output)
    store().save_periods([period("2026-12-20", "2027-01-06", "200", name="Christmas"),
                          period("2027-07-05", "2027-07-18", "150", name="Summer")],
                         origin="push")
    result = run("prices", "periods", "reuse", "--year", "2030", "--out", str(out_file))
    assert result.exit_code == 1
    assert ("error: Nothing to reuse for 2030-01-01..2030-12-31: moved by 1 year, no saved "
            "period has a night there (nights before today are left out). There are saved "
            "periods under 2026, 2027. No file was written.") in flat(result.output)
    assert not out_file.exists()
    two = run("prices", "periods", "reuse", "--year", "2029", "--years", "2", "--out",
              str(out_file))
    assert two.exit_code == 0 and "2029-07-05,2029-07-18,150,,,Summer,date" in out_file.read_text()


def test_reuse_answers_wrong_options_and_a_file_it_cannot_write_with_one_line(env) -> None:
    _, tmp_path = env
    store().save_periods([period("2027-07-05", "2027-07-18", "150", name="Summer")],
                         origin="push")
    target = str(tmp_path / "next.csv")
    for options in ((), ("--year", "2028", "--from", "2028-01-01", "--to", "2028-12-31"),
                    ("--from", "2028-01-01")):
        result = run("prices", "periods", "reuse", *options, "--out", target)
        assert result.exit_code == 1, options
        assert "Say which nights the file is for: a whole year with --year, or a span with " \
               "--from and --to." in flat(result.output), options
    for options, sentence in (
            (("--raise", "a lot"), "The raise 'a lot' is not a number. Use a decimal point."),
            (("--round", "0"), "The rounding step must be greater than 0"),
            (("--raise", "300"), "is above the guard rail 500"),
            (("--years", "31"), "The number of years must be between 0 and 30.")):
        result = run("prices", "periods", "reuse", "--year", "2028", *options, "--out", target)
        assert result.exit_code == 1 and sentence in flat(result.output), options
    assert not (tmp_path / "next.csv").exists()

    nowhere = run("prices", "periods", "reuse", "--year", "2028", "--out",
                  str(tmp_path / "no" / "such" / "folder.csv"))
    assert nowhere.exit_code == 1
    assert flat(nowhere.output) == (f"error: cannot write {tmp_path / 'no/such/folder.csv'}: "
                                    "No such file or directory")
    folder = run("prices", "periods", "reuse", "--year", "2028", "--out", str(tmp_path))
    assert folder.exit_code == 1 and "cannot write" in folder.output
    for result in (nowhere, folder):
        assert "Traceback" not in result.output


# ------------------------------------------------------------------------ remove


def summer(platform: Platform) -> FakeBackend:
    """Summer is in the calendar and on the list; the platform says its ordinary prices."""
    backend = with_defaults(platform, **RATES)
    paint(backend, "2027-07-05", "2027-07-18", "150", "180", min_stay=3)
    store().save_periods([period("2027-07-05", "2027-07-18", "150", "180", name="Summer",
                                 min_stay=3)], origin="push")
    return backend


def test_remove_is_a_dry_run_by_default(env) -> None:
    platform, _ = env
    backend = summer(platform)
    result = run("prices", "periods", "remove", "Summer")
    assert result.exit_code == 0, result.output
    text = flat(result.output.replace("│", " "))
    assert "Periods to take out of the calendar" in text
    assert "Summer 2027 1 2027-07-05 2027-07-18 14 150.00 180.00 3 date push" in text
    assert "2027-07-05 2027-07-08 4 150.00 100.00 -33.3% 3 2" in text
    assert "2027-07-09 2027-07-10 2 180.00 120.00 -33.3% 3 2" in text
    assert "14 of 14 date(s) would change." in text
    assert ("Dry run: nothing was changed. Re-run with --apply to write the ordinary price "
            "back and take the periods off the list.") in text
    assert backend.price_writes == [] and len(saved()) == 1


def test_remove_writes_the_ordinary_price_back_after_the_typed_word(env) -> None:
    platform, _ = env
    backend = summer(platform)
    refused = run("prices", "periods", "remove", "Summer", "--apply", input="yes\n")
    assert refused.exit_code == 1 and "Cancelled: nothing was changed." in refused.output
    assert backend.price_writes == [] and len(saved()) == 1

    applied = run("prices", "periods", "remove", "summer", "--apply", input="apply\n")
    assert applied.exit_code == 0, applied.output
    text = flat(applied.output)
    assert "Type 'apply' to write the ordinary price back on 14 date(s) on fake" in text
    assert "Prices written and verified on every date." in text
    assert "1 period taken off the list." in text
    assert [(backend.calendar[day(d)].price, backend.calendar[day(d)].min_stay)
            for d in ("2027-07-08", "2027-07-09", "2027-07-10", "2027-07-11")] == [
        (D("100"), 2), (D("120"), 2), (D("120"), 2), (D("100"), 2)]
    assert saved() == []
    record = store().audit_log()[0]
    assert record["action"] == "prices.apply" and record["detail"]["origin"] == "periods.remove"
    assert "Summer" not in str(record["detail"]), "a name is not in the audit record"


def test_remove_takes_the_price_from_the_options_where_the_platform_has_none(env) -> None:
    platform, _ = env
    backend = platform.backend
    paint(backend, "2027-07-01", "2027-07-31", "150", min_stay=3)
    store().save_periods([period("2027-07-05", "2027-07-18", "150", name="Summer",
                                 min_stay=3)], origin="push")
    unknown = run("prices", "periods", "remove", "--id", "1")
    assert unknown.exit_code == 1
    text = flat(unknown.output)
    assert "error: The ordinary price to write back is not known here." in text
    assert "Give it with --price (and --weekend-price" in text

    outside = run("prices", "periods", "remove", "--id", "1", "--price", "20")
    assert outside.exit_code == 1 and "outside the guard rails 50..500" in flat(outside.output)
    both = run("prices", "periods", "remove", "--id", "1", "--price", "100", "--min-stay", "2",
               "--keep-min-stay")
    assert both.exit_code == 1 and "not both" in both.output

    dry = run("prices", "periods", "remove", "--id", "1", "--price", "100", "--weekend-price",
              "120")
    assert dry.exit_code == 0, dry.output
    text = flat(dry.output)
    assert "warning: the minimum stay of 14 nights (2027-07-05..2027-07-18) stays as it is" in text
    assert "Give the one to write with --min-stay" in text

    applied = run("prices", "periods", "remove", "--id", "1", "--price", "100",
                  "--weekend-price", "120", "--min-stay", "1", "--apply", input="apply\n")
    assert applied.exit_code == 0, applied.output
    assert [(backend.calendar[day(d)].price, backend.calendar[day(d)].min_stay)
            for d in ("2027-07-08", "2027-07-09")] == [(D("100"), 1), (D("120"), 1)]
    assert backend.calendar[day("2027-07-19")].price == D("150"), "the nights around it stay"
    assert saved() == []


def test_remove_keeps_the_periods_when_the_write_fails(env) -> None:
    platform, _ = env
    backend = summer(platform)
    backend.ignore_writes = True
    result = run("prices", "periods", "remove", "Summer", "--apply", input="apply\n")
    assert result.exit_code == 1
    text = flat(result.output)
    assert "do not match after re-reading" in text and "The periods stay on the list." in text
    assert "taken off the list" not in text and "Traceback" not in result.output
    assert len(saved()) == 1

    def refuse(ranges):
        raise WriteError("fake refused the prices (HTTP 422)")

    backend.ignore_writes = False
    backend.set_prices = refuse
    refused = run("prices", "periods", "remove", "Summer", "--apply", input="apply\n")
    assert refused.exit_code == 1 and "fake refused the prices (HTTP 422)" in refused.output
    assert "The periods stay on the list." in flat(refused.output) and len(saved()) == 1


def test_remove_with_nothing_to_change_only_takes_the_periods_off_the_list(env) -> None:
    platform, _ = env
    backend = summer(platform)
    paint(backend, "2027-07-05", "2027-07-18", "100", "120")
    dry = run("prices", "periods", "remove", "Summer")
    assert "0 of 14 date(s) would change." in flat(dry.output) and len(saved()) == 1
    result = run("prices", "periods", "remove", "Summer", "--apply")
    assert result.exit_code == 0, result.output
    assert ("Nothing to change: fake already shows the ordinary price on every night, so "
            "nothing was written. 1 period taken off the list.") in flat(result.output)
    assert backend.price_writes == [] and saved() == [] and store().audit_log() == []


def test_remove_of_a_period_in_the_past_points_to_forget(env) -> None:
    platform, _ = env
    with_defaults(platform, **RATES)
    store().save_periods([period("2026-07-05", "2026-07-18", "150", name="Summer")],
                         origin="file")
    result = run("prices", "periods", "remove", "Summer", "--apply")
    assert result.exit_code == 1
    text = flat(result.output)
    assert "This period lies in the past (the last night is 2026-07-18)" in text
    assert "`rentalkit prices periods forget` takes it off the list." in text
    assert len(saved()) == 1 and platform.backend.price_writes == []


# ------------------------------------------------------------------------ forget


def test_forget_takes_periods_off_the_list_and_leaves_the_calendar(env) -> None:
    platform, _ = env
    store().save_periods([period("2026-12-20", "2027-01-06", "200", name="Christmas"),
                          period("2027-12-20", "2028-01-06", "220", name="Christmas"),
                          period("2027-07-05", "2027-07-18", "150", name="Summer")],
                         origin="push")
    one = run("prices", "periods", "forget", "Christmas", "--year", "2026")
    assert one.exit_code == 0, one.output
    assert ("1 period taken off the list. The calendar of the platform was not touched: the "
            "prices on these nights stay as they are there.") in flat(one.output)
    assert [row[1] for row in saved()] == ["2027-07-05", "2027-12-20"]
    rest = run("prices", "periods", "forget", "--id", "2", "--id", "3")
    assert rest.exit_code == 0 and "2 periods taken off the list." in flat(rest.output)
    assert saved() == []
    assert platform.built == 0, "the platform is not even asked for"


def test_the_help_names_every_command_of_the_group(env) -> None:
    shown = run("prices", "periods", "--help")
    assert shown.exit_code == 0
    for command in ("check", "import", "adopt", "set", "reuse", "remove", "forget"):
        assert f" {command} " in shown.output, command
    assert "Without a command: the list." in flat(shown.output)
    assert " periods " in run("prices", "--help").output
