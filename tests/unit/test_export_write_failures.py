"""An exports folder that cannot be written is one sentence, not a stack trace.

On a home server the folder may belong to another user than the one rentalkit runs as, or
sit on a read-only mount. Installing profiles and saving a value then say which file could
not be written, where and why; they leave no half-written file behind, and what can be
seen beforehand stops the install before anything is written. All data here is synthetic.
"""

from __future__ import annotations

import errno
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from rentalkit.errors import RentalkitError
from rentalkit.services import exports
from tests.unit.exports_harness import (
    EXAMPLES,
    browser,
    command_line,
    example_files,
    flat,
    run,
)

# The owner of a folder is refused nothing when the tests run as root.
needs_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")
DENIED = "Permission denied. Nothing was installed."
CHECK = "Check that the user rentalkit runs as may write to that folder"


def names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


@pytest.fixture
def read_only(tmp_path) -> Iterator[Path]:
    """An exports folder that holds the examples and cannot be written."""
    folder = tmp_path / "exports"
    shutil.copytree(EXAMPLES, folder)
    folder.chmod(0o500)
    yield folder
    folder.chmod(0o700)


@pytest.fixture
def locked(tmp_path) -> Iterator[Path]:
    """An exports folder that holds the examples and may not even be entered: the folder
    is made for its owner only, so this is what another user finds."""
    folder = tmp_path / "exports"
    shutil.copytree(EXAMPLES, folder)
    folder.chmod(0o000)
    yield folder
    folder.chmod(0o700)


@needs_permissions
def test_installing_into_a_folder_that_cannot_be_written_is_one_sentence(read_only) -> None:
    before = {path.name: path.read_bytes() for path in read_only.iterdir()}
    with pytest.raises(RentalkitError) as refused:
        exports.install_files(example_files(), read_only, replace=True)
    assert str(refused.value) == (
        f"cannot write countries-example.csv into the exports folder {read_only}: {DENIED} "
        f"{CHECK}, then install again.")
    assert {path.name: path.read_bytes() for path in read_only.iterdir()} == before


@needs_permissions
def test_saving_a_value_into_a_folder_that_cannot_be_written_is_one_sentence(read_only) -> None:
    path = read_only / "statistics-example.toml"
    before = path.read_bytes()
    with pytest.raises(RentalkitError) as refused:
        exports.set_value(path, "property_code", "X1")
    assert str(refused.value) == (
        f"cannot write statistics-example.toml into the exports folder {read_only}: Permission "
        f"denied. The value was not saved. {CHECK}.")
    assert path.read_bytes() == before and names(read_only) == sorted(example_files())


@needs_permissions
def test_a_folder_that_may_not_be_entered_is_one_sentence_too(locked) -> None:
    look = f"cannot look into the exports folder {locked}: Permission denied."
    may = "Check that the user rentalkit runs as may read and write that folder"
    with pytest.raises(RentalkitError) as refused:
        exports.install_files(example_files(), locked, replace=True)
    assert str(refused.value) == f"{look} Nothing was installed. {may}, then install again."
    with pytest.raises(RentalkitError) as refused:
        exports.get_profile(locked, "statistics-example")
    assert str(refused.value) == f"{look} {may}."

    # The list does not come out empty, as if nothing were installed: it says why.
    good, problems = exports.find_profiles(locked)
    assert good == [] and len(problems) == 1
    assert problems[0].startswith(f"cannot read the exports folder {locked}: ")


def test_an_exports_folder_that_is_a_file_is_said_so(tmp_path) -> None:
    target = tmp_path / "exports"
    target.write_text("not a folder")
    with pytest.raises(RentalkitError) as refused:
        exports.install_files(example_files(), target)
    assert str(refused.value) == (
        f"cannot create the exports folder {target}: a file of that name is in the way. "
        "Nothing was installed. Move the file away, or name another folder as exports_dir in "
        "the config.")
    assert target.read_text() == "not a folder"

    below = target / "deeper"
    with pytest.raises(RentalkitError, match="cannot create the exports folder .*deeper: "):
        exports.install_files(example_files(), below)


def test_a_folder_in_the_way_stops_the_install_before_anything_is_written(tmp_path) -> None:
    target = tmp_path / "exports"
    (target / "towns-example.csv").mkdir(parents=True)
    with pytest.raises(RentalkitError) as refused:
        exports.install_files(example_files(), target)
    assert str(refused.value) == (
        f"cannot write towns-example.csv into the exports folder {target}: a folder of that "
        "name is in the way. Nothing was installed. Move the folder away, then install again.")
    assert names(target) == ["towns-example.csv"], "not one file of the bundle, no .new file"


