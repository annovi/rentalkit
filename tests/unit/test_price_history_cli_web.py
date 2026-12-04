"""The price history on the command line (`rentalkit prices history`) and on its page.
All values are invented. Today is pinned to Thursday 3 December 2026.
"""

from __future__ import annotations

import html
import re
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.models import PricePeriod
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan, price_history, prices
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import FakeBackend

D = Decimal
TODAY = date(2026, 12, 3)
PASSWORD = "correct horse battery"
PRICE_FILE = "start_date,end_date,price,min_stay\n2027-07-01,2027-07-10,130,3\n"
runner = CliRunner()


def day(text: str) -> date:
    return date.fromisoformat(text)


def platform(name: str = "fake") -> FakeBackend:
    backend = FakeBackend()
    backend.name = name
    backend.set_calendar(day("2027-07-01"), day("2027-07-10"), "100")
    return backend


def flat(text: str) -> str:
    return " ".join(text.split())


# --------------------------------------------------------------------- command line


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
    backend = platform("beds24")
    built: list[str] = []

    def build(config, secrets, name=None):
        built.append(name or config.backend)
        return backend

    monkeypatch.setattr(cli, "build_backend", build)
    monkeypatch.setattr(cli, "default_secrets", lambda: MemorySecrets())
    return backend, built, tmp_path


def run(*args: str, input: str | None = None):
    return runner.invoke(cli.app, list(args), input=input)


def test_the_empty_history_says_how_it_fills(env) -> None:
    _, built, _ = env
    result = run("prices", "history")
    assert result.exit_code == 0, result.output
    assert flat(price_history.EMPTY) == flat(result.output)
    assert built == []  # the platform is not asked


def test_a_pushed_file_shows_in_the_history(env) -> None:
    backend, built, folder = env
    (folder / "prices.csv").write_text(PRICE_FILE)
    assert run("prices", "push", "prices.csv", "--apply", input="apply\n").exit_code == 0
    built.clear()
    result = run("prices", "history")
    said = flat(result.output)
    assert result.exit_code == 0, result.output
    assert "Prices by month on beds24" in said and "Prices by saved period" in said
    assert "2027-07 │ 2027-07-01 │ 2027-07-10 │ 10 │ 130.00 │ 130.00 │ 130.00 │ 100.00 │ +30.0%" \
        in said
    assert "Changes, newest first (1 of 1)" in said
    assert "csv #1 │ 2027-07-01 │ 2027-07-10 │ 10 │ 100.00 │ 130.00 │ +30.0% │ 2 │ 3" in said
    assert built == []

    one = flat(run("prices", "history", "--night", "2027-07-02").output)
    assert "The versions of 2027-07-02 (Fri) on beds24" in one
    assert "│ 100.00 │ 2 │ calendar │" in one and "│ 130.00 │ 3 │ csv │ 1 │" in one
    assert "no night in this span" in run("prices", "history", "--from", "2028-01-01").output


def test_record_keeps_what_was_changed_on_the_platform(env) -> None:
    backend, _, _ = env
    first = run("prices", "history", "record", "--days", "365")
    assert first.exit_code == 0, first.output
    assert "10 nights read from beds24: 10 new or changed" in flat(first.output)
    backend.set_calendar(day("2027-07-05"), day("2027-07-05"), "175")
    assert "10 nights read from beds24: 1 new or changed" in flat(
        run("prices", "history", "record").output)
    assert backend.price_writes == []
    changes = flat(run("prices", "history").output)
    assert "calendar │ 2027-07-05 │ 2027-07-05 │ 1 │ 100.00 │ 175.00 │ +75.0%" in changes


