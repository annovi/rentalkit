"""A price push as the owner meets it, on the command line and on the pages: what is
refused before anything is asked, and what is said when the check after a write fails."""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.errors import BackendError
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import FakeBackend

PASSWORD = "correct horse battery"
CSRF = r'name="csrf" value="([^"]+)"'
runner = CliRunner()


class Cents(FakeBackend):
    """A platform whose calendar holds whole cents only."""

    def price_step(self) -> Decimal | None:
        return Decimal("0.01")


class Unreadable(FakeBackend):
    """A calendar that cannot be read any more once a write was made."""

    def __init__(self, error: BaseException, **caps) -> None:
        super().__init__(**caps)
        self.error = error

    def get_calendar(self, start, end):
        if self.price_writes:
            raise self.error
        return super().get_calendar(start, end)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A config in a temp folder; the test names the backend with `use`."""
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    start = load_config().today() + timedelta(days=40)

    def use(backend: FakeBackend, price: str = "130") -> str:
        monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
        backend.set_calendar(start, start + timedelta(days=3), "100")
        path = tmp_path / "prices.csv"
        path.write_text(f"start_date,end_date,price\n{start},{start + timedelta(days=3)},"
                        f"{price}\n")
        return str(path)

    return use, tmp_path, start


def browser(tmp_path, backend: FakeBackend) -> tuple[TestClient, WebState, str]:
    """A logged-in browser over `backend`, and its CSRF token."""
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports")
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    state = WebState(config, secrets, backend)
    client = TestClient(create_app(state), follow_redirects=False)
    csrf = re.search(CSRF, client.get("/login").text).group(1)
    assert client.post("/login", data={"csrf": csrf, "password": PASSWORD}).status_code == 303
    return client, state, re.search(CSRF, client.get("/").text).group(1)


def upload(start: date, price: str) -> dict:
    text = f"start_date,end_date,price\n{start},{start + timedelta(days=3)},{price}\n"
    return {"csv_file": ("prices.csv", text.encode(), "text/csv")}


def test_the_dry_run_refuses_a_price_the_platform_cannot_hold(env) -> None:
    use, _, start = env
    backend = Cents()
    csv_path = use(backend, "133.333")
    for args in (["prices", "push", csv_path], ["prices", "push", csv_path, "--apply"]):
        result = runner.invoke(cli.app, args, input="apply\n")
        assert result.exit_code == 1
        assert (f"error: 133.333 ({start}..{start + timedelta(days=3)}) cannot be written: the "
                "smallest amount fake takes for this calendar is 0.01. Round the price in the "
                "file and try again.") in result.output
        assert "would change" not in result.output and "Type 'apply'" not in result.output
    assert backend.price_writes == []
    fine = runner.invoke(cli.app, ["prices", "push", use(backend, "133.33")])
    assert fine.exit_code == 0 and "4 of 4 date(s) would change" in fine.output


def test_the_preview_refuses_a_price_the_platform_cannot_hold(env, tmp_path) -> None:
    _, _, start = env
    backend = Cents()
    backend.set_calendar(start, start + timedelta(days=3), "100")
    client, _, csrf = browser(tmp_path, backend)
    preview = client.post("/prices/preview", data={"csrf": csrf}, files=upload(start, "133.333"))
    assert preview.status_code == 400
    assert "133.333" in preview.text and "smallest amount fake takes" in preview.text
    assert 'name="token"' not in preview.text, "nothing to confirm"
    assert backend.price_writes == []
    fine = client.post("/prices/preview", data={"csrf": csrf}, files=upload(start, "133.33"))
    assert fine.status_code == 200 and "4 of 4 date(s) would change" in fine.text


def test_the_command_says_that_the_write_was_taken_when_the_check_fails(env) -> None:
    use, tmp_path, _ = env
    backend = Unreadable(BackendError("network error talking to fake (ReadTimeout)"))
    result = runner.invoke(cli.app, ["prices", "push", use(backend), "--apply"],
                           input="apply\n")
    assert result.exit_code == 1 and len(backend.price_writes) == 1
    assert ("error: fake took the prices, but they could not be checked: network error "
            "talking to fake (ReadTimeout). Look at the calendar before you write a second "
            "time (audit record 1)") in result.output
    (record,) = Store(tmp_path / "db" / "r.db").audit_log()
    assert record["action"] == "prices.apply"
    assert record["detail"]["read_error"] == "network error talking to fake (ReadTimeout)"


def test_an_interrupted_check_ends_with_the_same_words_and_a_record(env) -> None:
    use, tmp_path, _ = env
    backend = Unreadable(KeyboardInterrupt(), write_settle_seconds=60)
    result = runner.invoke(cli.app, ["prices", "push", use(backend), "--apply"],
                           input="apply\n")
    assert result.exit_code == 1 and len(backend.price_writes) == 1
    assert ("error: fake took the prices, but they could not be checked: the check was "
            "interrupted. Look at the calendar before you write a second time (audit record "
            "1)") in result.output
    assert "Aborted" not in result.output
    (record,) = Store(tmp_path / "db" / "r.db").audit_log()
    assert record["detail"]["read_error"] == "the check was interrupted"


def test_the_command_says_before_the_wait_how_long_the_check_can_take(env) -> None:
    use, _, _ = env
    background = FakeBackend(write_settle_seconds=60)
    result = runner.invoke(cli.app, ["prices", "push", use(background), "--apply"],
                           input="apply\n")
    assert result.exit_code == 0
    said = ("Writing. fake applies a change in the background, so the check after it can take "
            "up to 60 s. Let it finish.")
    assert said in result.output
    assert result.output.index(said) < result.output.index("written and verified")
    at_once = runner.invoke(cli.app, ["prices", "push", use(FakeBackend(), "140"), "--apply"],
                            input="apply\n")
    assert at_once.exit_code == 0 and "in the background" not in at_once.output


def test_the_page_says_that_the_write_was_taken_when_the_check_fails(env, tmp_path) -> None:
    _, _, start = env
    backend = Unreadable(BackendError("fake API error: HTTP 502 on GET /calendar"))
    backend.set_calendar(start, start + timedelta(days=3), "100")
    client, state, csrf = browser(tmp_path, backend)
    preview = client.post("/prices/preview", data={"csrf": csrf}, files=upload(start, "130"))
    pending = re.search(r'name="token" value="([^"]+)"', preview.text).group(1)
    done = client.post("/prices/apply", data={"csrf": csrf, "token": pending, "confirm": "apply"})
    assert done.status_code == 502
    assert ("fake took the prices, but they could not be checked: fake API error: HTTP 502 on "
            "GET /calendar. Look at the calendar before you write a second time (audit record "
            "1)") in done.text
    (record,) = state.open_store().audit_log()
    assert record["detail"]["read_error"] and record["detail"]["verified"] is False
