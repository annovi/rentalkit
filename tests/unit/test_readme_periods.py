"""What the README says about price files and price periods is what the code does: the
header names of a price file, its example files, the commands and their options, the
words for the way a period moves, the names on the page Prices. Whoever changes one
changes the other with it.
"""

from __future__ import annotations

import re
import shlex
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
import typer

from rentalkit import cli
from rentalkit.config import DEFAULT_CONFIG_TOML, Config, load_config
from rentalkit.errors import ConfigError
from rentalkit.models import MOVES, PERIOD_NAME_LIMIT, PRICE_FILE_FIELDS
from rentalkit.services import periods, prices, saved_periods
from rentalkit.store import PERIOD_ORIGINS
from tests.contract.harness import (
    Beds24Harness,
    HospitableHarness,
    HostexHarness,
    SmoobuHarness,
)

ROOT = Path(__file__).resolve().parents[2]
README = (ROOT / "README.md").read_text(encoding="utf-8")
TEMPLATES = ROOT / "src" / "rentalkit" / "web" / "templates"
# The examples of the README lie ahead of this day.
TODAY = date(2026, 12, 1)
GUARDS = dict(min_price=Config().prices.min_price, max_price=Config().prices.max_price)


def section(title: str) -> str:
    """One part of the README: from its heading to the next one of the same kind."""
    start = README.index(f"\n### {title}\n")
    return README[start:README.index("\n### ", start + 1)]


def blocks(text: str, kind: str) -> list[str]:
    """The code blocks of one kind in a text, without the indent of a block in a list."""
    found = re.findall(rf"^( *)```{kind}\n(.*?)^ *```$", text, flags=re.S | re.M)
    return ["".join(line[len(indent):] for line in body.splitlines(keepends=True))
            for indent, body in found]


def table(text: str, first_heading: str) -> list[list[str]]:
    """The rows of the table whose first column is headed so, cell by cell."""
    lines = text.splitlines()
    at = next(index for index, line in enumerate(lines)
              if line.startswith(f"| {first_heading} |"))
    rows = []
    for line in lines[at + 2:]:
        if not line.startswith("|"):
            break
        rows.append([cell.strip() for cell in line.strip("|").split("|")])
    return rows


def names(cell: str) -> tuple[str, ...]:
    return tuple(re.findall(r"`([^`]+)`", cell))


PRICES = section("Prices from CSV")
PERIODS = section("Periods")


# ------------------------------------------------------------- the price file


def test_the_table_of_header_names_is_the_one_the_reader_uses() -> None:
    rows = table(PRICES, "Field")
    assert tuple(names(row[0])[0] for row in rows) == PRICE_FILE_FIELDS
    assert {names(row[0])[0]: names(row[1]) for row in rows} == prices.HEADER_NAMES
    by_field = {names(row[0])[0]: row[2] for row in rows}
    assert f"at most {PERIOD_NAME_LIMIT} characters" in by_field["name"]
    assert names(by_field["moves"]) == MOVES
    assert "from 1 to 30" in by_field["min_stay"]


def test_the_example_files_are_read_as_the_readme_says() -> None:
    plain, named = blocks(PRICES, "csv")
    found = prices.read_price_file(plain, today=TODAY, **GUARDS)
    assert found.old_header and prices.describe_reading(found) == []
    assert [(str(p.start), str(p.end), p.price, p.min_stay) for p in found.periods] == [
        ("2026-12-20", "2027-01-06", Decimal("180"), 4),
        ("2027-01-07", "2027-01-31", Decimal("120"), 2),
        ("2027-02-01", "2027-03-15", Decimal("150"), None),
    ]

    found = prices.read_price_file(named, today=TODAY, **GUARDS)
    assert [(p.name, p.price, p.weekend_price, p.min_stay, p.moves) for p in found.periods] == [
        ("Christmas", Decimal("180"), Decimal("210"), 4, "date"),
        ("Easter", Decimal("160"), Decimal("190"), 3, "easter"),
        ("Long weekend", Decimal("150"), None, 2, "weekday"),
        ("Summer", Decimal("140"), Decimal("165"), 3, "date"),
    ]
    assert found.unused == [] and not found.old_header
    assert prices.describe_reading(found)[-1] == (
        "4 periods, 3 with a price of its own for the nights of Friday and Saturday.")
    # The examples are what their names say: Easter holds Easter Sunday of its year, and
    # the long weekend begins on a Friday.
    easter, weekend = found.periods[1], found.periods[2]
    assert easter.start <= periods.easter(easter.start.year) <= easter.end
    assert weekend.start.weekday() == 4
    # Written, the file gives the ranges of the nights: the weekend nights on their own.
    ranges = prices.expand(found.periods)
    assert (str(ranges[0].start), str(ranges[0].end), ranges[0].price) == (
        "2026-12-20", "2026-12-24", Decimal("180"))
    assert (str(ranges[1].start), str(ranges[1].end), ranges[1].price) == (
        "2026-12-25", "2026-12-26", Decimal("210"))


