"""Reading a price file: separators, header names, periods with a weekend price, rows for
one night, and the ranges that are written for them. All values are invented."""

from __future__ import annotations

import csv
import io
import random
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

import pytest

from rentalkit.backends import hospitable
from rentalkit.config import Config, load_config
from rentalkit.errors import ConfigError
from rentalkit.models import PRICE_FILE_FIELDS, PricePeriod, PriceRange
from rentalkit.services import prices
from rentalkit.services.periods import reuse
from rentalkit.services.prices import (
    CsvIssue,
    Night,
    PriceCsvError,
    expand,
    parse_price_csv,
    periods_from_nights,
    read_price_file,
)

TODAY = date(2026, 12, 2)
GUARDS = dict(min_price=Decimal("50"), max_price=Decimal("500"))
D = Decimal


def read(text: str, **options) -> prices.PriceFile:
    return read_price_file(text, **{**GUARDS, **options})


def period(start: str, end: str, price: str, weekend: str | None = None, **more) -> PricePeriod:
    return PricePeriod(start=date.fromisoformat(start), end=date.fromisoformat(end),
                       price=D(price), weekend_price=D(weekend) if weekend else None, **more)


def issues(text: str, **options) -> dict[int, list[str]]:
    with pytest.raises(PriceCsvError) as info:
        read(text, **options)
    found: dict[int, list[str]] = {}
    for issue in info.value.issues:
        found.setdefault(issue.line, []).append(issue.message)
    return found


# ------------------------------------------------------------------ separators


@pytest.mark.parametrize("separator", [",", ";", "\t"])
@pytest.mark.parametrize("line_end", ["\n", "\r\n"])
def test_the_separator_is_taken_from_the_header_line(separator: str, line_end: str) -> None:
    rows = [["start_date", "end_date", "price", "name"],
            ["2027-07-01", "2027-07-31", "150.50", "Summer"],
            ["2027-08-01", "2027-08-31", "170", "Long, hot; summer"]]
    out = io.StringIO()
    csv.writer(out, delimiter=separator, lineterminator=line_end).writerows(rows)
    found = read("﻿" + out.getvalue())
    assert found.periods == [period("2027-07-01", "2027-07-31", "150.50", name="Summer"),
                             period("2027-08-01", "2027-08-31", "170",
                                    name="Long, hot; summer")]


def test_separators_inside_quotes_do_not_count_and_the_comma_wins_a_tie() -> None:
    # Two commas inside the quotes, one semicolon outside: the semicolon it is.
    found = read('start_date;"end_date";"price, per night, about";name\n'
                 '2027-07-01;2027-07-31;150;Summer\n',
                 columns={"price": "price, per night, about"})
    assert found.periods == [period("2027-07-01", "2027-07-31", "150", name="Summer")]
    # One of each: the comma, so this header is one column short of a price file.
    assert "missing header" in issues("start_date,end_date;price\n")[1][0]
    # No separator at all in the header: read as one column.
    assert "missing header" in issues("price\n100\n")[1][0]


def test_only_the_header_line_chooses_the_separator() -> None:
    found = read("start_date,end_date,price,name\n2027-07-01,2027-07-31,150,a;b;c;d;e\n")
    assert found.periods[0].name == "a;b;c;d;e"


# ---------------------------------------------------------------- header names


def test_header_names_are_read_without_regard_to_case_and_blanks() -> None:
    found = read(" From , TO ,Price_Sun_Thu, PRICE_FRI_SAT ,Min_Nights,Period,Moves\n"
                 "2027-03-26,2027-03-29,150,180,3,Easter,EASTER\n")
    assert found.periods == [period("2027-03-26", "2027-03-29", "150", "180", min_stay=3,
                                    name="Easter", moves="easter")]
    assert found.columns == {
        "start_date": "From", "end_date": "TO", "price": "Price_Sun_Thu",
        "weekend_price": "PRICE_FRI_SAT", "min_stay": "Min_Nights", "name": "Period",
        "moves": "Moves"}
    assert found.unused == [] and not found.old_header and found.weekend_periods == 1


@pytest.mark.parametrize(("price", "weekend"), [
    ("price", "weekend_price"), ("price_eur", "weekend_price_eur"),
    ("price_sun_thu", "price_fri_sat"), ("price_sun_thu_eur", "price_fri_sat_usd"),
    ("PRICE_CHF", "Price_Fri_Sat_Chf"),
])
def test_a_currency_at_the_end_of_a_price_header_is_ignored(price: str, weekend: str) -> None:
    found = read(f"start_date,end_date,{price},{weekend}\n2027-07-01,2027-07-31,150,180\n")
    assert found.periods == [period("2027-07-01", "2027-07-31", "150", "180")]
    assert (found.columns["price"], found.columns["weekend_price"]) == (price, weekend)


@pytest.mark.parametrize("header", [
    "current_price", "current_price_eur", "price_per_week", "price_eu", "price_euro",
    "price_e1r", "priceeur", "suggested_price_eur", "kept_per_night_sun_thu_eur",
    "min_stay_eur", "name_eur", "from_eur",
])
def test_other_headers_are_never_taken_for_a_field(header: str) -> None:
    found = read(f"start_date,end_date,price,{header}\n2027-07-01,2027-07-31,150,999\n")
    assert found.unused == [header]
    assert found.periods == [period("2027-07-01", "2027-07-31", "150")]
    assert "missing header" in issues(f"start_date,end_date,{header}\n")[1][0]


