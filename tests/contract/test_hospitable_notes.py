"""The notes of the Hospitable adapter are read by the owner (`rentalkit backend info`,
the Backend page): each of them must say what this package does.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from typer.testing import CliRunner

from rentalkit import cli, store
from rentalkit.backends import hospitable
from rentalkit.backends.hospitable import HospitableBackend

from .harness import HospitableHarness

runner = CliRunner()


@pytest.fixture
def notes() -> dict[str, str]:
    return HospitableHarness().backend().capabilities().notes


def test_the_note_on_sending_says_what_happens_to_a_reply_that_does_not_show(notes) -> None:
    note = notes["send_messages"]
    assert "taken away" not in note, "a reply that does not show is kept and marked"
    assert ("it is shown at once as it was sent, and the platform's own copy takes its place "
            "at a later sync") in note
    assert ("One that the conversation still does not show at a sync five minutes or more "
            "after it was sent is marked as possibly not delivered") in note
    assert ("and so is one whose conversation could not be read for a day; the mark is shown "
            "for a week and then the reply is dropped") in note
    assert "a week after it was sent" not in note, "the week counts from the mark"
    # What the store does. Whoever changes these changes the note with them.
    assert timedelta(minutes=5) == store.PENDING_GRACE
    assert timedelta(days=7) == store.PENDING_KEPT
    assert timedelta(days=1) == store.UNREAD_GRACE


def test_no_note_states_how_long_a_link_works(notes) -> None:
    """The published description does not say it."""
    for text in (*notes.values(), HospitableBackend.list_messages.__doc__ or "",
                 hospitable.__doc__ or ""):
        assert "short-lived" not in text and "short time" not in text
    assert ("The description does not say how long a link works, so a stored link is not "
            "relied on: a download always follows a fresh reading of the conversation."
            ) in notes["attachments"]
    assert "a stored link cannot be relied on" in " ".join(
        (HospitableBackend.list_messages.__doc__ or "").split())


def test_the_note_on_reading_names_the_third_reading(notes) -> None:
    assert ("a third reading within the minute is not sent: the error says how many seconds "
            "are left") in notes["read_messages"]


def test_the_note_on_rule_sets_says_that_they_are_listed_and_deleted_only_there(notes) -> None:
    """They are not part of the published API: nothing here lists or deletes them."""
    assert notes["price_rules"] == (
        "Rule-sets made in Hospitable's calendar change the price of their dates by a "
        "percentage and can be listed and deleted only there: they are not part of the "
        "public API.")
    assert not any("rule" in name.lower() for name in dir(HospitableBackend))


def test_backend_info_prints_the_notes_as_they_are(tmp_path, monkeypatch, notes) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "hospitable"\ndocs_dir = "{tmp_path}/docs"\n'
        f'db_path = "{tmp_path}/db/r.db"\ntemplates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "2000")
    monkeypatch.chdir(tmp_path)
    h = HospitableHarness()
    backend = h.backend()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: h.secrets)
    result = runner.invoke(cli.app, ["backend", "info"])
    assert result.exit_code == 0
    shown = " ".join(result.output.split())
    for name in ("send_messages", "attachments", "read_messages", "calendar_defaults",
                 "price_rules"):
        assert " ".join(notes[name].split()) in shown
