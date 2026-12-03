"""A file a command is told to write with --out: what it says when it cannot, and who
may read the one that holds text from guest conversations.

`export run` has its own tests (test_export_run_file.py). All data here is synthetic.
"""

from __future__ import annotations

import os
import stat
from datetime import date
from pathlib import Path

import pytest

from tests.fakes import make_reservation
from tests.unit.exports_harness import command_line, flat, run

ROOT = Path(__file__).resolve().parents[2]
# The owner of a folder is refused nothing when the tests run as root.
needs_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")
ELSEWHERE = "Give --out <path>: a file in a folder that is there and that you may write to."
ARRIVAL = date(2027, 3, 10)


@pytest.fixture
def locked(tmp_path, monkeypatch):
    """The command line with one stay stored, and a folder nobody may write into."""
    base = command_line(tmp_path, monkeypatch, [
        make_reservation("1", "HMSYNTH001", arrival=ARRIVAL, departure=date(2027, 3, 14))])
    folder = base / "locked"
    folder.mkdir()
    folder.chmod(0o555)
    yield folder
    folder.chmod(0o755)


def refused_with_one_line(result, target: Path) -> None:
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), \
        "an error line and exit code 1, not an exception that got through"
    text = flat(result.output)
    assert "error: cannot write" in text and f"Permission denied. {ELSEWHERE}" in text
    assert "Errno" not in text and "Traceback" not in text
    assert not target.exists()


@needs_permissions
def test_kb_topics_says_in_one_line_that_its_file_cannot_be_written(locked) -> None:
    target = locked / "faq-draft.md"
    refused_with_one_line(run("kb", "topics", "--out", str(target)), target)


@needs_permissions
@pytest.mark.parametrize("form", [[], ["--json"]])
def test_invoices_export_says_in_one_line_that_its_file_cannot_be_written(locked, form) -> None:
    target = locked / "invoices.csv"
    refused_with_one_line(
        run("invoices", "export", "--from", str(ARRIVAL), "--to", str(ARRIVAL),
            "--out", str(target), *form), target)


def test_the_topics_file_is_for_its_owner_only_also_when_it_was_there_before(
        tmp_path, monkeypatch) -> None:
    base = command_line(tmp_path, monkeypatch)
    target = base / "topics.md"
    target.write_text("an older draft\n")
    target.chmod(0o644)
    made: list[int] = []
    real = os.open

    def watched(path, flags, mode=0o777, **more):
        if Path(path) == target:
            made.append(mode)
        return real(path, flags, mode, **more)

    monkeypatch.setattr(os, "open", watched)
    written = run("kb", "topics", "--out", str(target))
    assert written.exit_code == 0, written.output
    assert made == [0o600], "made for the owner alone, not closed to the others afterwards"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert "an older draft" not in target.read_text()


def test_the_health_check_of_the_image_does_not_import_from_the_data_folder() -> None:
    # Commands run in /data: a plain `python -c` puts that folder first on its path.
    lines = (ROOT / "Dockerfile").read_text().splitlines()
    check = next(line for line in lines if line.strip().startswith('CMD ["python"'))
    assert check.strip().startswith('CMD ["python", "-I", "-c",')