@pytest.mark.parametrize("header", [
    "price_min", "price_max", "price_old", "price_new", "price_net", "price_was", "price_avg",
    "weekend_price_old", "price_sun_thu_min", "price_fri_sat_max", "PRICE_OLD",
])
def test_three_letters_that_are_no_currency_do_not_make_a_price(header: str) -> None:
    """`price_min` is the lowest price somebody would take, not the price to write."""
    found = read(f"start_date,end_date,price,min_stay,{header}\n2027-07-01,2027-07-31,150,3,99\n")
    assert found.unused == [header] and "price" in found.columns.values()
    assert found.periods == [period("2027-07-01", "2027-07-31", "150", min_stay=3)]
    said = issues(f"start_date,end_date,{header}\n2027-07-01,2027-07-31,99\n")
    assert list(said) == [1] and "missing header column(s): the price" in said[1][0]


def test_a_file_of_the_first_version_with_a_column_of_its_own_is_read_as_before() -> None:
    found = read("start_date,end_date,price,min_stay,price_old\n2027-07-01,2027-07-31,150,3,140\n")
    assert found.columns == {"start_date": "start_date", "end_date": "end_date",
                             "price": "price", "min_stay": "min_stay"}
    assert found.unused == ["price_old"]
    assert found.periods == [period("2027-07-01", "2027-07-31", "150", min_stay=3)]


def test_every_currency_a_platform_knows_the_decimals_of_is_a_currency_ending() -> None:
    known = hospitable._NO_DECIMALS | hospitable._THREE_DECIMALS | hospitable._FOUR_DECIMALS
    assert known <= prices.CURRENCY_CODES
    assert {"EUR", "USD", "GBP", "CHF", "JPY"} <= prices.CURRENCY_CODES
    assert all(len(code) == 3 and code.isupper() for code in prices.CURRENCY_CODES)
    assert not {"MIN", "MAX", "OLD", "NEW", "NET", "WAS", "AVG"} & prices.CURRENCY_CODES


def test_the_old_header_is_known_as_such() -> None:
    assert read("start_date,end_date,price,min_stay\n2027-07-01,2027-07-31,150,2\n").old_header
    assert read("start_date,end_date,price\n2027-07-01,2027-07-31,150\n").old_header
    for header in ("start_date,end_date,price,note", "from,to,price", "Start_Date,end_date,price",
                   "start_date,end_date,price,name"):
        assert not read(f"{header}\n2027-07-01,2027-07-31,150,x\n").old_header, header


def test_how_a_file_was_read_is_said_in_sentences() -> None:
    plain = read("start_date,end_date,price,min_stay\n2027-07-01,2027-07-31,150,2\n")
    assert prices.describe_reading(plain) == [], "the old header: nothing to say"
    found = read("From;To;Price_Sun_Thu_EUR;price_fri_sat_eur;Period;note;status\n"
                 "2027-07-01;2027-07-31;150;180;Summer;x;y\n"
                 "2027-08-01;2027-08-31;170;170;Summer;x;y\n")
    assert prices.describe_reading(found) == [
        "Read: the first night from 'From', the last night from 'To', the price from "
        "'Price_Sun_Thu_EUR', the weekend price from 'price_fri_sat_eur', the name from "
        "'Period'.",
        "Not used: 'note', 'status'.",
        "2 periods, 1 with a price of its own for the nights of Friday and Saturday.",
    ]
    one = read("from,to,price\n2027-07-01,2027-07-31,150\n")
    assert prices.describe_reading(one) == [
        "Read: the first night from 'from', the last night from 'to', the price from 'price'.",
        "1 period, 0 with a price of its own for the nights of Friday and Saturday.",
    ]
    many = ",".join(f"extra{i}" for i in range(15))
    wide = read(f"from,to,price,{many}\n2027-07-01,2027-07-31,150\n")
    assert prices.describe_reading(wide)[1] == (
        "Not used: " + ", ".join(f"'extra{i}'" for i in range(12)) + " and 3 more.")
    assert prices.describe_reading(wide, limit=1)[1] == "Not used: 'extra0' and 14 more."


# --------------------------------------------------------------- configuration


def test_the_configuration_names_other_headers_and_wins_over_the_built_in_ones() -> None:
    text = "from,to,suggested_price,price,nights\n2027-07-01,2027-07-31,160,150,4\n"
    plain = read(text)
    assert plain.periods == [period("2027-07-01", "2027-07-31", "150")]
    assert plain.unused == ["suggested_price", "nights"]
    chosen = read(text, columns={"price": ["suggested_price", "price"], "min_stay": "nights"})
    assert chosen.periods == [period("2027-07-01", "2027-07-31", "160", min_stay=4)]
    assert chosen.columns == {"start_date": "from", "end_date": "to",
                              "price": "suggested_price", "min_stay": "nights"}
    assert chosen.unused == ["price"], "the configuration chose: no double column"
    # The first name the file has is used; a name it does not have is passed over.
    later = read(text, columns={"price": ["Nightly", " PRICE ", "suggested_price"]})
    assert later.periods[0].price == D("150") and later.columns["price"] == "price"
    # None of the configured names is there: the built-in names still read the file.
    assert read(text, columns={"price": ["nightly"]}).periods == plain.periods


