"""The README section "Ledger" is true of the code: what it quotes is a text, a header
or a number the code has."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import typer

from rentalkit import cli
from rentalkit.config import Config
from rentalkit.models import InvoiceKind
from rentalkit.services import ledger
from rentalkit.web import app as web_app
from tests.unit.ledger_harness import TODAY, full, statement, stay

ROOT = Path(__file__).resolve().parents[2]
README = (ROOT / "README.md").read_text(encoding="utf-8")


def section() -> str:
    start = README.index("\n### Ledger\n")
    return README[start:README.index("\n### Cleaning statement\n", start)]


def flat(text: str) -> str:
    return " ".join(text.split())


def test_the_section_stands_between_invoices_and_the_cleaning_statement() -> None:
    assert README.index("\n### Invoices\n") < README.index("\n### Ledger\n") \
        < README.index("\n### Cleaning statement\n")
    assert "(#invoices)" in section() and "(#cleaning-statement)" in section()


def test_every_option_of_the_command_is_shown() -> None:
    command = typer.main.get_command(cli.app).commands["ledger"]
    options = sorted(name for param in command.params for name in param.opts)
    assert options == ["--all-cleaning", "--by", "--from", "--json", "--month", "--no-names",
                       "--out", "--refresh", "--to", "--year"]
    synopsis = section().split("```sh\n")[1].split("```")[0]
    assert synopsis.startswith("rentalkit ledger [")
    for option in options:
        assert option in synopsis, option
    assert "--by arrival|departure" in synopsis and ledger.BY == ("arrival", "departure")


def test_the_header_that_is_shown_is_the_header_of_the_file(store) -> None:
    header = ",".join(ledger.CSV_HEADER)
    assert f"```\n{header}\n```" in section()
    book = ledger.build(store, Config(), ledger.year_period(2026), today=TODAY)
    assert ledger.to_csv(book) == header + "\n"
    assert "(the header is then the same without `guest_name`)" in flat(section())
    assert ledger.csv_header(names=False) == tuple(
        name for name in ledger.CSV_HEADER if name != "guest_name")


def test_every_column_of_the_file_is_described() -> None:
    table = section().split("**What a row holds.**")[1].split("\n\nThe ledger shows")[0]
    described = set(re.findall(r"`([a-z_]+)`", "\n".join(
        row.split("|")[1] for row in table.splitlines() if row.startswith("| `"))))
    assert described == set(ledger.CSV_HEADER)
    kinds = table.split("of the kinds ")[1].split(" (see")[0]
    assert set(re.findall(r"`([a-z_]+)`", kinds)) == {
        InvoiceKind.accommodation.value, InvoiceKind.cleaning.value, InvoiceKind.other.value,
        InvoiceKind.tax.value, InvoiceKind.host_fee.value}


def test_the_remarks_that_are_quoted_are_the_ones_a_row_gets(store) -> None:
    text = flat(section())
    for remark in (ledger.NOT_READ, ledger.WORKED_OUT, ledger.CANCELLED_PAID, ledger.NOT_ENDED,
                   ledger.NOTHING_GIVEN):
        assert f'"{remark}"' in text, remark
    stays = [stay(1, date(2026, 8, 1), date(2026, 8, 5)),
             stay(2, date(2026, 8, 10), date(2026, 8, 12)),
             stay(3, date(2026, 9, 1), date(2026, 9, 3))]
    store.upsert_reservations(stays)
    for booked in stays:
        store.save_invoice(booked, full())
    statement(store, "2026-08", (date(2026, 8, 5), "60.00"))
    remarks = {row.code: row.remarks for row in ledger.build(
        store, Config(), ledger.year_period(2026), today=TODAY).rows}
    assert remarks["HMSYNTH002"] == ("no cleaning on the statement of 2026-08",)
    assert remarks["HMSYNTH003"] == ("cleaning statement of 2026-09 not stored yet",)
    assert '"no cleaning on the statement of 2026-08"' in text
    assert '"cleaning statement of 2026-08 not stored yet"' in text


def test_the_numbers_that_are_named_are_the_ones_of_the_code() -> None:
    text = flat(section())
    assert f"at most {ledger.MAX_REFRESH} stays in one run" in text
    assert "(mode `0600`)" in text
    total = ledger.LedgerTotal(
        label="2026", currency="EUR", stays=14, nights=40, guests=30, rows=14,
        **{name: ledger.Sum(Decimal("1.00"), 12 if name == "payout" else 14)
           for name in ledger.MONEY_COLUMNS})
    assert ledger.coverage(total, ledger.MONEY_COLUMNS) == ["payout: 12 of 14 stays"]
    assert '("payout: 12 of 14 stays")' in text


def test_the_ledger_is_in_the_list_of_features_of_pages_and_of_services() -> None:
    assert "\n- **Ledger**: one row per stay" in README
    pages = README.split("| Page | What you do there |")[1].split("\n\n")[0]
    row = next(found for found in pages.splitlines() if found.startswith("| Ledger |"))
    assert "*Download CSV*" in row and "*Read the money of N stays*" in row
    assert pages.index("| Ledger |") < pages.index("| Cleaning |")
    template = (Path(web_app.__file__).parent / "templates" / "ledger.html").read_text()
    assert ">Download CSV</a>" in template and "Read the money of" in template
    assert "ledger (one row per stay)" in README.split("## Layout")[1]
    assert "`rentalkit ledger --no-names`" in README.split("## Security and privacy")[1]


def test_the_section_says_nothing_about_the_tax_rules_of_a_country() -> None:
    text = section().lower()
    for word in ("vat", "tax office", "tax return", "tax law", "tax rule", "deduct", "fiscal",
                 "income tax", "declare"):
        assert not re.search(rf"\b{word}", text), word
