"""Where `export run` writes its file, and what it says when it cannot.

Without --out the file goes into the folder the command is run from. In the container
that is the data folder, which the host sees. Anywhere else, a folder that cannot be
written gets one line that names --out. All data here is synthetic.
"""

from __future__ import annotations

import errno
import os
import shutil
from pathlib import Path

import pytest

from rentalkit.services import exports
from tests.fakes import make_reservation
from tests.unit.exports_harness import EXAMPLES, command_line, flat, run

ROOT = Path(__file__).resolve().parents[2]
# The owner of a folder is refused nothing when the tests run as root.
needs_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")
ELSEWHERE = "Give --out <path>: a file in a folder that is there and that you may write to."


def tight(text: str) -> str:
    """Text without any blank: the terminal breaks a long path where it likes."""
    return "".join(text.split())


@pytest.fixture
def base(tmp_path, monkeypatch) -> Path:
    """The command line with the example profiles and one stay of two from a country the
    booking names, so that the statistics file is ready without anybody registered."""
    found = command_line(tmp_path, monkeypatch, [
        make_reservation("1", "HMSYNTH001", adults=2, country="DE")])
    shutil.copytree(EXAMPLES, found / "exports")
    return found


@needs_permissions
def test_a_folder_that_cannot_be_written_gets_one_line_that_names_out(base, monkeypatch) -> None:
    locked = base / "locked"
    locked.mkdir()
    locked.chmod(0o555)
    monkeypatch.chdir(locked)
    try:
        refused = run("export", "run", "statistics-example", "--month", "2027-03")
    finally:
        locked.chmod(0o755)
    assert refused.exit_code == 1 and isinstance(refused.exception, SystemExit), \
        "an error line and exit code 1, not an exception that got through"
    text = flat(refused.output)
    assert ("error: cannot write arrivals_2027-03.json into the folder this command was run "
            f"from: Permission denied. {ELSEWHERE}") in text
    assert "Errno" not in text and "Traceback" not in text
    assert not list(locked.iterdir())

    target = base / "work" / "arrivals.json"
    written = run("export", "run", "statistics-example", "--month", "2027-03",
                  "--out", str(target))
    assert written.exit_code == 0 and target.is_file(), "the option the line names works"


def test_a_read_only_filesystem_gets_the_same_line_with_its_own_reason(base, monkeypatch) -> None:
    # What the top of a container with a read-only filesystem answers, whoever asks:
    # put in the place of the writing, since no test can mount such a filesystem.
    def read_only(result, path, store):
        raise OSError(errno.EROFS, os.strerror(errno.EROFS), str(path))

    monkeypatch.setattr(exports, "write_export", read_only)
    refused = run("export", "run", "statistics-example", "--month", "2027-03")
    assert refused.exit_code == 1 and isinstance(refused.exception, SystemExit)
    text = flat(refused.output)
    assert ("error: cannot write arrivals_2027-03.json into the folder this command was run "
            f"from: {os.strerror(errno.EROFS)}. {ELSEWHERE}") in text
    assert "Errno" not in text and "Traceback" not in text


def test_a_place_given_with_out_that_cannot_be_written_is_named_with_the_reason(base) -> None:
    nowhere = base / "no-such-folder" / "x.json"
    for target, why in ((nowhere, "No such file or directory"),
                        (base / "exports", "Is a directory")):
        refused = run("export", "run", "statistics-example", "--month", "2027-03",
                      "--out", str(target))
        assert refused.exit_code == 1 and isinstance(refused.exception, SystemExit), target
        assert tight(f"error: cannot write {target}: {why}. {ELSEWHERE}") in \
            tight(refused.output)
        assert "Errno" not in refused.output and "Traceback" not in refused.output
        assert "the folder this command was run from" not in flat(refused.output), \
            "a place was named: it is that place which could not be written"
    assert not nowhere.exists() and not list((base / "work").iterdir())


def test_the_image_runs_its_commands_in_the_data_folder() -> None:
    """The container's filesystem is read-only but for /data and /tmp: a command that is
    given no path writes into the folder it runs in, so that has to be /data."""
    lines = (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    final = lines[max(i for i, line in enumerate(lines) if line.startswith("FROM ")):]
    made = final.index("RUN mkdir -p /data && chown 1000:1000 /data")
    user, work, volume = (final.index(line) for line in
                          ("USER 1000:1000", "WORKDIR /data", "VOLUME /data"))
    assert made < user, "made as root, for the user the image runs as"
    assert made < volume and work < volume, \
        "what is done to a folder after it is declared a volume is thrown away"
    assert [line for line in final if line.startswith("WORKDIR")] == ["WORKDIR /data"]
    compose = (ROOT / "deploy" / "nas" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "- ./data:/data" in compose and "read_only: true" in compose
    assert "working_dir" not in compose, "nothing takes the commands elsewhere"
    readme = flat((ROOT / "README.md").read_text(encoding="utf-8"))
    assert ("A command runs in `/data`, so a file it writes without a folder in its name, such "
            "as the file of `... export run`, lands in `deploy/nas/data/` on the host; an "
            "export file can also be downloaded from the *Exports* page.") in readme