def test_a_configured_name_chooses_between_two_columns_that_stand_for_one_field() -> None:
    text = "from,to,price,price_sun_thu_eur\n2027-07-01,2027-07-31,150,160\n"
    assert issues(text) == {1: [
        "the columns 'price' and 'price_sun_thu_eur' both stand for the price: say which "
        "one to read under [prices.columns] in the configuration (price = \"...\")"]}
    found = read(text, columns={"price": "price_sun_thu_eur"})
    assert found.periods[0].price == D("160") and found.unused == ["price"]


def test_every_double_column_and_what_is_missing_are_said_together() -> None:
    found = issues("from,start_date,price,Price_EUR,min_stay,min_nights\n")
    assert list(found) == [1] and len(found[1]) == 4
    assert "'from' and 'start_date' both stand for the first night" in found[1][0]
    assert "'price' and 'Price_EUR' both stand for the price" in found[1][1]
    assert "'min_stay' and 'min_nights' both stand for the minimum stay" in found[1][2]
    assert found[1][3].startswith("missing header column(s): the last night (end_date or to).")


def test_one_column_cannot_be_two_fields() -> None:
    found = issues("from,to,amount\n", columns={"price": "amount", "weekend_price": "amount"})
    assert found == {1: ["[prices.columns] names the column 'amount' for both price and "
                         "weekend_price: a column is read as one field"]}


def test_prices_columns_in_the_configuration_file(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[prices]\nmin_price = 40\n\n[prices.columns]\n'
                    'price = ["suggested_price", "price"]\nmin_stay = "nights"\n')
    config = load_config(path)
    assert config.prices.columns == {"price": ["suggested_price", "price"],
                                     "min_stay": ["nights"]}
    found = read("date,suggested_price,nights\n2027-07-01,150,3\n",
                 columns=config.prices.columns)
    assert found.periods == [period("2027-07-01", "2027-07-01", "150", min_stay=3)]
    assert Config().prices.columns == {}
    for field in PRICE_FILE_FIELDS:
        path.write_text(f'[prices.columns]\n{field} = "x"\n')
        assert load_config(path).prices.columns == {field: ["x"]}


@pytest.mark.parametrize(("toml", "said"), [
    ('[prices.columns]\ncost = "x"\n', "unknown field(s) cost; a price file has the fields "
                                       "start_date, end_date, date, price"),
    ('[prices.columns]\nprice = 3\n', "price must be a header name or a list of header names"),
    ('[prices.columns]\nprice = []\n', "price must be a header name or a list"),
    ('[prices.columns]\nprice = ["a", ""]\n', "price must be a header name or a list"),
    ('[prices]\ncolumns = "price"\n', "must be a table"),
])
def test_a_wrong_prices_columns_table_is_a_configuration_error(tmp_path, toml, said) -> None:
    path = tmp_path / "config.toml"
    path.write_text(toml)
    with pytest.raises(ConfigError) as refused:
        load_config(path)
    assert "prices.columns" in str(refused.value) and said in str(refused.value)


def test_a_field_the_reader_does_not_know_is_refused_there_too() -> None:
    with pytest.raises(ConfigError, match=r"\[prices.columns\] names cost"):
        read("from,to,price\n", columns={"cost": "x"})


# -------------------------------------------------------------- missing fields


@pytest.mark.parametrize(("header", "missing"), [
    ("to,price", "the first night (start_date or from)"),
    ("start_date,price", "the last night (end_date or to)"),
    ("price,name", "the first and the last night (start_date and end_date, or from and to; "
                   "or date, in a file with one row for each night)"),
    ("from,to,name", "the price (price or price_sun_thu, also with a currency at the end: "
                     "price_eur)"),
    ("date,name", "the price (price or price_sun_thu"),
    ("from,date,price", "the last night (end_date or to)"),
    ("", "the first and the last night"),
])
def test_what_is_missing_is_one_error_that_names_the_headers_that_would_do(
        header: str, missing: str) -> None:
    (message,) = issues(f"{header}\n2027-07-01,2027-07-31,150\n")[1]
    assert message.startswith("missing header column(s): ") and missing in message
    assert "[prices.columns]" in message


def test_everything_missing_is_named_in_one_error() -> None:
    (message,) = issues("name,moves,action\n")[1]
    assert "the first and the last night" in message and "; the price (" in message
    assert "The file has: name, moves, action." in message


# ------------------------------------------------------ the two shapes to read

SHAPE_ONE = """\
from,to,period,price_sun_thu_eur,price_fri_sat_eur,kept_per_night_sun_thu_eur,min_nights,current_price,action
2026-12-20,2027-01-06,Christmas,220,260,187.00,4,90,raise
2027-03-26,2027-03-29,Easter,150,150,127.50,3,95,raise
2027-07-01,2027-08-31,Summer,170.50,,144.93,,480,keep
"""
SHAPE_TWO = """\
date,weekday,suggested_price_eur,min_nights,period,current_price_eur,status,holiday
2027-03-25,Thu,120,2,Easter,60,free,
2027-03-26,Fri,150,2,Easter,60,free,Good Friday
2027-03-27,Sat,150,2,Easter,60,booked,
2027-03-28,Sun,120,2,Easter,60,free,Easter Sunday
2027-03-29,Mon,120,2,Easter,60,free,Easter Monday
2027-04-02,Fri,140,,Long weekend,60,free,
2027-04-03,Sat,140,,Long weekend,60,free,
"""


