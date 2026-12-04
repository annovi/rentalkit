"""The page Ledger: the year and the month, the tables with their totals, the download
and the button that reads the money of the stays. All data here is synthetic."""

from __future__ import annotations

import csv
import html
import io
import re
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rentalkit.config import Config
from rentalkit.errors import AuthError
from rentalkit.models import ReservationStatus
from rentalkit.services import ledger
from rentalkit.web import app as web_app
from tests.unit.exports_harness import Browser, browser
from tests.unit.ledger_harness import TODAY, ListingBackend, full, line, statement, stay

WEB = Path(web_app.__file__).resolve().parent
HOSTILE = '<script>alert("x")</script>'


@pytest.fixture
def owner(tmp_path, monkeypatch) -> Browser:
    """A logged-in browser over four stays of 2026 and one of 2027. The money of the
    first and of the stay of 2027 is stored, and so is the statement of August."""
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    stays = [
        stay(1, date(2026, 8, 1), date(2026, 8, 5), name=HOSTILE),
        stay(2, date(2026, 8, 10), date(2026, 8, 12)),
        stay(3, date(2026, 8, 30), date(2026, 9, 2)),
        stay(4, date(2026, 10, 1), date(2026, 10, 4), status=ReservationStatus.cancelled),
        stay(5, date(2027, 1, 2), date(2027, 1, 5)),
    ]
    found = browser(tmp_path, monkeypatch, stays)
    found.state.backend = ListingBackend()
    store = found.state.open_store()
    store.save_invoice(stays[0], full())
    store.save_invoice(stays[4], full("900.00"))
    statement(store, "2026-08", (date(2026, 8, 5), "60.00"), (date(2026, 8, 12), "45.00"))
    store.close()
    return found