def test_a_write_that_fails_half_way_leaves_no_temporary_file_and_says_how_far_it_got(
    tmp_path, monkeypatch
) -> None:
    target = tmp_path / "exports"
    replace = os.replace

    def full(source, destination):
        if str(destination).endswith("register-example.toml"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", full)
    with pytest.raises(RentalkitError) as refused:
        exports.install_files(example_files(), target)
    assert str(refused.value) == (
        f"cannot write register-example.toml into the exports folder {target}: No space left "
        f"on device. 2 file(s) of the bundle were written before that. {CHECK}, then install "
        "again.")
    assert names(target) == ["countries-example.csv", "origins-example.csv"], \
        "what was written is whole, and the temporary file is gone"

    monkeypatch.setattr(os, "replace", replace)
    again = exports.install_files(example_files(), target)
    assert again.installed == ["register-example", "statistics-example"], \
        "installing again finishes the job"


@needs_permissions
def test_the_command_line_prints_one_error_line(tmp_path, monkeypatch) -> None:
    base = command_line(tmp_path, monkeypatch)
    folder = base / "exports"
    shutil.copytree(EXAMPLES, folder)
    folder.chmod(0o500)
    try:
        installed = run("export", "install", str(EXAMPLES), "--replace")
        saved = run("export", "set", "statistics-example", "property_code", "X1")
    finally:
        folder.chmod(0o700)
    for failed, what, outcome in (
        (installed, "countries-example.csv", "Nothing was installed."),
        (saved, "statistics-example.toml", "The value was not saved."),
    ):
        text = flat(failed.output)
        assert failed.exit_code == 1 and isinstance(failed.exception, SystemExit), \
            "an error line and exit code 1, not an exception that got through"
        assert f"error: cannot write {what} into the exports folder" in text
        assert f"Permission denied. {outcome}" in text and "Traceback" not in text
    assert names(folder) == sorted(example_files())


@needs_permissions
def test_the_exports_page_answers_with_the_error_page(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch)
    shutil.copytree(EXAMPLES, web.folder)
    needs = web.folder / "statistics-example.toml"
    needs.write_text(needs.read_text().replace('"EXAMPLE-0001"', '""'))
    web.folder.chmod(0o500)
    try:
        installed = web.install(example_files(), replace=True)
        saved = web.post("/exports/value", profile="statistics-example", name="property_code",
                         value="X1")
    finally:
        web.folder.chmod(0o700)
    for answer, what in ((installed, "countries-example.csv"), (saved, "statistics-example.toml")):
        assert answer.status_code == 400, "the error page, not a bare Internal Server Error"
        text = flat(answer.text)
        assert f"cannot write {what} into the exports folder" in text
        assert "Permission denied" in text and "Traceback" not in text
        assert '<a href="/exports">Back to Exports</a>' in text


@needs_permissions
def test_a_folder_that_may_not_be_entered_on_both_surfaces(tmp_path, monkeypatch) -> None:
    base = command_line(tmp_path, monkeypatch)
    folder = base / "exports"
    shutil.copytree(EXAMPLES, folder)
    web = browser(tmp_path / "web", monkeypatch)
    shutil.copytree(EXAMPLES, web.folder)
    folder.chmod(0o000)
    web.folder.chmod(0o000)
    try:
        saved = run("export", "set", "statistics-example", "property_code", "X1")
        written = run("export", "run", "statistics-example", "--month", "2027-03")
        installed = run("export", "install", str(EXAMPLES), "--replace")
        listed = run("export", "list")
        posted = web.post("/exports/value", profile="statistics-example",
                          name="property_code", value="X1")
        uploaded = web.install(example_files(), replace=True)
        page = web.client.get("/exports")
    finally:
        folder.chmod(0o700)
        web.folder.chmod(0o700)
    for failed in (saved, written, installed):
        text = flat(failed.output)
        assert failed.exit_code == 1 and isinstance(failed.exception, SystemExit), text
        assert "error: cannot look into the exports folder" in text
        assert "Permission denied." in text and "Traceback" not in text
    assert listed.exit_code == 0 and "No usable export profile" in flat(listed.output)
    assert "not usable: cannot read the exports folder" in flat(listed.output)
    for answer in (posted, uploaded):
        assert answer.status_code == 400, "the error page, not a bare Internal Server Error"
        assert "cannot look into the exports folder" in flat(answer.text)
        assert '<a href="/exports">Back to Exports</a>' in answer.text
    assert page.status_code == 200 and "cannot read the exports folder" in page.text