def test_the_file_with_periods_is_read_with_no_configuration() -> None:
    found = read(SHAPE_ONE, today=TODAY)
    assert found.periods == [
        period("2026-12-20", "2027-01-06", "220", "260", min_stay=4, name="Christmas"),
        period("2027-03-26", "2027-03-29", "150", min_stay=3, name="Easter"),
        period("2027-07-01", "2027-08-31", "170.50", name="Summer"),
    ]
    assert found.columns == {
        "start_date": "from", "end_date": "to", "price": "price_sun_thu_eur",
        "weekend_price": "price_fri_sat_eur", "min_stay": "min_nights", "name": "period"}
    assert found.unused == ["kept_per_night_sun_thu_eur", "current_price", "action"]
    assert found.weekend_periods == 1, "a weekend price equal to the price is none"
    # `current_price` is never the price: 90 and 95 would be inside the guard rails,
    # and 480 too.
    assert all(p.price not in (D("90"), D("95"), D("480")) for p in found.periods)


def test_the_file_with_one_row_for_each_night_needs_the_configuration() -> None:
    (message,) = issues(SHAPE_TWO)[1]
    assert message == (
        "missing header column(s): the price (price or price_sun_thu, also with a currency "
        "at the end: price_eur). The file has: date, weekday, suggested_price_eur, "
        "min_nights, period, current_price_eur, status, holiday. A column under another "
        "name is named under [prices.columns] in the configuration, for example "
        "price = \"nightly_rate\"")
    found = read(SHAPE_TWO, columns={"price": "suggested_price_eur"})
    assert found.periods == [
        period("2027-03-25", "2027-03-29", "120", "150", min_stay=2, name="Easter"),
        period("2027-04-02", "2027-04-03", "140", name="Long weekend"),
    ]
    assert found.columns == {"date": "date", "price": "suggested_price_eur",
                             "min_stay": "min_nights", "name": "period"}
    assert found.unused == ["weekday", "current_price_eur", "status", "holiday"]


# ------------------------------------------------------------ rows for one night


def nights(first: str, prices_: str, **more) -> list[Night]:
    start = date.fromisoformat(first)
    return [Night(start + timedelta(days=i), D(p), **more)
            for i, p in enumerate(prices_.split())]


def test_nights_with_one_price_for_the_week_and_one_for_the_weekend_are_one_period() -> None:
    # 2027-07-01 is a Thursday: Thu, Fri, Sat, Sun, Mon.
    assert periods_from_nights(nights("2027-07-01", "100 130 130 100 100")) == [
        period("2027-07-01", "2027-07-05", "100", "130")]
    # The same price on every night: no weekend price.
    assert periods_from_nights(nights("2027-07-01", "100 100 100 100")) == [
        period("2027-07-01", "2027-07-04", "100")]
    # Only Friday and Saturday: just the price.
    assert periods_from_nights(nights("2027-07-02", "130 130")) == [
        period("2027-07-02", "2027-07-03", "130")]
    # Only nights from Sunday to Thursday.
    assert periods_from_nights(nights("2027-07-04", "100 100 100 100 100")) == [
        period("2027-07-04", "2027-07-08", "100")]
    # One night.
    assert periods_from_nights(nights("2027-07-03", "130")) == [
        period("2027-07-03", "2027-07-03", "130")]
    assert periods_from_nights([]) == []


def test_a_group_with_more_prices_is_split_where_one_of_the_two_prices_changes() -> None:
    # Thu 100, Fri 130, Sat 140, Sun 100, Mon 100: two prices on the weekend nights.
    assert periods_from_nights(nights("2027-07-01", "100 130 140 100 100", name="Summer")) == [
        period("2027-07-01", "2027-07-02", "100", "130", name="Summer"),
        period("2027-07-03", "2027-07-05", "100", "140", name="Summer"),
    ]
    # Sun 100, Mon 110, Tue 110, ... Fri 130: two prices from Sunday to Thursday.
    assert periods_from_nights(nights("2027-07-04", "100 110 110 110 110 130")) == [
        period("2027-07-04", "2027-07-04", "100"),
        period("2027-07-05", "2027-07-09", "110", "130"),
    ]
    # Two seasons that follow each other: July 150 and 180, August 170 and 200. Saturday
    # 31 July is the last night of the first.
    seasons = nights("2027-07-26", "150 150 150 150 180 180 170 170 170 170 170 200 200 170")
    assert periods_from_nights(seasons) == [
        period("2027-07-26", "2027-07-31", "150", "180"),
        period("2027-08-01", "2027-08-08", "170", "200")]
    # A price of its own on every night: every night is a period.
    assert len(periods_from_nights(nights("2027-07-05", "100 101 102 103"))) == 4


def summer_with_a_holiday() -> str:
    """A file with one row for each night: 150 from Sunday to Thursday, 180 on Friday
    and Saturday, and Sunday 15 August at 200."""
    lines = ["date,weekday,suggested_price_eur,min_nights,period,current_price_eur,status,"
             "holiday"]
    for offset in range(62):
        day = date(2027, 7, 1) + timedelta(days=offset)
        price = "200" if day == date(2027, 8, 15) else "180" if day.weekday() in (4, 5) else "150"
        lines.append(f"{day},{day:%a},{price},3,Summer,90,free,"
                     f"{'yes' if price == '200' else ''}")
    return "\n".join(lines) + "\n"