def test_the_headers_with_a_currency_are_read_and_other_columns_are_left_alone() -> None:
    endings = re.search(r"may end with a currency: (.*?) are read like", PRICES).group(1)
    assert names(endings) == ("price_eur", "price_sun_thu_eur", "price_fri_sat_usd")
    row = "2027-07-05,2027-07-18,150,180,90\n"
    found = prices.read_price_file(
        "from,to,price_sun_thu_eur,price_fri_sat_usd,current_price\n" + row, **GUARDS)
    assert found.columns["price"] == "price_sun_thu_eur"
    assert found.columns["weekend_price"] == "price_fri_sat_usd"
    assert found.unused == ["current_price"], "never taken for the price"
    assert (found.periods[0].price, found.periods[0].weekend_price) == (
        Decimal("150"), Decimal("180"))
    found = prices.read_price_file("from;to;price_eur\n2027-07-05;2027-07-18;150\n", **GUARDS)
    assert found.columns["price"] == "price_eur", "and the semicolon stands between columns"
    # Two columns for one field are an error that names both.
    with pytest.raises(prices.PriceCsvError) as double:
        prices.read_price_file("from,to,price,price_sun_thu_eur\n2027-07-05,2027-07-18,1,2\n",
                               **GUARDS)
    assert "'price' and 'price_sun_thu_eur' both stand for the price" in str(double.value)


def test_rows_for_one_night_are_put_together_as_the_readme_says() -> None:
    assert ("they are one period; otherwise they are split where one of these two prices "
            "changes.") in PRICES
    assert ("a holiday inside a season, is then a period of one night, and the nights before "
            "and after it are two periods that keep their weekend price.") in PRICES
    # Monday 5 July 2027 to Sunday 18 July: 150, 180 on Friday and Saturday, and
    # Wednesday 14 July at 200.
    rows = ["date,price,name"]
    for day in range(5, 19):
        weekday = date(2027, 7, day).weekday()
        rows.append(f"2027-07-{day:02d},{200 if day == 14 else 180 if weekday in (4, 5) else 150}"
                    ",Summer")
    found = prices.read_price_file("\n".join(rows) + "\n", **GUARDS).periods
    assert [(str(p.start), str(p.end), p.price, p.weekend_price) for p in found] == [
        ("2027-07-05", "2027-07-13", Decimal("150"), Decimal("180")),
        ("2027-07-14", "2027-07-14", Decimal("200"), None),
        ("2027-07-15", "2027-07-18", Decimal("150"), Decimal("180"))]


