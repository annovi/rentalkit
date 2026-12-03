"""Nothing private of a cleaner's statement reaches a log or an audit record: no amount,
no note, no text read from a picture, no name of a file. They hold months and counts."""

from __future__ import annotations

import json
import logging
import re
from datetime import date

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.secrets import MemorySecrets
from rentalkit.services import cleaning, idscan
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import JPG, FakeBackend, make_reservation

TODAY = date(2026, 12, 15)
PASSWORD = "correct horse battery"
# What must stay out: a note, amounts that occur nowhere else, a heading and a scribble
# on the sheet, the name of the file.
NOTE = "keys under the green pot"
PRIVATE = (NOTE, "green pot", "73.37", "73,37", "41.19", "114.56", "Sheet of Ada Example",
           "call me tonight", "ada-example-statement", "HMSYNTH")
LINES = f"date;amount;guests;note\n03/11/2026;73,37;2;{NOTE}\n08/11/2026;41,19;;\ntotal;114,56\n"
RECOGNISED = f"Sheet of Ada Example\n3/11 73,37 {NOTE}\n8/11 41,19\nTotal 114,56\ncall me tonight\n"


class Page:
    def rotate(self, angle: int, expand: bool = False) -> Page:
        return self


@pytest.fixture
def quiet(monkeypatch, caplog):
    """Everything this package logs, debug lines included, and the recogniser replaced."""
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    monkeypatch.setattr(idscan, "availability", lambda: None)
    monkeypatch.setattr(idscan, "pages", lambda data, ext: [Page()])
    monkeypatch.setattr(idscan, "prepare", lambda image: image)
    monkeypatch.setattr(idscan, "recognise", lambda image, *, language: RECOGNISED)
    caplog.set_level(logging.DEBUG)
    return caplog


def stays() -> list:
    return [make_reservation("1", "HMSYNTH001", arrival=date(2026, 10, 30),
                             departure=date(2026, 11, 3), adults=2),
            make_reservation("2", "HMSYNTH002", arrival=date(2026, 11, 4),
                             departure=date(2026, 11, 8), adults=3)]


def clean(logged: str, store: Store) -> list[dict]:
    """The audit records, after checking that neither they nor the log hold anything of
    the statement but its month and its counts."""
    records = store.audit_log()
    written = logged + json.dumps(records)
    for secret in PRIVATE:
        assert secret not in written, secret
    for record in records:
        assert record["action"] in ("cleaning.import", "cleaning.remove") and not record["backend"]
        assert set(record["detail"]) <= {"month", "lines", "replaced", "source"}
        assert all(isinstance(value, (bool, int)) or re.fullmatch(r"\d{4}-\d\d|csv|picture|typed",
                                                                 value)
                   for value in record["detail"].values())
    return records


def test_the_services_log_and_record_months_and_counts_only(quiet, store: Store) -> None:
    config = Config(cleaning={"base": 50})
    store.upsert_reservations(stays())
    reading = cleaning.read_picture(JPG, config=config, secrets=MemorySecrets(), month=None,
                                    today=TODAY)
    assert reading.unread == ("Sheet of Ada Example", "call me tonight") and reading.lines
    draft = cleaning.parse_statement(LINES, month=None, day_first=True, today=TODAY)
    cleaning.save_statement(store, config, draft, source="picture")
    with pytest.raises(cleaning.StatementError):
        cleaning.parse_statement(LINES + "x;y\n", month=None, day_first=True, today=TODAY)
    result = cleaning.check(store, config, "2026-11", today=TODAY)
    assert result.rows[0].line.note == NOTE and cleaning.check_csv(result)
    cleaning.remove_statement(store, "2026-11")
    records = clean(quiet.text, store)
    assert [record["detail"] for record in records] == [
        {"month": "2026-11"},
        {"month": "2026-11", "lines": 2, "replaced": False, "source": "picture"}]
    said = [record.getMessage() for record in quiet.records if record.name == "rentalkit.cleaning"]
    assert said == [
        "picture of a statement read: 2 line(s), 2 piece(s) of text not understood",
        "statement of 2026-11 stored: 2 line(s)", "statement of 2026-11 removed"]


def test_the_commands_log_nothing_of_a_statement_even_with_verbose(quiet, tmp_path,
                                                                 monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        f'docs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n[cleaning]\nbase = 50\n', encoding="utf-8")
    monkeypatch.setenv("RENTALKIT_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("COLUMNS", "250")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "default_secrets", MemorySecrets)
    store = Store(load_config().db_path)
    store.upsert_reservations(stays())
    (tmp_path / "ada-example-statement.jpg").write_bytes(JPG)
    (tmp_path / "ada-example-statement.csv").write_text(LINES, encoding="utf-8")
    runner = CliRunner()
    for code, *args in ((0, "read", "ada-example-statement.jpg", "--out", "lines.csv"),
                        (0, "import", "ada-example-statement.csv"),
                        (0, "import", "lines.csv", "--replace"),
                        (0, "check", "--csv", "ada-example-statement-check.csv"),
                        (0, "show", "--month", "2026-11"), (0, "list"),
                        (1, "import", "ada-example-statement.jpg"),  # a picture: refused
                        (1, "import", "ada-example-statement.csv"),  # stored already
                        (0, "remove", "--month", "2026-11")):
        result = runner.invoke(cli.app, ["-v", "cleaning", *args])
        assert result.exit_code == code, (args, result.output)
    assert NOTE in (tmp_path / "ada-example-statement-check.csv").read_text(encoding="utf-8")
    records = clean(quiet.text, store)
    assert [record["action"] for record in records] == [
        "cleaning.remove", "cleaning.import", "cleaning.import"]


def test_the_page_logs_nothing_of_a_statement(quiet, tmp_path) -> None:
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"},
                    cleaning={"base": 50})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    state = WebState(config, secrets, FakeBackend())
    store = state.open_store()
    store.upsert_reservations(stays())
    client = TestClient(create_app(state), follow_redirects=False)
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)
    client.post("/login", data={"csrf": token, "password": PASSWORD})
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/cleaning").text).group(1)
    read = client.post("/cleaning/read", data={"csrf": csrf}, files={
        "statement_file": ("ada-example-statement.jpg", JPG, "image/jpeg")})
    assert "call me tonight" in read.text, "the owner sees what was not understood"
    client.post("/cleaning/read", data={"csrf": csrf}, files={
        "statement_file": ("ada-example-statement.csv", LINES.encode(), "text/csv")})
    assert client.post("/cleaning/save", data={"csrf": csrf, "text": "x;y\n"}).status_code == 400
    saved = client.post("/cleaning/save", data={"csrf": csrf, "text": LINES, "source": "csv"})
    assert saved.status_code == 303 and saved.headers["location"] == "/cleaning?month=2026-11"
    assert NOTE in client.get("/cleaning?month=2026-11").text
    assert NOTE in client.get("/cleaning/check.csv?month=2026-11").text
    client.post("/cleaning/remove", data={"csrf": csrf, "month": "2026-11"})
    records = clean(quiet.text, store)
    assert [record["action"] for record in records] == ["cleaning.remove", "cleaning.import"]
    assert not list(tmp_path.rglob("*.jpg")), "the picture was never written to disk"