def test_one_night_with_a_price_of_its_own_leaves_the_weekend_price_to_the_others() -> None:
    found = read(summer_with_a_holiday(), columns={"price": "suggested_price_eur"})
    assert found.periods == [
        period("2027-07-01", "2027-08-14", "150", "180", min_stay=3, name="Summer"),
        period("2027-08-15", "2027-08-15", "200", min_stay=3, name="Summer"),
        period("2027-08-16", "2027-08-31", "150", "180", min_stay=3, name="Summer"),
    ]
    assert found.weekend_periods == 2
    # So the year after, moved with their dates, Friday and Saturday still cost 180.
    again = reuse(found.periods, date(2028, 1, 1), date(2028, 12, 31), today=TODAY, **GUARDS)
    dear = {day.weekday() for r in expand(again.periods) if r.price == D("180")
            for day in (r.start + timedelta(days=i) for i in range((r.end - r.start).days + 1))}
    assert dear == {4, 5}


def test_every_night_keeps_its_price_however_the_nights_are_put_together() -> None:
    rng = random.Random(20261203)
    for _ in range(300):
        start = date(2027, 1, 1) + timedelta(days=rng.randrange(400))
        # A week price and a weekend price that change now and then, and odd nights.
        week, weekend = rng.choice((100, 110)), rng.choice((100, 130, 140))
        given: dict[date, tuple[Decimal, int | None]] = {}
        for offset in range(rng.randrange(1, 60)):
            day = start + timedelta(days=offset)
            if rng.random() < 0.08:
                week, weekend = rng.choice((100, 110, 120)), rng.choice((120, 130, 140))
            if rng.random() < 0.1:
                continue  # a night without a row
            price = weekend if day.weekday() in (4, 5) else week
            if rng.random() < 0.05:
                price = 99
            given[day] = (D(price), rng.choice((None, 2, 2, 2, 3)))
        found = periods_from_nights(Night(day, price, stay) for day, (price, stay)
                                    in rng.sample(sorted(given.items()), len(given)))
        written = {r.start + timedelta(days=i): (r.price, r.min_stay) for r in expand(found)
                   for i in range((r.end - r.start).days + 1)}
        assert written == given
        assert all(one.end < other.start for one, other in zip(found, found[1:], strict=False))


def test_nights_that_are_not_consecutive_or_differ_never_share_a_period() -> None:
    gap = nights("2027-07-05", "100 100") + nights("2027-07-08", "100 100")
    assert periods_from_nights(reversed(gap)) == [
        period("2027-07-05", "2027-07-06", "100"), period("2027-07-08", "2027-07-09", "100")]
    mixed = (nights("2027-07-05", "100", name="Summer") + nights("2027-07-06", "100", name="")
             + nights("2027-07-07", "100", min_stay=3) + nights("2027-07-08", "100", min_stay=4)
             + nights("2027-07-09", "100", min_stay=4, moves="weekday")
             + nights("2027-07-10", "100", min_stay=4, moves="weekday", name=" SUMMER ")
             + nights("2027-07-11", "100", min_stay=4, moves="weekday", name="summer"))
    found = periods_from_nights(mixed)
    assert [(p.start.day, p.end.day, p.name, p.min_stay, p.moves) for p in found] == [
        (5, 5, "Summer", None, "date"), (6, 6, "", None, "date"), (7, 7, "", 3, "date"),
        (8, 8, "", 4, "date"), (9, 9, "", 4, "weekday"), (10, 11, " SUMMER ", 4, "weekday")]


def test_a_file_with_one_row_for_each_night() -> None:
    text = ("Date;Price;weekend_price;name\n"
            "2027-07-03;100;130;Summer\n"   # Saturday: the weekend price of the row
            "2027-07-01;100;130;Summer\n"   # Thursday
            "2027-07-02;100;130;Summer\n"   # Friday
            "2027-07-04;100;;Summer\n"
            "\n"
            "2027-07-09;100;;\n"            # a Friday without a weekend price: the price
            "2027-07-10;100;100;\n")
    found = read(text)
    assert found.periods == [period("2027-07-01", "2027-07-04", "100", "130", name="Summer"),
                             period("2027-07-09", "2027-07-10", "100")]
    assert found.columns == {"date": "Date", "price": "Price", "weekend_price": "weekend_price",
                             "name": "name"}


def test_the_date_column_is_for_files_without_a_first_and_a_last_night() -> None:
    found = read("date,from,to,price\n2026-01-01,2027-07-01,2027-07-31,150\n")
    assert found.periods == [period("2027-07-01", "2027-07-31", "150")]
    assert found.unused == ["date"] and "date" not in found.columns


def test_problems_in_rows_for_one_night_carry_their_lines() -> None:
    found = issues("date,price,min_stay\n"
                   "2027-07-01,100,2\n"
                   "2027-7-02,100,2\n"
                   "2026-12-01,100,2\n"
                   "2027-07-01,120,2\n"
                   "2027-07-03,20,2\n", today=TODAY)
    assert found == {
        3: ["date '2027-7-02' is not a YYYY-MM-DD date"],
        4: ["date 2026-12-01 is in the past (today is 2026-12-02)"],
        5: ["the night 2027-07-01 is on line 2 as well"],
        6: ["price 20 is outside the guard rails 50..500"],
    }


