"""What the help of `--verbose` promises is what the package writes.

The package's debug line is written by the API client, once for each answer of the
platform's API. The download of an attachment goes to a link of its own and leaves no
line, so the help may not promise one for "each request".
"""

from __future__ import annotations

import logging

import httpx
import respx
import typer

from rentalkit import cli
from rentalkit.backends.http import ApiClient

BASE = "https://api.example.invalid"


def verbose_help() -> str:
    command = typer.main.get_command(cli.app)
    (option,) = [param for param in command.params if param.name == "verbose"]
    return " ".join(option.help.split())


def test_the_help_of_verbose_says_which_requests_are_shown() -> None:
    assert verbose_help() == (
        "Also print rentalkit's own debug lines: each request to the platform's API with "
        "its path and status, never a whole link or a token.")


def test_each_request_to_the_api_leaves_one_line_with_its_path_and_status(caplog) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE}/things").mock(return_value=httpx.Response(200, json={"ok": True}))
        router.put(f"{BASE}/things/7").mock(return_value=httpx.Response(422, json={}))
        client = ApiClient(backend="fake", base_url=BASE, sleep=lambda _: None)
        with caplog.at_level(logging.DEBUG, logger="rentalkit"):
            client.request("GET", "/things", params={"cursor": "PAGE-MARK-77"})
            client.request("PUT", "/things/7", json={"price": 1})
    lines = [record.getMessage() for record in caplog.records if record.name == "rentalkit.http"]
    assert [line.split(" request_headers=")[0] for line in lines] == [
        "fake GET /things -> 200", "fake PUT /things/7 -> 422"]
    assert "PAGE-MARK-77" not in " ".join(lines)
