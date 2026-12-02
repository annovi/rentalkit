"""Read-only smoke tests against the real configured account.

Skipped unless pytest is run with --live. They use the real config file and the real
secret store, never write anything remote, and assert on shapes only, so no guest data
ends up in the test output.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from rentalkit.backends.factory import build_backend
from rentalkit.config import load_config
from rentalkit.secrets import default_secrets

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def live():
    config = load_config()
    return config, build_backend(config, default_secrets())


def test_credentials_are_valid(live) -> None:
    _, backend = live
    status = backend.check_auth()
    assert status.ok, status.detail


def test_units_are_visible(live) -> None:
    _, backend = live
    assert backend.list_units()


def test_reservations_can_be_read(live) -> None:
    config, backend = live
    today = config.today()
    rows = backend.list_reservations(today - timedelta(days=90), today + timedelta(days=180))
    assert all(r.backend == backend.name and r.departure >= r.arrival for r in rows)


def test_calendar_can_be_read(live) -> None:
    config, backend = live
    today = config.today()
    days = backend.get_calendar(today, today + timedelta(days=30))
    assert all(d.price is None or d.price > 0 for d in days)
