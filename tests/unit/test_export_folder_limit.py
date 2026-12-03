"""Listing the exports folder reads a bounded amount of profile text.

Every profile is read in full each time the profiles are listed: on the Exports page, by
`export list`, and on the Guests pages while the config names no country. With a limit
for one profile only, a bundle of sixty profiles near that limit made each of these take
seconds and more than a gigabyte of memory. The profiles are now read in the order of
their names up to a limit for all of them together, and the list says how many files it
did not read. A profile that is asked for by name is still read. All data here is
synthetic.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rentalkit.services import exports
from tests.unit.exports_harness import DAILY_COUNT, browser, command_line, flat, run

NAMES = ["a", "b", "c", "d", "e"]


def unread(folder: Path, count: int) -> str:
    return (f"{count} more file(s) in {folder} were not read: the profiles there are larger "
            "than 0 MB together. Move the ones you do not use out of that folder")


def filled(folder: Path) -> Path:
    """An exports folder with five profiles of the same size."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in NAMES:
        (folder / f"{name}.toml").write_text(DAILY_COUNT)
    return folder


@pytest.fixture(autouse=True)
def room_for_three(monkeypatch) -> None:
    assert exports.MAX_FOLDER_BYTES == 5_000_000, "five profiles of the largest size"
    monkeypatch.setattr(exports, "MAX_FOLDER_BYTES", 3 * len(DAILY_COUNT.encode()) + 10)


def test_the_profiles_are_read_in_the_order_of_their_names_up_to_the_limit(tmp_path) -> None:
    folder = filled(tmp_path / "exports")
    good, problems = exports.find_profiles(folder)
    assert [profile.name for profile in good] == ["a", "b", "c"]
    assert problems == [unread(folder, 2)]
    assert exports.get_profile(folder, "e").name == "e", "asked for by name, it is read"

    (folder / "d.toml").unlink()
    (folder / "e.toml").unlink()
    assert exports.find_profiles(folder) == (good, []), "three fit, and nothing is said"


def test_a_file_that_is_refused_unread_takes_no_room(tmp_path, monkeypatch) -> None:
    folder = filled(tmp_path / "exports")
    monkeypatch.setattr(exports, "MAX_PROFILE_BYTES", len(DAILY_COUNT.encode()) + 10)
    # Too large to be a profile: it is refused by its size and never read.
    (folder / "0-huge.toml").write_text(DAILY_COUNT + "# " + "x" * 5000 + "\n")
    good, problems = exports.find_profiles(folder)
    assert [profile.name for profile in good] == ["a", "b", "c"]
    assert len(problems) == 2 and "0-huge.toml is larger than" in problems[0]
    assert problems[1] == unread(folder, 2)


def test_export_list_and_the_exports_page_say_how_many_were_not_read(
    tmp_path, monkeypatch
) -> None:
    base = command_line(tmp_path, monkeypatch)
    folder = filled(base / "exports")
    listed = run("export", "list")
    text = flat(listed.output)
    assert listed.exit_code == 0
    assert f"not usable: {unread(folder, 2)}" in text
    assert "│ c " in text and "│ d " not in text

    web = browser(tmp_path / "web", monkeypatch)
    filled(web.folder)
    page = web.client.get("/exports")
    assert page.status_code == 200
    assert unread(web.folder, 2) in web.notices()
    assert "<h2>c</h2>" in page.text and "<h2>d</h2>" not in page.text