# ---------------------------------------------------------------------- checks


def test_every_check_is_reported_with_its_line_and_the_header_of_its_column() -> None:
    long_name = "x" * 81
    text = f"""from;to;price_sun_thu_eur;price_fri_sat_eur;min_nights;period;moves
2027-13-01;2027-01-06;180;;4;;
2027-02-10;2027-02-01;120;;2;;
2026-11-01;2026-12-10;150;;3;;
2027-03-01;2027-03-05;150,5;;2;;
2027-04-01;2027-04-05;20;;2;;
2027-05-01;2027-05-05;120;;45;;
2027-06-01;2027-06-10;120;;x;;
2027-07-01;2027-07-10;120;;2;;
2027-07-10;2027-07-20;130;;2;;
2027-08-01;2027-08-05;120;600;;;
2027-08-06;2027-08-10;120;1e;;;
2027-08-11;2027-08-15;120;;;;yearly
2027-08-16;2027-08-20;120;;;{long_name};
2027-08-21;2027-08-25;120;;;"Two
lines";
2027-08-26;2027-W35-7;inf;;0;;
20270901;2027-09-05;120;;;;
"""
    found = issues(text, today=TODAY)
    assert found == {
        2: ["from '2027-13-01' is not a YYYY-MM-DD date"],
        3: ["from 2027-02-10 is after to 2027-02-01"],
        4: ["from 2026-11-01 is in the past (today is 2026-12-02)"],
        5: ["price_sun_thu_eur '150,5' is not a number (use a decimal point)"],
        6: ["price_sun_thu_eur 20 is outside the guard rails 50..500"],
        7: ["min_nights 45 is outside 1..30"],
        8: ["min_nights 'x' is not a whole number"],
        10: ["overlaps the range on line 9"],
        11: ["price_fri_sat_eur 600 is outside the guard rails 50..500"],
        12: ["price_fri_sat_eur '1e' is not a number (use a decimal point)"],
        13: ["moves 'yearly' is not one of date, easter, weekday (or empty, for date)"],
        14: [f"period {'x' * 20!r} is longer than 80 characters"],
        16: ["period 'Two\\nlines' holds a control character (a tab or a line break, say)"],
        17: ["to '2027-W35-7' is not a YYYY-MM-DD date",
             "price_sun_thu_eur 'inf' is not a number (use a decimal point)",
             "min_nights 0 is outside 1..30"],
        18: ["from '20270901' is not a YYYY-MM-DD date"],
    }


def test_the_past_is_a_problem_only_when_the_caller_asks() -> None:
    text = "from,to,price\n2026-12-01,2026-12-31,100\n"
    assert read(text).periods == [period("2026-12-01", "2026-12-31", "100")]
    assert read(text, today=date(2026, 12, 1)).periods[0].start == date(2026, 12, 1)
    assert issues(text, today=TODAY) == {
        2: ["from 2026-12-01 is in the past (today is 2026-12-02)"]}


def test_a_name_is_stored_as_written_and_may_be_80_characters_long() -> None:
    name = "Ünïcode ‘Summer’ – 2027 " + "x" * 56
    assert len(name) == 80
    found = read(f"from,to,price,name\n2027-07-01,2027-07-31,150,  {name}  \n")
    assert found.periods[0].name == name


def test_the_guard_rails_hold_for_both_prices_at_their_edges() -> None:
    found = read("from,to,price,weekend_price\n2027-07-01,2027-07-31,50,500\n")
    assert found.periods == [period("2027-07-01", "2027-07-31", "50", "500")]
    assert issues("from,to,price,weekend_price\n2027-07-01,2027-07-31,49.99,500.01\n") == {
        2: ["price 49.99 is outside the guard rails 50..500",
            "weekend_price 500.01 is outside the guard rails 50..500"]}


def test_an_empty_file_and_one_without_rows() -> None:
    assert "missing header" in issues("")[1][0]
    assert issues("from,to,price\n\n , ,\n") == {1: ["the file has no price rows"]}


def test_text_that_is_not_csv_is_a_problem_with_its_line_not_a_crash() -> None:
    found = issues("from,to,price\n2027-07-01,2027-07-31,100\r2027-08-01,2027-08-31,100\n")
    assert list(found) == [2] and "cannot be read as CSV" in found[2][0]


# ---------------------------------------------------------------------- expand


def test_expand_gives_the_weekend_price_to_the_nights_of_friday_and_saturday() -> None:
    # 2027-07-01 is a Thursday.
    (thu, weekend, week, next_weekend) = expand(
        [period("2027-07-01", "2027-07-10", "100", "130", min_stay=3)])
    assert thu == PriceRange(start=date(2027, 7, 1), end=date(2027, 7, 1), price=D("100"),
                             min_stay=3)
    assert (weekend.start, weekend.end, weekend.price) == (
        date(2027, 7, 2), date(2027, 7, 3), D("130")), "Friday and Saturday"
    assert (week.start, week.end, week.price) == (date(2027, 7, 4), date(2027, 7, 8), D("100")), \
        "Sunday to Thursday"
    assert (next_weekend.start, next_weekend.end, next_weekend.price, next_weekend.min_stay) == (
        date(2027, 7, 9), date(2027, 7, 10), D("130"), 3), "the last night is included"
    for r in (thu, weekend, week, next_weekend):
        for offset in range((r.end - r.start).days + 1):
            day = r.start + timedelta(days=offset)
            assert (r.price == D("130")) == (day.strftime("%a") in ("Fri", "Sat")), day