def shown(response) -> str:
    """The page as a reader sees it: tags taken out, entities resolved, one line."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", response.text)).split())


def audit(owner: Browser, action: str) -> list[dict]:
    store = owner.state.open_store()
    try:
        return [record["detail"] for record in store.audit_actions(action)]
    finally:
        store.close()


def test_the_pages_of_the_ledger_need_a_login(owner) -> None:
    visitor = TestClient(owner.client.app, follow_redirects=False)
    for path in ("/ledger", "/ledger?year=2026", "/ledger.csv", "/ledger.csv?month=2026-08"):
        response = visitor.get(path)
        assert response.status_code == 303 and response.headers["location"] == "/login", path
    token = re.search(r'name="csrf" value="([^"]+)"', visitor.get("/login").text).group(1)
    response = visitor.post("/ledger/refresh", data={"csrf": token, "year": "2026"})
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert owner.state.backend.asked == [] and audit(owner, ledger.EXPORT_ACTION) == []


def test_the_link_stands_after_invoices_and_is_marked_on_its_page(owner) -> None:
    page = owner.client.get("/").text
    assert page.index('href="/invoices"') < page.index('href="/ledger"') \
        < page.index('href="/cleaning"')
    assert '<a href="/ledger">Ledger</a>' in page
    marked = '<a href="/ledger" class="on" aria-current="page">Ledger</a>'
    assert marked in owner.client.get("/ledger").text


def test_the_page_shows_the_current_year_with_tiles_tables_and_totals(owner) -> None:
    response = owner.client.get("/ledger")
    assert response.status_code == 200
    page, text = response.text, shown(response)
    assert "Ledger · 2026, by arrival" in text
    # The years that have stays, the one shown marked.
    assert '<a href="/ledger?year=2026&amp;by=arrival"><strong>2026</strong></a>' in page
    assert '<a href="/ledger?year=2027&amp;by=arrival">2027</a>' in page
    tiles = [" ".join(re.sub(r"<[^>]+>", " ", tile).split())
             for tile in re.findall(r'<div class="tile">(.*?)</div></div>', page, re.S)]
    assert tiles == ["3 stays", "9 nights", "601.40 payout, EUR · 1 of 3 stays",
                     "105.00 cleaning cost, EUR · 2 of 3 stays",
                     "541.40 left, EUR · 1 of 3 stays"]
    assert page.count('<div class="panel scroll">') == 1 and "<h2>2026-08</h2>" in page
    assert '<a href="/guests/HMSYNTH001">HMSYNTH001</a>' in page
    rows = re.findall(r'<tr class="([a-z]*)">(.*?)</tr>', page, re.S)
    assert [kind for kind, _ in rows] == ["", "dim", "dim", "total"]
    first = [" ".join(html.unescape(re.sub(r"<[^>]+>", " ", cell)).split())
             for cell in re.findall(r"<td[^>]*>(.*?)</td>",
                                    re.sub(r"<details.*?</details>", "", rows[0][1], flags=re.S), re.S)]
    assert first == ["HMSYNTH001", "2026-08-01", "2026-08-05", "4", HOSTILE, "0 / 2", "0",
                     "601.40", "60.00", "541.40", ""]
    unread = [" ".join(re.sub(r"<[^>]+>", " ", cell).split())
              for cell in re.findall(r"<td[^>]*>(.*?)</td>", rows[1][1], re.S)]
    assert unread[-4:] == ["—", "45.00", "—", "money not read yet"]
    total = [" ".join(re.sub(r"<[^>]+>", " ", cell).split())
             for cell in re.findall(r"<td[^>]*>(.*?)</td>", rows[3][1], re.S)]
    assert total == ["total, EUR", "3 stay(s)", "9", "", "6", "", "601.40", "105.00", "541.40",
                     "payout: 1 of 3 stays; cleaning cost: 2 of 3 stays; left: 1 of 3 stays"]
    # Numbers stand to the right.
    assert rows[0][1].count('class="num"') == 6 and rows[3][1].count('class="num"') == 5
    assert "2 stay(s) have no money lines stored" in text
    assert "No cleaning statement is stored for 2026-09" in text
    assert "HMSYNTH004" not in page and "HMSYNTH005" not in page


def test_ledger_shows_calculation_from_airbnb_earnings(owner, tmp_path):
    statement = tmp_path / "airbnb.csv"
    statement.write_text(
        "Type,Confirmation Code,Currency,Amount,Paid out,Reference code\n"
        "Payout,,EUR,,550.00,batch-one\n"
        "Reservation,HMSYNTH001,EUR,620.00,,\n"
        "Pass Through Tot,HMSYNTH001,EUR,10.00,,\n"
        "Tax Withholding for Italy Income,HMSYNTH001,EUR,-80.00,,\n",
        encoding="utf-8",
    )
    owner.state.config.airbnb_earnings_csv = statement

    page = owner.client.get("/ledger?month=2026-08")
    assert page.status_code == 200
    assert '<details class="payout-calculation">' in page.text
    assert "Airbnb paid earnings EUR Reservation 620.00 Pass Through Tot 10.00 " \
           "Tax Withholding for Italy Income -80.00 Payout 550.00 " \
           "Channel manager amount 601.40 Difference -51.40" in shown(page)


def test_a_name_is_shown_as_text(owner) -> None:
    page = owner.client.get("/ledger").text
    assert HOSTILE not in page and "<script" not in page
    assert "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;" in page


def test_one_month_and_by_departure(owner) -> None:
    august = owner.client.get("/ledger?year=2026&month=2026-08&by=arrival")
    assert "Ledger · 2026-08, by arrival" in shown(august)
    assert 'name="month" value="2026-08"' in august.text
    assert '<a href="/ledger.csv?month=2026-08&amp;by=arrival">Download CSV</a>' in august.text
    september = owner.client.get("/ledger?month=2026-09")
    assert ("No confirmed stay arrives in 2026-09: the ledger of that period is empty."
            in shown(september))
    assert "<table>" not in september.text
    departing = owner.client.get("/ledger?month=2026-09&by=departure")
    assert "HMSYNTH003" in departing.text and "<h2>2026-09</h2>" in departing.text
    assert '<option value="departure" selected>' in departing.text
    assert '<a href="/ledger?year=2026&amp;by=departure"><strong>2026</strong></a>' \
        in departing.text
    # An empty month in the form is the whole year again.
    assert "Ledger · 2026, by arrival" in shown(owner.client.get("/ledger?year=2026&month="))
    assert "Ledger · 2027, by arrival" in shown(owner.client.get("/ledger?year=2027"))


@pytest.mark.parametrize("query, said", [
    ("by=booking", "by is arrival or departure"),
    ("month=2026-13", "is not a month written as YYYY-MM"),
    ("year=12026", "is not a year"),
])
def test_a_period_that_is_none_is_an_error_page_and_no_file(owner, query, said) -> None:
    for path in ("/ledger", "/ledger.csv"):
        response = owner.client.get(f"{path}?{query}")
        assert response.status_code == 400 and said in shown(response), path
    assert audit(owner, ledger.EXPORT_ACTION) == []


def test_the_download_is_the_csv_of_the_same_period_and_is_not_kept(owner) -> None:
    page = owner.client.get("/ledger?year=2026").text
    assert '<a href="/ledger.csv?year=2026&amp;by=arrival">Download CSV</a>' in page
    response = owner.client.get("/ledger.csv?year=2026&by=arrival")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"] == 'attachment; filename="ledger-2026.csv"'
    assert response.headers["cache-control"] == "no-store"
    text = response.text
    assert text.splitlines()[0] == ",".join(ledger.CSV_HEADER)
    rows = list(csv.DictReader(io.StringIO(text)))
    assert [row["code"] for row in rows] == ["HMSYNTH001", "HMSYNTH002", "HMSYNTH003"]
    assert rows[0]["guest_name"] == HOSTILE and rows[0]["payout"] == "601.40"
    assert (rows[1]["payout"], rows[1]["cleaning_cost"], rows[1]["left"]) == ("", "45.00", "")
    store = owner.state.open_store()
    try:
        assert text == ledger.to_csv(ledger.build(
            store, owner.state.config, ledger.year_period(2026), backend=owner.state.backend))
    finally:
        store.close()
    assert audit(owner, ledger.EXPORT_ACTION) == [
        {"period": "2026", "by": "arrival", "rows": 3, "names": True, "where": "download"}]
    month = owner.client.get("/ledger.csv?month=2026-08&by=departure")
    assert month.headers["content-disposition"] == 'attachment; filename="ledger-2026-08.csv"'
    assert [row["code"] for row in csv.DictReader(io.StringIO(month.text))] == [
        "HMSYNTH001", "HMSYNTH002"]


def test_the_button_reads_the_money_of_the_stays_that_have_none(owner) -> None:
    page = owner.client.get("/ledger?year=2026").text
    form = re.search(r'<form class="row" method="post" action="/ledger/refresh">(.*?)</form>',
                     page, re.S)[1]
    assert f'<input type="hidden" name="csrf" value="{owner.csrf}">' in form
    assert '<input type="hidden" name="year" value="2026">' in form
    assert '<input type="hidden" name="by" value="arrival">' in form
    assert '<button type="submit">Read the money of 2 stays</button>' in form
    owner.state.backend.failing = {"3"}
    response = owner.post("/ledger/refresh", year="2026", by="arrival")
    assert response.status_code == 303
    assert response.headers["location"] == "/ledger?year=2026&by=arrival"
    assert owner.state.backend.asked == ["2", "3"]
    after = owner.client.get(response.headers["location"])
    assert ('<p class="flash warn">Read the money of 1 stay(s). 1 stay(s) could not be read: '
            "HMSYNTH003.</p>") in after.text
    assert "Read the money of 1 stays" in after.text
    owner.state.backend.failing = set()
    again = owner.post("/ledger/refresh", year="2026", by="arrival")
    done = owner.client.get(again.headers["location"])
    assert '<p class="flash ok">Read the money of 1 stay(s).</p>' in done.text
    assert "/ledger/refresh" not in done.text, "no stay is left to read: no button"
    assert audit(owner, ledger.REFRESH_ACTION) == [
        {"period": "2026", "read": 1, "empty": 0, "failed": 0, "left": 0},
        {"period": "2026", "read": 1, "empty": 0, "failed": 1, "left": 0}]


def test_the_button_of_a_month_reads_that_month(owner) -> None:
    extra = stay(6, date(2026, 11, 1), date(2026, 11, 3))
    store = owner.state.open_store()
    store.upsert_reservations([extra])
    store.close()
    page = owner.client.get("/ledger?month=2026-11&by=departure").text
    assert '<input type="hidden" name="month" value="2026-11">' in page
    assert '<input type="hidden" name="by" value="departure">' in page
    response = owner.post("/ledger/refresh", month="2026-11", by="departure")
    assert response.headers["location"] == "/ledger?month=2026-11&by=departure"
    assert owner.state.backend.asked == ["6"]


@pytest.mark.parametrize("token", [None, "", "forged"])
def test_the_button_needs_the_token_of_the_session(owner, token) -> None:
    data = {"year": "2026", "by": "arrival"}
    if token is not None:
        data["csrf"] = token
    response = owner.client.post("/ledger/refresh", data=data)
    assert response.status_code == 403
    assert owner.state.backend.asked == [] and audit(owner, ledger.REFRESH_ACTION) == []


def test_a_backend_without_invoice_data_gets_a_notice_and_no_button(owner) -> None:
    owner.state.backend = ListingBackend(invoices=False)
    response = owner.client.get("/ledger?year=2026")
    assert response.status_code == 200
    assert "/ledger/refresh" not in response.text
    assert ('<p class="flash warn">2 stay(s) of 2026 have no money lines stored, and reading '
            "invoice data is not supported by fake: their money stays blank.</p>") \
        in response.text
    posted = owner.post("/ledger/refresh", year="2026", by="arrival")
    assert posted.status_code == 303 and posted.headers["location"].startswith("/ledger?")
    after = owner.client.get(posted.headers["location"])
    assert ('<p class="flash warn">Reading the money of the stays is not supported by '
            "fake.</p>") in after.text
    assert owner.state.backend.asked == []


def test_while_a_sync_runs_the_button_waits(owner) -> None:
    assert owner.state.sync_lock.acquire(blocking=False)
    try:
        response = owner.post("/ledger/refresh", year="2026", by="arrival")
    finally:
        owner.state.sync_lock.release()
    assert response.status_code == 303 and owner.state.backend.asked == []
    assert "A sync is running: try again when it has finished." in owner.client.get(
        response.headers["location"]).text


def test_an_error_of_the_platform_is_the_usual_error_page(owner) -> None:
    owner.state.backend.stops_at = {"2": AuthError("the token was rejected")}
    response = owner.post("/ledger/refresh", year="2026", by="arrival")
    assert response.status_code == 502 and "the token was rejected" in shown(response)
    assert owner.state.sync_lock.acquire(blocking=False), "the lock was given back"
    owner.state.sync_lock.release()


def test_without_a_statement_the_cleaning_columns_are_not_on_the_page(owner) -> None:
    store = owner.state.open_store()
    store.delete_cleaning_statement("2026-08")
    store.close()
    response = owner.client.get("/ledger?year=2026")
    text = shown(response)
    assert "Cleaning cost" not in text and "Left" not in text and "cleaning cost" not in text
    assert "Payout" in text and "601.40 payout, EUR · 1 of 3 stays" in text
    assert response.text.count('<div class="tile">') == 3
    # The file keeps its columns, empty.
    rows = list(csv.DictReader(io.StringIO(owner.client.get("/ledger.csv?year=2026").text)))
    assert {(row["cleaning_cost"], row["left"]) for row in rows} == {("", "")}


def test_two_currencies_and_a_cancelled_booking_that_paid_out(owner) -> None:
    store = owner.state.open_store()
    franc = stay(6, date(2026, 8, 20), date(2026, 8, 22), currency="CHF")
    store.upsert_reservations([franc])
    store.save_invoice(franc, full("700.00", "CHF"))
    gone = next(item for item in store.reservations() if item.key == "HMSYNTH004")
    store.save_invoice(gone, [line("payout", "150.00")])
    store.close()
    response = owner.client.get("/ledger?year=2026")
    text = shown(response)
    assert "total, CHF 1 stay(s)" in text and "total, EUR 3 stay(s)" in text
    assert "700.00 CHF" in text and "601.40 EUR" in text and "— EUR" not in text
    assert "700.00 payout, CHF · 1 of 1 stays" in text
    assert "751.40 payout, EUR · 2 of 4 rows" in text
    assert "The stays of 2026 are in CHF and EUR." in text
    assert "<h2>2026-10</h2>" in response.text and "cancelled, paid out" in text
    assert "total, EUR 0 stay(s)" in text


def test_lines_without_a_stay_stand_on_the_total_row_of_their_month(owner) -> None:
    store = owner.state.open_store()
    statement(store, "2026-08", (date(2026, 8, 5), "60.00"), (date(2026, 8, 12), "45.00"),
              (date(2026, 8, 1), "25.00"), replace=True)
    store.close()
    text = shown(owner.client.get("/ledger?year=2026"))
    assert ("left: 1 of 3 stays; 1 cleaning line(s) belong to no stay: 25.00 EUR, not taken "
            "off what is left") in text
    assert "541.40 left, EUR · 1 of 3 stays" in text, "not taken off without being asked"


def test_the_first_reading_takes_the_lines_from_the_stored_reservation_data(owner) -> None:
    store = owner.state.open_store()
    store.upsert_reservations([stay(8, date(2026, 11, 1), date(2026, 11, 4),
                                    money={"payout": "333.00"})])
    store.close()
    assert "333.00" in shown(owner.client.get("/ledger?month=2026-11"))
    assert owner.state.backend.asked == []
    assert audit(owner, ledger.FILL_ACTION) == [{"stays": 1}]
    owner.client.get("/ledger.csv?month=2026-11")
    assert audit(owner, ledger.FILL_ACTION) == [{"stays": 1}]


def test_the_page_uses_the_stylesheet_as_it_is_and_no_script(owner) -> None:
    template = (WEB / "templates" / "ledger.html").read_text(encoding="utf-8")
    sheet = (WEB / "static" / "style.css").read_text(encoding="utf-8")
    response = owner.client.get("/ledger?year=2026")
    for source in (template, response.text):
        assert "style=" not in source and "<script" not in source and "<style" not in source
        assert "onclick" not in source and "javascript:" not in source
    classes = {name for found in re.findall(r'class="([^"{]*)"', template)
               for name in found.split()}
    classes |= set(re.findall(r"'(dim|total)'", template)) | {"dim"}
    assert classes >= {"tiles", "tile", "panel", "scroll", "num", "total", "dim", "muted"}
    for name in classes:
        assert re.search(rf"\.{name}\b", sheet), f"{name} is not a class of the stylesheet"
    assert response.headers["content-security-policy"] == web_app.CSP
    assert "script-src" not in web_app.CSP and "'unsafe-inline'" not in web_app.CSP