def test_the_earlier_prices_come_back_as_a_price_file(env) -> None:
    backend, _, folder = env
    store = Store(load_config().db_path)
    store.record_prices("beds24", [(day("2027-07-01"), D("100"), 2)], source="calendar",
                        at="2026-12-01T09:00:00+00:00")
    store.record_prices("beds24", [(day("2027-07-01"), D("130"), 3)], source="csv",
                        at="2026-12-02T09:00:00+00:00")
    store.save_periods([PricePeriod(start=day("2027-07-01"), end=day("2027-07-01"),
                                    price=D("130"), name="Fair")], origin="push")
    result = run("prices", "history", "file", "--as-of", "2026-12-01", "--out", "old.csv")
    assert result.exit_code == 0, result.output
    assert "Wrote 1 period to old.csv" in flat(result.output)
    assert "Nothing was written to the platform." in result.output
    assert (folder / "old.csv").read_text() == (
        "start_date,end_date,price,weekend_price,min_stay,name,moves\n"
        "2027-07-01,2027-07-01,100,,2,Fair,date\n")
    assert run("prices", "history", "file", "--out", "now.csv").exit_code == 0
    assert "2027-07-01,2027-07-01,130,,3,Fair,date" in (folder / "now.csv").read_text()
    # The file is one that `prices push` reads: a dry run of going back.
    back = run("prices", "push", "old.csv")
    assert back.exit_code == 0 and "Dry run" in back.output
    assert backend.price_writes == []

    nothing = run("prices", "history", "file", "--as-of", "2026-11-01", "--out", "none.csv")
    assert nothing.exit_code != 0 and "No file was written" in flat(nothing.output)
    assert not (folder / "none.csv").exists()
    assert run("prices", "history", "file", "--as-of", "soon", "--out", "x.csv").exit_code != 0


def test_every_version_as_a_csv(env) -> None:
    _, _, folder = env
    assert "No file was written" in flat(
        run("prices", "history", "csv", "--out", "all.csv").output)
    run("prices", "history", "record")
    result = run("prices", "history", "csv", "--to", "2027-07-02", "--out", "all.csv")
    assert result.exit_code == 0 and "Wrote 2 rows to all.csv" in flat(result.output)
    lines = (folder / "all.csv").read_text().splitlines()
    assert lines[0] == "night,weekday,price,min_stay,period,seen_at,source,audit_record"
    assert [line[:21] for line in lines[1:]] == ["2027-07-01,Thu,100,2,", "2027-07-02,Fri,100,2,"]


# ------------------------------------------------------------------------- the page


class Page:
    def __init__(self, client: TestClient, state: WebState, csrf: str) -> None:
        self.client, self.state, self.csrf = client, state, csrf

    @property
    def store(self) -> Store:
        return self.state.open_store()

    def shown(self, path: str) -> str:
        """What a page says, as the owner reads it: no tags, single blanks."""
        response = self.client.get(path)
        assert response.status_code == 200, response.text
        body = response.text[response.text.index("<main"):]
        return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", body)).split())


