"""A bundle that cannot be read, or checked, is one sentence and not a stack trace.

`export install` reads the bundle and copies it into a temporary folder, where it is
checked before anything is installed. A file of the bundle that the user may not read, a
bundle folder that may not be entered and a temporary folder without room all end in one
error line that says what happened, and nothing is installed. All data here is synthetic.
"""

from __future__ import annotations

import errno
import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from rentalkit.errors import RentalkitError
from rentalkit.services import exports
from tests.unit.exports_harness import EXAMPLES, browser, command_line, example_files, flat, run

# The owner of a file is refused nothing when the tests run as root.
needs_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root may read anything")
READ = "Check that the user rentalkit runs as may read the bundle, then install again."
ROOM = ("Nothing was installed. Make room there, or name another folder in the environment "
        "variable TMPDIR, then install again.")


@pytest.fixture
def bundle(tmp_path) -> Iterator[Path]:
    """The examples as a bundle folder, with one code table its reader may not open."""
    folder = tmp_path / "bundle"
    shutil.copytree(EXAMPLES, folder)
    (folder / "towns-example.csv").chmod(0o000)
    yield folder
    folder.chmod(0o700)
    (folder / "towns-example.csv").chmod(0o600)


@needs_permissions
def test_a_file_of_the_bundle_that_may_not_be_read_is_named(bundle, tmp_path) -> None:
    target = tmp_path / "exports"
    with pytest.raises(RentalkitError) as refused:
        exports.install_profiles(bundle, target)
    assert str(refused.value) == (
        f"cannot read towns-example.csv in the bundle {bundle}: Permission denied. Nothing "
        f"was installed. {READ}")
    assert not target.exists(), "nothing was installed, not even the folder"


@needs_permissions
def test_a_bundle_folder_that_may_not_be_entered_is_one_sentence(bundle, tmp_path) -> None:
    bundle.chmod(0o400)  # its files can be listed and not opened
    with pytest.raises(RentalkitError) as refused:
        exports.install_profiles(bundle, tmp_path / "exports")
    # Python 3.12 says that the files may not be looked at; later versions take a file
    # that cannot be looked at for one that is not there.
    assert str(refused.value) in (
        f"cannot read the bundle {bundle}: Permission denied. Nothing was installed. {READ}",
        f"no profile (.toml) or code table (.csv) found in {bundle}")
    assert not (tmp_path / "exports").exists()


@needs_permissions
def test_a_single_file_that_may_not_be_read_is_one_sentence(bundle, tmp_path) -> None:
    table = bundle / "towns-example.csv"
    with pytest.raises(RentalkitError) as refused:
        exports.install_profiles(table, tmp_path / "exports")
    assert str(refused.value) == (
        f"cannot read the bundle {table}: Permission denied. Nothing was installed. {READ}")


@needs_permissions
def test_export_install_prints_one_error_line_for_it(bundle, tmp_path, monkeypatch) -> None:
    base = command_line(tmp_path, monkeypatch)
    failed = run("export", "install", str(bundle))
    text = flat(failed.output)
    assert failed.exit_code == 1 and isinstance(failed.exception, SystemExit), \
        "an error line and exit code 1, not an exception that got through"
    assert "error: cannot read towns-example.csv in the bundle" in text
    assert "Permission denied. Nothing was installed." in text and "Traceback" not in text
    assert not (base / "exports").exists()


@needs_permissions
def test_a_temporary_folder_that_cannot_be_written_is_one_sentence(tmp_path, monkeypatch) -> None:
    target = tmp_path / "exports"
    closed = tmp_path / "closed"
    closed.mkdir(mode=0o500)
    monkeypatch.setattr(tempfile, "tempdir", str(closed))
    try:
        with pytest.raises(RentalkitError) as refused:
            exports.install_files(example_files(), target)
        web = browser(tmp_path / "web", monkeypatch)
        answer = web.install(example_files())
    finally:
        closed.chmod(0o700)
    assert str(refused.value) == (
        "cannot check the bundle: the folder for temporary files cannot be written "
        f"(Permission denied). {ROOM}")
    assert not target.exists()
    assert answer.status_code == 400, "the error page, not a bare Internal Server Error"
    assert "cannot check the bundle: the folder for temporary files cannot be written" \
        in flat(answer.text)
    assert '<a href="/exports">Back to Exports</a>' in answer.text


def test_a_temporary_folder_without_room_is_one_sentence(tmp_path, monkeypatch) -> None:
    target = tmp_path / "exports"
    room = tmp_path / "room"
    room.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(room))
    write = Path.write_bytes

    def full(path: Path, data: bytes) -> int:
        if path.parent.parent == room and path.name == "towns-example.csv":
            raise OSError(errno.ENOSPC, "No space left on device")
        return write(path, data)

    monkeypatch.setattr(Path, "write_bytes", full)
    with pytest.raises(RentalkitError) as refused:
        exports.install_files(example_files(), target)
    assert str(refused.value) == (
        f"cannot check the bundle: the folder for temporary files {room} cannot be written "
        f"(No space left on device). {ROOM}")
    assert not target.exists() and list(room.iterdir()) == [], \
        "nothing was installed and the temporary copy is gone"
