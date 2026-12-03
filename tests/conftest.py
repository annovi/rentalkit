from __future__ import annotations

import pytest

from rentalkit.config import Config
from rentalkit.secrets import MemorySecrets
from rentalkit.store import Store


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--live", action="store_true", default=False,
                     help="run read-only smoke tests against the real configured account")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--live"):
        return
    skip = pytest.mark.skip(reason="live test: run with --live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def no_name_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test asks a real name server. A host name in a link leads to no address here,
    which the link check lets through (see `unsafe_link`); a test that is about the
    look-up puts its own answers in this place."""
    monkeypatch.setattr("rentalkit.backends.http.resolve_host", lambda host: [])


@pytest.fixture
def secrets() -> MemorySecrets:
    return MemorySecrets()


@pytest.fixture
def store() -> Store:
    return Store(":memory:")


@pytest.fixture
def config(tmp_path) -> Config:
    return Config(
        docs_dir=tmp_path / "docs",
        db_path=tmp_path / "data" / "rentalkit.db",
        templates_dir=tmp_path / "templates",
    )