def token(text: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', text)
    assert match, "no field csrf on the page"
    return match.group(1)


@pytest.fixture
def page(tmp_path, monkeypatch) -> Page:
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    state = WebState(config, secrets, platform())
    client = TestClient(create_app(state), follow_redirects=False)
    response = client.post("/login", data={"csrf": token(client.get("/login").text),
                                           "password": PASSWORD})
    assert response.status_code == 303
    return Page(client, state, token(client.get("/").text))


def written(page: Page) -> None:
    """A price file was written: the ten nights of July went from 100 to 130."""
    backend = page.state.backend
    wanted = prices.parse_price_csv(PRICE_FILE, today=TODAY, min_price=D("50"),
                                    max_price=D("500"))
    prices.apply_plan(backend, page.store, prices.make_plan(backend, page.store, wanted),
                      csv_sha256="0" * 64)


def test_the_page_prices_leads_to_the_history(page) -> None:
    assert 'href="/prices/history"' in page.client.get("/prices").text
    said = page.shown("/prices/history")
    assert price_history.EMPTY in said and "By month" not in said
    assert page.client.get("/prices/history/versions.csv").status_code == 400
    assert page.client.get("/prices/history/file").status_code == 400


def test_the_page_shows_the_numbers_and_the_changes(page) -> None:
    written(page)
    page.store.save_periods([PricePeriod(start=day("2027-07-02"), end=day("2027-07-03"),
                                         price=D("130"), name="<b>Fair</b>")], origin="push")
    response = page.client.get("/prices/history")
    assert "&lt;b&gt;Fair&lt;/b&gt;" in response.text and "<b>Fair</b>" not in response.text
    said = page.shown("/prices/history")
    assert "2027-07 10 130.00 130.00 130.00 100.00 +30.0% 10 1" in said
    assert "<b>Fair</b> 2027-07-02 2027-07-03 2 130.00 130.00 130.00 100.00 +30.0% 2 1" in said
    assert "(no saved period) 2027-07-01 2027-07-10 8 130.00" in said
    assert "csv #1 2027-07-01 2027-07-10 10 100.00 130.00 +30.0% 2 3" in said
    assert "Download all 20 rows as CSV" in said
    assert "no night in this span" in page.shown("/prices/history?start=2028-01-01")
    assert page.client.get("/prices/history?start=2027-07-05&end=2027-07-01").status_code == 400


def test_the_button_reads_the_calendar_and_writes_nothing(page) -> None:
    backend = page.state.backend
    refused = page.client.post("/prices/history/record", data={"days": "365"})
    assert refused.status_code == 403 and page.store.price_history("fake") == []
    done = page.client.post("/prices/history/record", data={"csrf": page.csrf, "days": "365"})
    assert done.status_code == 303 and done.headers["location"] == "/prices/history"
    assert "10 night(s) read from fake: 10 new or changed" in page.shown("/prices/history")
    assert len(page.store.price_history("fake")) == 10 and backend.price_writes == []
    # The calendar on the page Prices is a reading too.
    backend.set_calendar(day("2027-07-05"), day("2027-07-05"), "175")
    assert page.client.get("/prices?start=2027-07-01&end=2027-07-10").status_code == 200
    assert "calendar 2027-07-05 2027-07-05 1 100.00 175.00 +75.0%" in page.shown(
        "/prices/history")


def test_the_downloads(page) -> None:
    store = page.store
    store.record_prices("fake", [(day("2027-07-01"), D("100"), 2)], source="calendar",
                        at="2026-12-01T09:00:00+00:00")
    store.record_prices("fake", [(day("2027-07-01"), D("130"), 3)], source="csv",
                        at="2026-12-02T09:00:00+00:00")
    table = page.client.get("/prices/history/versions.csv")
    assert table.status_code == 200 and table.headers["content-type"].startswith("text/csv")
    assert 'filename="price_history.csv"' in table.headers["content-disposition"]
    assert table.text.splitlines()[1:] == [
        "2027-07-01,Thu,100,2,,2026-12-01T09:00:00+00:00,calendar,",
        "2027-07-01,Thu,130,3,,2026-12-02T09:00:00+00:00,csv,"]
    old = page.client.get("/prices/history/file?as_of=2026-12-01")
    assert 'filename="prices_as_of_2026-12-01.csv"' in old.headers["content-disposition"]
    assert old.text.splitlines()[1] == "2027-07-01,2027-07-01,100,,2,,date"
    now = page.client.get("/prices/history/file")
    assert 'filename="prices_now.csv"' in now.headers["content-disposition"]
    assert now.text.splitlines()[1] == "2027-07-01,2027-07-01,130,,3,,date"
    assert page.client.get("/prices/history/file?as_of=2026-11-01").status_code == 400
    assert page.client.get("/prices/history/file?as_of=soon").status_code == 400


def test_the_history_asks_for_a_login(page) -> None:
    page.client.cookies.clear()
    for path in ("/prices/history", "/prices/history/versions.csv", "/prices/history/file"):
        assert page.client.get(path).status_code in (303, 401), path
