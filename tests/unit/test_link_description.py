"""What `docs check` shows of a link whose query ends in `=`.

The report is made to be passed on, so of a link it shows the host, the file suffix and
the names of the parameters. A token that is the whole query can end in `=`: that is the
padding of its encoding, not the sign that a name stands before it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import load_config
from rentalkit.models import Attachment, Message, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan
from rentalkit.services.diagnose import describe_link
from tests.fakes import FakeBackend, make_reservation

runner = CliRunner()
LINK = "https://cdn.example.invalid/f/abc.jpg"
# Synthetic tokens the way a base64 encoding ends them: with one `=` and with two.
PADDED = ["c3ludGhldGljLXRva2VuLTAwMDE=", "c3ludGhldGljLXRva2VuLTAx=="]


@pytest.mark.parametrize("token", PADDED)
def test_a_token_that_ends_in_its_padding_is_not_taken_for_a_name(token: str) -> None:
    alone = describe_link(f"{LINK}?{token}")
    assert alone == (f"https://cdn.example.invalid/....jpg ?1 value(s) without a name "
                     f"({len(LINK) + 1 + len(token)} characters)")
    among = describe_link(f"{LINK}?exp=1&{token}&sig=2")
    assert " ?exp,sig,1 value(s) without a name (" in among
    assert token.rstrip("=") not in alone + among


def test_a_name_is_shown_when_a_value_follows_it() -> None:
    assert " ?sig (" in describe_link(f"{LINK}?sig={PADDED[0]}"), \
        "a value that ends in padding still has its name before it"
    assert " ?exp,sig (" in describe_link(f"{LINK}?sig=2&exp=1&sig=3")
    nameless = describe_link(f"{LINK}?=5&sig=2")
    assert " ?sig,1 value(s) without a name (" in nameless, "no empty name is listed"
    assert describe_link(f"{LINK}?download=").endswith(
        " ?1 value(s) without a name (47 characters)"), \
        "a name without a value cannot be told from a token: it is counted"


def test_the_check_does_not_print_a_token_that_ends_in_its_padding(tmp_path, monkeypatch) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "200")
    arrival = load_config().today() + timedelta(days=10)
    backend = FakeBackend()
    backend.reservations = [make_reservation("1", "HMSYNTH001", arrival=arrival,
                                             departure=arrival + timedelta(days=4))]
    backend.threads["1"] = [Message(
        backend="fake", id="m9", reservation_id="1", sender=Sender.guest,
        sent_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC), body="my passport",
        attachments=[Attachment(backend="fake", message_id="m9", url=f"{LINK}?{PADDED[1]}")])]
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")

    assert runner.invoke(cli.app, ["messages", "sync"]).exit_code == 0  # no file: missed
    result = runner.invoke(cli.app, ["docs", "check"])
    assert result.exit_code == 0, result.output
    (missed,) = [line for line in result.output.splitlines() if line.startswith("- HMSYNTH001 ")]
    assert "message m9 #0: missed" in missed
    assert "https://cdn.example.invalid/....jpg ?1 value(s) without a name" in missed
    assert PADDED[1].rstrip("=") not in result.output
