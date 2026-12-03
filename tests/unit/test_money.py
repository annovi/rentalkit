"""An amount is shown with the decimals it has: the dry run, the preview and the calendar
must show what is compared and written, also where a currency has three decimals."""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan, prices
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import FakeBackend

PASSWORD = "correct horse battery"
runner = CliRunner()


@pytest.mark.parametrize(("amount", "shown"), [
    ("100", "100.00"), ("150.5", "150.50"), ("120.00", "120.00"), ("15000", "15000.00"),
    ("45.000", "45.000"), ("45.505", "45.505"), ("100.005", "100.005"),
    ("7.1234", "7.1234"), ("7.12345", "7.1234"), ("7.123456", "7.1235"), ("1E+2", "100.00"),
    ("-12.5", "-12.50"),
])
def test_an_amount_keeps_its_decimals_between_two_and_four(amount, shown) -> None:
    assert prices.money(Decimal(amount)) == shown
    assert cli._money(Decimal(amount)) == shown


def test_no_amount_is_shown_as_nothing() -> None:
    assert prices.money(None) == "" and cli._money(None) == ""


@pytest.fixture
def env(tmp_path, monkeypatch):
    """The command line and the pages over one calendar priced with three decimals."""
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n[prices]\nmin_price = 10\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config_file))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    backend = FakeBackend()
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    start = load_config().today() + timedelta(days=40)
    backend.set_calendar(start, start + timedelta(days=1), "45.000")
    csv_text = f"start_date,end_date,price\n{start},{start},45.505\n"
    return backend, tmp_path, start, csv_text


def test_the_dry_run_and_the_calendar_show_the_third_decimal(env) -> None:
    backend, tmp_path, start, csv_text = env
    (tmp_path / "prices.csv").write_text(csv_text)
    dry = runner.invoke(cli.app, ["prices", "push", str(tmp_path / "prices.csv")])
    assert dry.exit_code == 0
    row = next(line for line in dry.output.splitlines() if str(start) in line)
    cells = [cell.strip() for cell in re.split(r"[│|]", row)]
    assert cells[4:7] == ["45.000", "45.505", "+1.1%"], "old price, new price, change"
    done = runner.invoke(cli.app, ["prices", "push", str(tmp_path / "prices.csv"), "--apply"],
                         input="apply\n")
    assert done.exit_code == 0 and backend.calendar[start].price == Decimal("45.505")
    shown = runner.invoke(cli.app, ["prices", "show", "--from", str(start), "--to",
                                    str(start + timedelta(days=1))])
    assert "45.505" in shown.output and "45.000" in shown.output
    assert "45.50 " not in shown.output and "45.51" not in shown.output


def test_the_preview_and_the_calendar_page_show_the_third_decimal(env, tmp_path) -> None:
    backend, _, start, csv_text = env
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    prices={"min_price": 10})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    client = TestClient(create_app(WebState(config, secrets, backend)), follow_redirects=False)
    field = r'name="csrf" value="([^"]+)"'
    csrf = re.search(field, client.get("/login").text).group(1)
    assert client.post("/login", data={"csrf": csrf, "password": PASSWORD}).status_code == 303
    csrf = re.search(field, client.get("/").text).group(1)
    preview = client.post("/prices/preview", data={"csrf": csrf},
                          files={"csv_file": ("prices.csv", csv_text.encode(), "text/csv")})
    assert preview.status_code == 200
    assert '<td class="num">45.000</td><td class="num">45.505</td>' in preview.text
    pending = re.search(r'name="token" value="([^"]+)"', preview.text).group(1)
    done = client.post("/prices/apply", data={"csrf": csrf, "token": pending, "confirm": "apply"})
    assert done.status_code == 303
    page = client.get(f"/prices?start={start}&end={start + timedelta(days=1)}").text
    assert '<td class="num">45.505</td>' in page and '<td class="num">45.000</td>' in page
