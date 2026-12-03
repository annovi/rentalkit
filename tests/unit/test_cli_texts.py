"""Instructions the command line prints must name the config section they point to.

The console takes a word in square brackets for a style, so `[assistant]` in a printed
line vanishes unless its bracket is escaped.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.secrets import ANTHROPIC_KEY, MemorySecrets
from rentalkit.services import idscan
from tests.fakes import FakeBackend

runner = CliRunner()


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    backend = FakeBackend()
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    return backend, secrets, config


def test_auth_setup_names_the_section_the_ids_go_into(env) -> None:
    _, _, config = env
    result = runner.invoke(cli.app, ["auth", "setup"], input="synthetic-token\n")
    assert result.exit_code == 0
    assert f"Copy the ids into the [fake] section of {config}." in result.output


def test_kb_build_names_the_section_of_the_embeddings_model(env) -> None:
    result = runner.invoke(cli.app, ["kb", "build"])
    assert result.exit_code == 0
    assert ("Search is by keywords. For search by meaning, which also works across languages, "
            "set embeddings_model under [assistant] (see the README).") in result.output


def test_assistant_setup_names_the_section_of_the_provider(env) -> None:
    _, secrets, config = env
    result = runner.invoke(cli.app, ["assistant", "setup"], input="sk-synthetic-key\n")
    assert result.exit_code == 0 and secrets.get(ANTHROPIC_KEY) == "sk-synthetic-key"
    assert f'To use it, set provider = "anthropic" under [assistant] in {config}.' \
        in result.output
    assert "sk-synthetic-key" not in result.output