def test_the_columns_of_the_configuration_are_read_as_the_readme_says(tmp_path) -> None:
    (example,) = blocks(PRICES, "toml")
    path = tmp_path / "config.toml"
    path.write_text(example, encoding="utf-8")
    columns = load_config(path).prices.columns
    assert columns == {"price": ["suggested_price", "price"], "min_stay": ["nights"]}
    text = "from,to,suggested_price,price,nights\n2027-07-05,2027-07-18,150,90,3\n"
    found = prices.read_price_file(text, columns=columns, **GUARDS)
    assert (found.periods[0].price, found.periods[0].min_stay) == (Decimal("150"), 3)
    assert found.unused == ["price"], "the first name that the file has is read"
    # Any other key is a configuration error.
    path.write_text(example + 'colour = "red"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="colour"):
        load_config(path)


def test_the_hint_in_the_configuration_can_be_switched_on(tmp_path) -> None:
    """The two commented lines under [prices], in the file `config init` writes, in the
    one for the always-on host and in the README: without the comment sign they load."""
    (shown,) = blocks(section_of_configure(), "toml")
    texts = (DEFAULT_CONFIG_TOML, shown,
             (ROOT / "deploy" / "nas" / "config.toml.example").read_text(encoding="utf-8"))
    for index, text in enumerate(texts):
        assert '"Prices from CSV")' in text
        hint = [line for line in text.splitlines()
                if line.startswith(("# [prices.columns]", "# price = "))]
        assert len(hint) == 2, index
        on = text
        for line in hint:
            on = on.replace(line, line[2:])
        path = tmp_path / f"config{index}.toml"
        path.write_text(on, encoding="utf-8")
        assert load_config(path).prices.columns == {"price": ["nightly_rate", "price"]}


def section_of_configure() -> str:
    start = README.index("\n## Configure\n")
    return README[start:README.index("\n### Credentials\n", start)]


def test_the_texts_name_the_readme_parts_as_they_are_called() -> None:
    assert "\n### Prices from CSV\n" in README and "\n### Periods\n" in README
    assert "(#prices-from-csv)" in README and "(#periods)" in README
    app = typer.main.get_command(cli.app)
    push = app.commands["prices"].commands["push"]
    take = app.commands["prices"].commands["periods"].commands["import"]
    for text in (push.params[0].help, take.params[0].help,
                 (TEMPLATES / "prices.html").read_text(encoding="utf-8"),
                 (TEMPLATES / "prices_preview.html").read_text(encoding="utf-8")):
        assert 'README, "Prices from CSV")' in " ".join(text.split())


# --------------------------------------------------------------- the commands


def commands() -> list[tuple[str, list[str]]]:
    """The command lines of the two parts, each as the words after `rentalkit`, without
    its comment and without the signs for what may be left out."""
    found = []
    for line in "".join(blocks(PRICES, "sh") + blocks(PERIODS, "sh")).splitlines():
        words = shlex.split(line.split("#")[0].replace("[", " ").replace("]", " "))
        assert words[0] == "rentalkit", line
        found.append((line, [word for word in words[1:] if word != "|"]))
    return found


def test_every_command_of_the_readme_is_one_the_tool_has() -> None:
    """Each line is parsed by the command it names: an option that is not there, or a
    value an option does not take, fails here. Nothing is run."""
    app = typer.main.get_command(cli.app)
    group = app.commands["prices"].commands["periods"]
    seen = set()
    for line, words in commands():
        assert words[0] == "prices", line
        if words[1] != "periods":
            command, rest = app.commands["prices"].commands[words[1]], words[2:]
        elif len(words) > 2 and words[2] in group.commands:
            command, rest = group.commands[words[2]], words[3:]
            seen.add(words[2])
        else:
            command, rest = group, words[2:]   # the list
            seen.add("")
        try:
            command.make_context(words[1], list(rest), resilient_parsing=False)
        except Exception as exc:   # what the parser says of a line it does not take
            pytest.fail(f"{line}: {type(exc).__name__}: {exc}")
    assert seen == {"", *group.commands}, "every command of the group is in the README"
    assert set(group.commands) == {"check", "import", "adopt", "set", "reuse", "remove",
                                   "forget"}


def test_the_options_named_in_the_text_are_options_of_the_commands() -> None:
    app = typer.main.get_command(cli.app)
    group = app.commands["prices"].commands["periods"]
    there = {option for command in (group, *group.commands.values(),
                                    app.commands["prices"].commands["push"])
             for param in command.params for option in param.opts}
    named = set(re.findall(r"`(--[a-z-]+)", PRICES + PERIODS))
    assert named and named <= there, sorted(named - there)
    for option in ("--base", "--weekend-base", "--price", "--weekend-price", "--min-stay",
                   "--keep-min-stay", "--year", "--id", "--years", "--raise", "--round",
                   "--other", "--from", "--to", "--apply"):
        assert f"`{option}" in PERIODS + PRICES, option


def test_the_numbers_of_the_readme_are_the_ones_of_the_code() -> None:
    app = typer.main.get_command(cli.app)
    group = app.commands["prices"].commands["periods"]
    defaults = {param.name: param.default for param in group.commands["reuse"].params}
    assert (defaults["years"], defaults["raise_"], defaults["round_"]) == (1, "0", "1")
    assert "`--years`, 1 unless you say otherwise" in PERIODS
    assert "`--round` (1 unless you say otherwise" in PERIODS
    assert cli.CHECK_DAYS == 365 and "check [--days 365]" in PERIODS
    assert periods.EASTER_PERIOD_NIGHTS == 10 and "at most ten nights" in PERIODS
    assert saved_periods.WEEKEND_PROBE_DAYS == 8 * 7 and "coming eight weeks" in PERIODS
    assert "audit\nrecord" in PERIODS and saved_periods.REMOVE_ORIGIN == "periods.remove"


def test_the_ways_to_move_and_the_origins_are_the_ones_of_the_code() -> None:
    assert tuple(names(row[0])[0] for row in table(PERIODS, "`moves`")) == MOVES
    assert tuple(names(row[0])[0] for row in table(PERIODS, "Origin")) == PERIOD_ORIGINS
    # What the table says of each way, on one example each (invented values).
    def moved(start: str, end: str, moves: str) -> tuple[str, str]:
        period = periods.move(prices.PricePeriod(
            start=date.fromisoformat(start), end=date.fromisoformat(end), price=Decimal("100"),
            moves=moves), 1)
        return str(period.start), str(period.end)

    assert moved("2028-02-27", "2028-02-29", "date") == ("2029-02-27", "2029-02-28")
    assert moved("2027-03-26", "2027-03-29", "easter") == ("2028-04-14", "2028-04-17")
    assert periods.easter(2027) == date(2027, 3, 28) and periods.easter(2028) == date(2028, 4, 16)
    assert moved("2027-05-14", "2027-05-17", "weekday") == ("2028-05-12", "2028-05-15")
    assert date(2028, 5, 12).weekday() == 4, "a Friday again, two days before the same date"


def test_the_year_of_the_readme_example_is_made_of_the_year_before() -> None:
    """`--year 2028` makes the file for all nights of 2028 from the periods of 2027."""
    assert "`--year 2028` makes the file for\nall nights of 2028 from the periods of 2027" \
        in PERIODS
    _plain, named = blocks(PRICES, "csv")
    saved = prices.read_price_file(named, **GUARDS).periods
    result = periods.reuse(saved, date(2028, 1, 1), date(2028, 12, 31), today=TODAY, **GUARDS)
    assert [(p.name, str(p.start), str(p.end)) for p in result.periods] == [
        ("Christmas", "2028-01-01", "2028-01-06"),   # cut at the first night of the span
        ("Easter", "2028-04-14", "2028-04-17"),
        ("Long weekend", "2028-05-12", "2028-05-15"),
        ("Summer", "2028-07-05", "2028-08-29"),
    ]
    # The Christmas of the example goes on from 2027 into 2028: the year cuts it.
    assert "a note names the nights of it that are not in the file" in PERIODS
    assert "With `--from` and `--to` a span\ncan hold such a period whole." in PERIODS
    assert result.notes == [
        "'Christmas' (2027-12-20..2028-01-06) reaches over the edge of the span "
        "2028-01-01..2028-12-31: its nights 2027-12-20..2027-12-31 are not in this file."]
    whole = periods.reuse(saved, date(2027, 12, 1), date(2028, 11, 30), today=TODAY, **GUARDS)
    assert whole.notes == [] and whole.periods[0].nights == 18
    again = prices.read_price_file(periods.write_csv(result.periods), today=TODAY, **GUARDS)
    assert again.periods == result.periods, "the file is a price file like any other"
    with_raise = periods.reuse(saved, date(2028, 1, 1), date(2028, 12, 31), raise_pct="3",
                               round_to="5", today=TODAY, **GUARDS)
    assert [(p.price, p.weekend_price) for p in with_raise.periods] == [
        (Decimal("185"), Decimal("215")), (Decimal("165"), Decimal("195")),
        (Decimal("155"), None), (Decimal("145"), Decimal("170"))]


def test_the_nights_a_moved_period_leaves_are_given_back_or_named() -> None:
    assert ("Where the same period lies on both sides of them (the same name, prices and "
            "minimum stay), they are nights of that period again, and a note says so.") in PERIODS
    assert "these nights are in no period of the file: a note names them" in PERIODS
    assert "The same note names a 29 February between two periods" in PERIODS

    def row(start: str, end: str, price: str, name: str, moves: str = "date"):
        return prices.PricePeriod(start=date.fromisoformat(start), end=date.fromisoformat(end),
                                  price=Decimal(price), name=name, moves=moves)

    easter = row("2027-03-26", "2027-03-29", "160", "Easter", "easter")
    inside = periods.reuse(
        [row("2027-03-01", "2027-03-25", "120", "Spring"), easter,
         row("2027-03-30", "2027-05-31", "120", "Spring")],
        date(2028, 1, 1), date(2028, 12, 31), today=TODAY, **GUARDS)
    assert [(p.name, str(p.start), str(p.end)) for p in inside.periods] == [
        ("Spring", "2028-03-01", "2028-04-13"), ("Easter", "2028-04-14", "2028-04-17"),
        ("Spring", "2028-04-18", "2028-05-31")]
    assert "are nights of 'Spring' again" in inside.notes[0]
    between = periods.reuse(
        [row("2027-02-01", "2027-02-28", "100", "Winter"),
         row("2027-03-01", "2027-03-25", "110", "Early spring"), easter,
         row("2027-03-30", "2027-05-31", "120", "Spring")],
        date(2028, 1, 1), date(2028, 12, 31), today=TODAY, **GUARDS)
    assert [note for note in between.notes if "in no period" in note] == [
        "5 nights next to periods of this file are in no period now: 2028-02-29 (29 February: "
        "the periods on both sides of it followed each other a year before), "
        "2028-03-26..2028-03-29 (where 'Easter' (2027-03-26..2027-03-29) lay a year before). A "
        "push of this file leaves them as the calendar has them: add a row to the file where a "
        "period price is wanted."]


# ------------------------------------------------------ what a platform says


def test_which_platform_says_its_ordinary_prices() -> None:
    """Hospitable says them itself; for the other platforms the options are needed."""
    assert ("Hospitable\nsays these two prices itself; for Beds24, Hostex and Smoobu give "
            "them with") in PERIODS
    assert "Hospitable says both; for Beds24, Hostex and Smoobu `--price` is needed." in PERIODS
    said = {harness.name: harness.backend().capabilities()
            for harness in (Beds24Harness(), HospitableHarness(), HostexHarness(),
                            SmoobuHarness())}
    assert {name: caps.calendar_defaults for name, caps in said.items()} == {
        "beds24": False, "hospitable": True, "hostex": False, "smoobu": False}
    row = next(line for line in README.splitlines()
               if line.startswith("| Base price and default min stay |"))
    cells = [cell.strip() for cell in row.strip("|").split("|")]
    assert (cells[1], cells[2][:3], cells[3], cells[4]) == ("No", "Yes", "No", "No")


def test_what_the_readme_says_about_rule_sets_is_what_the_adapter_says() -> None:
    assert "**Hospitable's rule-sets.**" in PERIODS
    text = " ".join(PERIODS.split())
    assert "Rule-sets are not part of the public API, so rentalkit can neither list nor " \
           "delete them." in text
    assert "`rentalkit prices periods check` and `rentalkit backend info` say so in one line" \
        in text
    notes = {harness.name: harness.backend().capabilities().notes
             for harness in (Beds24Harness(), HospitableHarness(), SmoobuHarness())}
    assert "can be listed and deleted only there" in notes["hospitable"]["price_rules"]
    assert "price_rules" not in notes["beds24"] and "price_rules" not in notes["smoobu"]


# ------------------------------------------------------------------ the page


def test_the_page_has_the_parts_the_readme_names() -> None:
    last = " ".join(PERIODS.strip().split("\n\n")[-1].split())
    assert last.startswith("The *Prices* page")
    parts = re.findall(r"\*([^*]+)\*", last)
    assert parts == ["Prices", "Saved periods", "Remove from the calendar", "Forget",
                     "Take over periods from a file", "File for another span",
                     "What the calendar holds"]
    page = (TEMPLATES / "prices.html").read_text(encoding="utf-8")
    for part in parts[1:]:
        assert f">{part}<" in page, part
    row = next(line for line in README.splitlines() if line.startswith("| Prices | "))
    assert "the file for another span as a download" in row