def test_expand_without_a_weekend_price_is_the_period_itself() -> None:
    assert expand([period("2026-12-20", "2027-01-06", "180", min_stay=4)]) == [
        PriceRange(start=date(2026, 12, 20), end=date(2027, 1, 6), price=D("180"), min_stay=4)]
    assert expand([]) == []


def test_expand_joins_neighbours_with_the_same_price_and_minimum_stay() -> None:
    found = expand([
        period("2027-07-12", "2027-07-15", "100", name="Summer"),   # Mon..Thu
        period("2027-07-05", "2027-07-11", "100", "130"),           # Mon..Sun, given second
        period("2027-07-16", "2027-07-18", "100", min_stay=2),      # another minimum stay
        period("2027-07-20", "2027-07-22", "100", min_stay=2),      # after a gap
        period("2027-07-23", "2027-07-24", "100.00", min_stay=2),   # the same amount
    ])
    assert [(r.start.day, r.end.day, str(r.price), r.min_stay) for r in found] == [
        (5, 8, "100", None), (9, 10, "130", None), (11, 15, "100", None),
        (16, 18, "100", 2), (20, 24, "100", 2)]


def test_expand_across_the_turn_of_the_year() -> None:
    # 2026-12-31 is a Thursday, 2027-01-01 a Friday.
    found = expand([period("2026-12-30", "2027-01-03", "200", "250")])
    assert [(r.start.isoformat(), r.end.isoformat(), str(r.price)) for r in found] == [
        ("2026-12-30", "2026-12-31", "200"), ("2027-01-01", "2027-01-02", "250"),
        ("2027-01-03", "2027-01-03", "200")]


def test_a_file_that_ends_on_the_last_day_there_is_can_be_read_and_expanded() -> None:
    """9999-12-31 is what some write for "from now on": the platform says how far its
    calendar goes, and the reading must get that far."""
    found = read("start_date,end_date,price,weekend_price\n9999-12-20,9999-12-31,150,180\n")
    # 9999-12-31 is a Friday.
    assert [(r.start.isoformat(), r.end.isoformat(), str(r.price))
            for r in expand(found.periods)] == [
        ("9999-12-20", "9999-12-23", "150"), ("9999-12-24", "9999-12-25", "180"),
        ("9999-12-26", "9999-12-30", "150"), ("9999-12-31", "9999-12-31", "180")]
    by_night = read("date,price\n9999-12-30,150\n9999-12-31,150\n")
    assert [(str(p.start), str(p.end)) for p in by_night.periods] == [
        ("9999-12-30", "9999-12-31")]


def test_the_old_function_gives_the_ranges_of_each_period() -> None:
    text = ("from,to,price,weekend_price,min_stay,name\n"
            "2027-07-05,2027-07-11,100,130,2,Summer\n"
            "2027-07-12,2027-07-15,100,,2,Summer\n")
    found = parse_price_csv(text, today=TODAY, **GUARDS)
    assert [(r.start.day, r.end.day, str(r.price), r.min_stay) for r in found] == [
        (5, 8, "100", 2), (9, 10, "130", 2), (11, 11, "100", 2), (12, 15, "100", 2)]
    assert found != expand(read(text).periods), "row by row: 11 and 12..15 are not joined"


# ------------------------------------------------- the old header, as it was read


def old_parse_price_csv(text: str, *, today: date, min_price: Decimal, max_price: Decimal):
    """The reader as it was before periods, kept here to compare with: for a file with
    the old header, `parse_price_csv` must give what this gives."""
    text = text.lstrip("﻿")
    reader = csv.DictReader(io.StringIO(text))
    header = [(name or "").strip() for name in (reader.fieldnames or [])]
    missing = [column for column in ("start_date", "end_date", "price") if column not in header]
    if missing:
        raise PriceCsvError([CsvIssue(1, f"missing header column(s): {', '.join(missing)}")])
    reader.fieldnames = header

    def a_date(value: str, column: str, line: int) -> date | None:
        try:
            if len(value) != 10:
                raise ValueError
            return date.fromisoformat(value)
        except ValueError:
            found.append(CsvIssue(line, f"{column} {value!r} is not a YYYY-MM-DD date"))
            return None

    found: list[CsvIssue] = []
    parsed: list[tuple[int, PriceRange]] = []
    for row in reader:
        line = reader.line_num
        values = {k: (v or "").strip() for k, v in row.items() if isinstance(k, str)}
        if not any(values.values()):
            continue
        before = len(found)
        start = a_date(values.get("start_date", ""), "start_date", line)
        end = a_date(values.get("end_date", ""), "end_date", line)
        if start and end and start > end:
            found.append(CsvIssue(line, f"start_date {start} is after end_date {end}"))
        if start and start < today:
            found.append(CsvIssue(line, f"start_date {start} is in the past (today is {today})"))
        price = None
        try:
            price = Decimal(values.get("price", ""))
            if not price.is_finite():
                raise InvalidOperation
            if not min_price <= price <= max_price:
                found.append(CsvIssue(
                    line, f"price {price} is outside the guard rails {min_price}..{max_price}"))
                price = None
        except InvalidOperation:
            found.append(CsvIssue(
                line, f"price {values.get('price', '')!r} is not a number (use a decimal point)"))
            price = None
        min_stay = None
        if values.get("min_stay", ""):
            try:
                min_stay = int(values["min_stay"])
                if not 1 <= min_stay <= 30:
                    found.append(CsvIssue(line, f"min_stay {min_stay} is outside 1..30"))
                    min_stay = None
            except ValueError:
                found.append(CsvIssue(
                    line, f"min_stay {values['min_stay']!r} is not a whole number"))
        if len(found) == before and start and end and price is not None:
            parsed.append((line, PriceRange(start=start, end=end, price=price, min_stay=min_stay)))
    parsed.sort(key=lambda item: item[1].start)
    for (prev_line, _prev), (line, current) in zip(parsed, parsed[1:], strict=False):
        if current.start <= _prev.end:
            found.append(CsvIssue(line, f"overlaps the range on line {prev_line}"))
    if not parsed and not found:
        found.append(CsvIssue(1, "the file has no price rows"))
    if found:
        raise PriceCsvError(sorted(found, key=lambda i: i.line))
    return [item[1] for item in parsed]


