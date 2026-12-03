"""`--verbose` shows this package's own debug lines and nothing of other libraries.

Other libraries log whole links (httpx), response headers (httpcore) and request bodies
(the assistant's SDK) at the levels a root logger on DEBUG lets through. The package's
own line has the method, the path without its query, the status and redacted headers.
"""

from __future__ import annotations

import contextlib
import io
import logging
from collections.abc import Iterator

import httpx
import pytest
import respx
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.models import Attachment
from rentalkit.secrets import MemorySecrets
from rentalkit.web import app as web_app
from tests.contract.harness import HospitableHarness, ok
from tests.fakes import PNG, FakeBackend

FILE = "https://files.example.invalid/guest-uploads/doc-0042.png"
LINK = f"{FILE}?X-Signature=SIGNED-VALUE-123&expires=1800000000"
TOKEN = "synthetic-hospitable-pat"
OTHERS = ("httpx", "httpcore", "httpcore.http11", "anthropic", "anthropic._base_client")
runner = CliRunner()


@contextlib.contextmanager
def fresh_logging() -> Iterator[io.StringIO]:
    """Logging as a new process has it, with standard error kept.

    pytest hangs handlers of its own on the root logger, which makes the
    `logging.basicConfig` of the command line a no-op. They are set aside meanwhile.
    """
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    levels = {name: logging.getLogger(name).level for name in ("rentalkit", *OTHERS)}
    root.handlers[:] = []
    root.setLevel(logging.WARNING)
    for name in levels:
        logging.getLogger(name).setLevel(logging.NOTSET)
    captured = io.StringIO()
    try:
        with contextlib.redirect_stderr(captured):
            yield captured
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = handlers
        root.setLevel(level)
        for name, was in levels.items():
            logging.getLogger(name).setLevel(was)


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture
def hospitable(tmp_path, monkeypatch, router) -> HospitableHarness:
    """The command line over the Hospitable adapter, its API mocked."""
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "hospitable"\ndocs_dir = "{tmp_path}/docs"\n'
        f'db_path = "{tmp_path}/db/r.db"\ntemplates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "250")
    monkeypatch.chdir(tmp_path)
    h = HospitableHarness()
    backend = h.backend()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: h.secrets)
    h.calendar(router)
    return h


def test_a_download_with_verbose_leaves_no_link_and_no_token_in_the_output(router) -> None:
    h = HospitableHarness()
    messages = router.get(f"{h.base}/reservations/{h.r1_id}/messages").mock(
        return_value=ok("hospitable", "messages.json"))
    file = router.get(FILE).mock(
        return_value=httpx.Response(200, content=PNG, headers={"content-type": "image/png"}))
    with fresh_logging() as captured:
        cli._main(verbose=True)
        backend = h.backend()
        backend.client.call("GET", f"/reservations/{h.r1_id}/messages",
                            params={"cursor": "PAGE-MARK-77"})
        picture = backend.fetch_attachment(
            Attachment(backend="hospitable", message_id="m1", index=0, url=LINK))
    log = captured.getvalue()
    assert picture == PNG and file.call_count == 1 and messages.call_count == 1
    assert f"DEBUG rentalkit.http: hospitable GET /reservations/{h.r1_id}/messages -> 200" in log
    assert "'authorization': '<redacted>'" in log
    # Never in a log: the path of a link, the values of its parameters, the token. (The
    # host and the names of the parameters are what a log may hold of a link.)
    for secret in ("SIGNED-VALUE-123", "1800000000", "guest-uploads", "doc-0042",
                   "PAGE-MARK-77", TOKEN):
        assert secret not in log, secret
    assert " httpx: " not in log and "HTTP Request" not in log


def test_verbose_raises_only_the_loggers_of_this_package() -> None:
    with fresh_logging() as captured:
        cli._main(verbose=True)
        logging.getLogger("httpcore.http11").debug("receive_response_headers location=%s", LINK)
        logging.getLogger("anthropic._base_client").debug("Request options: body of a guest")
        logging.getLogger("httpx").info("HTTP Request: GET %s", LINK)
        logging.getLogger("rentalkit.documents").debug("an own debug line")
        logging.getLogger("httpx").warning("a warning of another library")
        levels = {name: logging.getLogger(name).getEffectiveLevel() for name in OTHERS}
        root = logging.getLogger().level
    log = captured.getvalue()
    assert "DEBUG rentalkit.documents: an own debug line" in log
    assert "WARNING httpx: a warning of another library" in log
    assert "SIGNED-VALUE-123" not in log and "body of a guest" not in log
    assert root == logging.WARNING and set(levels.values()) == {logging.WARNING}


def test_without_verbose_nothing_below_a_warning_is_written_and_the_flag_does_not_stick():
    with fresh_logging() as captured:
        cli._main(verbose=True)
        cli._main(verbose=False)
        logging.getLogger("rentalkit.http").debug("an own debug line")
        logging.getLogger("rentalkit.sync").info("an own info line")
        logging.getLogger("rentalkit.sync").warning("an own warning")
        logging.getLogger("httpx").info("HTTP Request: GET %s", LINK)
    assert captured.getvalue().count("\n") == 1
    assert "WARNING rentalkit.sync: an own warning" in captured.getvalue()


def test_verbose_on_the_command_line_shows_each_request_without_its_query(hospitable) -> None:
    h = hospitable
    args = ["prices", "show", "--from", "2027-01-01", "--to", "2027-01-07"]
    with fresh_logging():
        loud = runner.invoke(cli.app, ["-v", *args])
    with fresh_logging():
        quiet = runner.invoke(cli.app, args)
    assert loud.exit_code == 0 and quiet.exit_code == 0
    line = f"DEBUG rentalkit.http: hospitable GET /properties/{h.prop}/calendar -> 200"
    assert line in loud.output and "'authorization': '<redacted>'" in loud.output
    for secret in ("start_date=", "end_date=", "?", TOKEN, " httpx: ", "HTTP Request"):
        assert secret not in loud.output, secret
    assert "rentalkit.http" not in quiet.output and "httpx" not in quiet.output
    assert "150.00" in loud.output and "150.00" in quiet.output


@pytest.mark.parametrize("flags", [[], ["-v"]])
def test_the_web_server_still_logs_its_own_information_lines(
        tmp_path, monkeypatch, flags) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.chdir(tmp_path)
    served: list[dict] = []
    monkeypatch.setattr("uvicorn.run", lambda app, **options: served.append(options))
    monkeypatch.setattr(web_app, "default_secrets", MemorySecrets)
    monkeypatch.setattr(web_app, "build_backend", lambda config, secrets: FakeBackend())
    with fresh_logging():
        result = runner.invoke(cli.app, [*flags, "web", "serve", "--port", "8799"])
        logging.getLogger("rentalkit.documents").info("an own info line")
        logging.getLogger("httpx").info("HTTP Request: GET %s", LINK)
        package = logging.getLogger("rentalkit.http").getEffectiveLevel()
    assert result.exit_code == 0 and served == [
        {"host": "127.0.0.1", "port": 8799, "log_level": "warning", "access_log": False}]
    assert ("INFO rentalkit.web: web interface on http://127.0.0.1:8799 (backend: fake)"
            in result.output)
    assert "WARNING rentalkit.web: no web password is set" in result.output
    assert package == (logging.DEBUG if flags else logging.INFO)
