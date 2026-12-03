"""The write test of the spikes (`spikes/spike.py s4 --write-test`) on a platform that
applies a calendar write in the background: a reading right after a write may still show
the old price, so the spike reads again for as long as a price write is given to show,
and it does not send the owner to repair a price that is on its way.

Nothing is asked from a platform and nothing is written to disk. No sleeping: the pauses
are collected.
"""

from __future__ import annotations

import argparse
import importlib.util
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from rentalkit.config import Config
from rentalkit.models import PriceRange
from tests.fakes import FakeBackend

ROOT = Path(__file__).resolve().parents[2]
ALARM = "THE ORIGINAL PRICE WAS NOT RESTORED"


@pytest.fixture
def spike(monkeypatch):
    spec = importlib.util.spec_from_file_location("rentalkit_spike", ROOT / "spikes" / "spike.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # The raw calls go to a platform and their answers to a file: neither in a test.
    monkeypatch.setattr(module, "raw", lambda backend, what, rid="", **extra: {})
    monkeypatch.setattr(module, "dump", lambda backend, name, data: Path("not-written"))
    monkeypatch.setattr(module, "limits", lambda backend: "(not asked)")
    monkeypatch.setattr("builtins.input", lambda prompt="": "write")
    return module


class Background(FakeBackend):
    """A platform that takes a write and shows it only after `late` more readings."""

    def __init__(self, late: int, *, settle: int = 60) -> None:
        super().__init__(write_settle_seconds=settle)
        self.late = late

    def set_prices(self, ranges: list[PriceRange]) -> None:
        self.stale_reads = self.late
        super().set_prices(ranges)


def run(spike, capsys, backend: FakeBackend) -> tuple[str, list[float], Decimal]:
    """The spike's output, the pauses it made and the price the date holds at the end."""
    config = Config()
    today = config.today()
    backend.set_calendar(today, today + timedelta(days=400), "100.00")
    pauses: list[float] = []
    spike.s4({"backend": backend, "config": config, "sleep": pauses.append},
             argparse.Namespace(write_test=True))
    target = today + timedelta(days=345)
    backend.stale_reads, backend._stale = 0, None
    (held,) = backend.get_calendar(target, target)
    assert held.price is not None
    return capsys.readouterr().out, pauses, held.price


def test_a_write_that_shows_after_a_few_readings_is_waited_for(spike, capsys) -> None:
    backend = Background(late=2)
    output, pauses, held = run(spike, capsys, backend)
    assert [str(r.price) for write in backend.price_writes for r in write] == ["101.00", "100.00"]
    assert held == Decimal("100.00"), "the calendar ends at the original price"
    assert "read back after 5 s: price 101.00 (expected 101.00), min stay 2" in output
    assert "restored after 5 s: price 100.00 (original 100.00)" in output
    assert ALARM not in output and "by hand" not in output
    assert pauses == [2.0, 3.0, 2.0, 3.0], "the pauses of a price write"
    assert "fake applies a write in the background" in output, "said before the wait"


def test_a_write_that_does_not_show_in_time_is_not_called_a_failure(spike, capsys) -> None:
    """Both writes were taken. Nothing tells the owner to change a live price at once."""
    backend = Background(late=100)
    output, pauses, held = run(spike, capsys, backend)
    assert held == Decimal("100.00")
    assert sum(pauses) == 60.0, "the restore is not waited for: its reading proves nothing"
    assert ("not visible yet after 60 s: the calendar shows price 100.00, the write asked "
            "for 101.00") in output
    assert ALARM not in output and "Fix it by hand now" not in output
    assert "does not prove" in output and "in a few minutes" in output
    assert "rentalkit prices show --from" in output


def test_a_restore_that_does_not_show_in_time_says_to_look_again(spike, capsys) -> None:
    class SlowAtTheEnd(Background):
        def set_prices(self, ranges: list[PriceRange]) -> None:
            self.late = 0 if not self.price_writes else 100
            super().set_prices(ranges)

    backend = SlowAtTheEnd(late=0)
    output, pauses, held = run(spike, capsys, backend)
    assert held == Decimal("100.00"), "the restore was taken"
    assert "read back: price 101.00 (expected 101.00), min stay 2" in output
    assert ("the original price was written back, but it is not visible yet after 60 s (the "
            "calendar shows 101.00)") in output
    assert "in a few minutes" in output and "rentalkit prices show --from" in output
    assert ALARM not in output and "Fix it by hand now" not in output
    assert sum(pauses) == 60.0


def test_on_a_platform_that_writes_at_once_nothing_waits(spike, capsys) -> None:
    backend = FakeBackend()
    output, pauses, held = run(spike, capsys, backend)
    assert pauses == [] and held == Decimal("100.00")
    assert "read back: price 101.00 (expected 101.00), min stay 2" in output
    assert "restored: price 100.00 (original 100.00)" in output
    assert ALARM not in output and "background" not in output


def test_on_a_platform_that_writes_at_once_a_lost_restore_is_still_an_alarm(
        spike, capsys) -> None:
    class DropsTheRestore(FakeBackend):
        def set_prices(self, ranges: list[PriceRange]) -> None:
            self.ignore_writes = bool(self.price_writes)
            super().set_prices(ranges)

    output, pauses, held = run(spike, capsys, DropsTheRestore())
    assert pauses == [] and held == Decimal("101.00")
    assert "restored: price 101.00 (original 100.00)" in output
    assert f"!!! {ALARM}. Fix it by hand now." in output