def outcome(parse, text: str):
    try:
        return parse(text, today=TODAY, **GUARDS)
    except PriceCsvError as exc:
        return str(exc)


DATES = ["2026-12-01", "2026-12-02", "2026-12-20", "2027-01-06", "2027-01-07", "2027-01-31",
         "2027-02-01", "2027-02-28", "2027-03-15", "2027-03-16", "2028-02-29", "2027-02-29",
         "2027-1-07", "07/01/2027", "", " 2027-05-01 ", "2027-05-10", "2027-05-11"]
PRICES = ["180", "120", "150.50", "49.99", "50", "500", "500.01", "150,5", "", "abc", " 99 ",
          "1e2", "-100", "0", "100.000", "NaN", "Infinity", "1_00"]
STAYS = ["", "", "", "1", "2", "4", "30", "31", "0", "x", "2.5", " 3 ", "-1"]


def test_a_file_with_the_old_header_is_read_exactly_as_it_was() -> None:
    """Six hundred files made of good and bad cells, lines that are empty or too short
    or too long, and both line ends: the same ranges, or the same problems word for
    word."""
    rng = random.Random(20261203)
    for _ in range(600):
        with_stay = rng.random() < 0.7
        header = "start_date,end_date,price" + (",min_stay" if with_stay else "")
        if rng.random() < 0.1:
            header = " start_date , end_date,price " + (", min_stay" if with_stay else "")
        lines = [("﻿" if rng.random() < 0.2 else "") + header]
        day = date(2026, 12, 2) + timedelta(days=rng.randrange(0, 20))
        for _row in range(rng.randrange(0, 7)):
            kind = rng.random()
            if kind < 0.08:
                lines.append(rng.choice(["", ",,", " , , , ", ",,,,extra"]))
                continue
            if kind < 0.55:
                # A good row; now and then it starts before the one above it ends.
                start = day + timedelta(days=rng.randrange(-3, 6))
                end = start + timedelta(days=rng.randrange(0, 12))
                day = end + timedelta(days=rng.randrange(0, 3))
                cells = [start.isoformat(), end.isoformat(), rng.choice(PRICES[:3]),
                         rng.choice(STAYS[:7])]
            else:
                cells = [rng.choice(DATES), rng.choice(DATES), rng.choice(PRICES),
                         rng.choice(STAYS)]
            if not with_stay:
                cells = cells[:3]
            if rng.random() < 0.1:
                cells = cells[:rng.randrange(1, len(cells))]
            elif rng.random() < 0.1:
                cells.append("more")
            if rng.random() < 0.1:
                cells[-1] = f'"{cells[-1]}"'
            lines.append(",".join(cells))
        if rng.random() < 0.3:
            rows = lines[1:]
            rng.shuffle(rows)
            lines[1:] = rows
        text = rng.choice(["\n", "\r\n"]).join(lines) + rng.choice(["", "\n"])
        assert outcome(parse_price_csv, text) == outcome(old_parse_price_csv, text), text


@pytest.mark.parametrize("text", [
    "start_date,end_date,price,min_stay\n2026-12-20,2027-01-06,180,4\n"
    "2027-01-07,2027-01-31,180,4\n",                       # equal neighbours stay two ranges
    "start_date,end_date,price\n2027-05-01,2027-05-10,100\n2027-01-01,2027-01-10,100\n",
    "start_date,end_date,price,min_stay,note\n2027-01-07,2027-01-31,120,2,a note\n,,,,x\n",
    'start_date,end_date,price\n"2027-01-07","2027-01-31","1,5"\n',
    "start_date,end_date,price\n2027-01-07,2027-01-31,120\n2027-01-01,2027-03-01,100\n"
    "2027-02-01,2027-02-05,100\n2027-02-03,2027-02-04,100\n",   # which overlaps are named
    "start_date,end_date,price\n",
    "start_date,end_date,price",
])
def test_old_files_of_particular_shapes_are_read_as_they_were(text: str) -> None:
    assert outcome(parse_price_csv, text) == outcome(old_parse_price_csv, text)
