"""CLI behaviour: dry runs by default, typed confirmations, clean errors."""

from __future__ import annotations

import json
import shutil
import stat
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import load_config
from rentalkit.models import Attachment, Guest, Message, Sender
from rentalkit.secrets import ANTHROPIC_KEY, MemorySecrets
from rentalkit.services import assistant, assistant_local, idscan
from rentalkit.services import guests as guest_service
from rentalkit.services.idscan import Identity
from rentalkit.store import Store
from tests.fakes import JPG, PNG, FakeBackend, make_reservation

EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples" / "exports"

runner = CliRunner()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A config file in a temp dir, an in-memory secret store and a fake backend."""
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n'
    )
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "200")
    # A command that writes into the folder it is run from (`export run` without --out)
    # writes into the temp dir, where a test can see the file, and never into the checkout.
    monkeypatch.chdir(tmp_path)
    backend = FakeBackend()
    today = load_config().today()
    arrival = today + timedelta(days=10)
    backend.reservations = [
        make_reservation("1", "HMSYNTH001", arrival=arrival, departure=arrival + timedelta(days=4),
                         adults=2, children=1)
    ]
    backend.threads["1"] = [
        Message(backend="fake", id="m1", reservation_id="1", sender=Sender.guest,
                sent_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC), body="Here is my ID",
                read=False,
                attachments=[Attachment(backend="fake", message_id="m1", inline_data=PNG)]),
    ]
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    # Whether a text recogniser happens to be installed must not change a test.
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    return backend, tmp_path, arrival


def configure(tmp_path, text: str) -> None:
    """Add settings to the test configuration (top-level keys first, then sections)."""
    path = tmp_path / "config.toml"
    path.write_text(path.read_text() + text)


def talk(reservation_id: str, question: str, answer: str, day: int) -> list[Message]:
    asked = datetime(2026, 11, day, 10, 0, tzinfo=UTC)
    return [
        Message(backend="fake", id=f"q{reservation_id}", reservation_id=reservation_id,
                sender=Sender.guest, body=question, sent_at=asked),
        Message(backend="fake", id=f"a{reservation_id}", reservation_id=reservation_id,
                sender=Sender.host, body=answer, sent_at=asked + timedelta(hours=1)),
    ]


def run(*args: str, input: str | None = None):
    return runner.invoke(cli.app, list(args), input=input)


def write_csv(tmp_path, start: date, end: date, price: str = "130") -> str:
    path = tmp_path / "prices.csv"
    path.write_text(f"start_date,end_date,price,min_stay\n{start},{end},{price},3\n")
    return str(path)


def test_backend_info_shows_the_capability_table(env) -> None:
    result = run("backend", "info")
    assert result.exit_code == 0
    for name in ("set_prices", "attachments", "guest_country"):
        assert name in result.output
    assert "Active backend: fake" in result.output


def test_auth_setup_prompts_hidden_and_lists_units(env) -> None:
    backend, _, _ = env
    result = run("auth", "setup", input="super-secret-token\n")
    assert result.exit_code == 0
    assert backend.logged_in == {"token": "super-secret-token"}
    assert "super-secret-token" not in result.output, "the credential is never echoed"
    assert "Fake flat" in result.output


def test_reservations_sync_list_upcoming(env) -> None:
    assert "Synced 1 reservation" in run("reservations", "sync").output
    listed = run("reservations", "list")
    assert "HMSYNTH001" in listed.output and "Ada Example" in listed.output
    assert "HMSYNTH001" in run("reservations", "upcoming").output
    as_csv = run("reservations", "list", "--csv")
    assert as_csv.output.splitlines()[0].startswith("code,backend,backend_id,status")
    assert "HMSYNTH001,fake,1,confirmed" in as_csv.output


def test_report_monthly_csv(env) -> None:
    _, _, arrival = env
    run("reservations", "sync")
    result = run("report", "monthly", "--year", str(arrival.year), "--by-country", "--csv")
    assert result.exit_code == 0
    lines = result.output.strip().splitlines()
    assert lines[0] == ("month,bookings,arrivals,nights,guest_nights,occupancy_pct,"
                        "arrivals_DE,guest_nights_DE")
    assert len(lines) == 14 and lines[-1].startswith("total,")
    nights = sum(int(line.split(",")[3]) for line in lines[1:13])
    assert nights == int(lines[-1].split(",")[3]) > 0


def test_prices_push_is_a_dry_run_by_default(env) -> None:
    backend, tmp_path, arrival = env
    start, end = arrival + timedelta(days=30), arrival + timedelta(days=33)
    backend.set_calendar(start, end, "100")
    result = run("prices", "push", write_csv(tmp_path, start, end))
    assert result.exit_code == 0
    assert "Dry run" in result.output and "4 of 4 date(s) would change" in result.output
    assert "+30.0%" in result.output
    assert backend.price_writes == []


def test_prices_push_apply_needs_the_typed_word(env) -> None:
    backend, tmp_path, arrival = env
    start, end = arrival + timedelta(days=30), arrival + timedelta(days=33)
    backend.set_calendar(start, end, "100")
    csv_path = write_csv(tmp_path, start, end)

    refused = run("prices", "push", csv_path, "--apply", input="yes\n")
    assert refused.exit_code == 1 and "nothing was changed" in refused.output
    assert backend.price_writes == []

    applied = run("prices", "push", csv_path, "--apply", input="apply\n")
    assert applied.exit_code == 0 and "written and verified" in applied.output
    assert backend.calendar[start].price == Decimal("130") and backend.calendar[start].min_stay == 3

    again = run("prices", "push", csv_path, "--apply")
    assert "Nothing to change" in again.output and len(backend.price_writes) == 1


def test_prices_push_says_when_the_platform_took_a_write_it_does_not_show_yet(
        env, monkeypatch) -> None:
    _, tmp_path, arrival = env
    backend = FakeBackend(write_settle_seconds=0.02, price_horizon_days=400)
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    start, end = arrival + timedelta(days=30), arrival + timedelta(days=33)
    backend.set_calendar(start, end, "100")
    backend.ignore_writes = True
    csv_path = write_csv(tmp_path, start, end)
    applied = run("prices", "push", csv_path, "--apply", input="apply\n")
    assert applied.exit_code == 0, applied.output
    text = " ".join(applied.output.split())
    assert "fake took the prices and applies them in the background" in text
    assert "4 date(s) did not show the new values yet" in text and "Nothing was refused" in text
    assert f"rentalkit prices show --from {start} --to {end}" in text
    assert "written and verified" not in text

    far = write_csv(tmp_path, start, load_config().today() + timedelta(days=401))
    refused = run("prices", "push", far)
    assert refused.exit_code == 1 and "up to 400 days ahead" in refused.output
    assert len(backend.price_writes) == 1


def test_a_message_the_platform_delivers_later_is_said_to_be_handed_over(env) -> None:
    backend, _, _ = env
    backend.delivers_later = True
    run("messages", "sync")
    sent = run("messages", "send", "1", "--text", "See you soon", "--send")
    text = " ".join(sent.output.split())
    assert sent.exit_code == 0 and "Handed to fake, which delivers it in the background" in text
    assert "Sent through" not in text
    shown = " ".join(run("messages", "show", "HMSYNTH001").output.split())
    assert "See you soon" in shown and "(handed to fake, being delivered)" in shown


def test_prices_push_reports_csv_problems_without_a_stack_trace(env) -> None:
    _, tmp_path, _ = env
    path = tmp_path / "bad.csv"
    path.write_text("start_date,end_date,price\n2020-01-01,2020-01-05,9999\n")
    result = run("prices", "push", str(path))
    assert result.exit_code == 1
    assert "line 2" in result.output and "in the past" in result.output
    assert "guard rails" in result.output and "Traceback" not in result.output


def test_unsupported_feature_is_a_clear_message(env, monkeypatch) -> None:
    _, tmp_path, arrival = env
    limited = FakeBackend(set_prices=False, attachments=False)
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: limited)
    start = arrival + timedelta(days=30)
    result = run("prices", "push", write_csv(tmp_path, start, start))
    assert result.exit_code == 1
    assert "writing prices: not supported by fake" in result.output
    assert "Traceback" not in result.output
    docs = run("docs", "sync")
    assert docs.exit_code == 1 and "not supported by fake" in docs.output


def test_messages_flow(env) -> None:
    backend, tmp_path, _ = env
    synced = run("messages", "sync")
    assert "Synced 1 thread(s), 1 new message(s)" in synced.output
    assert "1 stored" in synced.output, "attachments are downloaded at the end of the sync"
    inbox = run("messages", "inbox", "--unread")
    assert "HMSYNTH001" in inbox.output and "Here is my ID" in inbox.output
    assert "Here is my ID" in run("messages", "show", "HMSYNTH001").output
    assert "welcome_en" in run("messages", "templates").output

    preview = run("messages", "send", "HMSYNTH001", "--template", "welcome_en")
    assert "Hi Ada" in preview.output and "Preview only" in preview.output
    assert backend.sent == []
    sent = run("messages", "send", "1", "--text", "See you soon", "--send")
    assert sent.exit_code == 0 and backend.sent == [("1", "See you soon")]
    both = run("messages", "send", "1", "--text", "a", "--template", "b")
    assert both.exit_code == 2

    assert "marked read on fake" in run("messages", "mark-read", "HMSYNTH001").output
    assert backend.read == ["m1"]
    assert "HMSYNTH001" not in run("messages", "inbox", "--unread").output


def test_docs_list_and_purge(env) -> None:
    _, tmp_path, _ = env
    run("messages", "sync")
    listed = run("docs", "list", "--reservation", "HMSYNTH001")
    assert "png" in listed.output and "m1" in listed.output
    assert list((tmp_path / "docs").rglob("*.png.enc"))
    assert run("docs", "purge").exit_code == 1, "retention_days is 0 and no --older-than given"
    dry = run("docs", "purge", "--older-than", "1")
    assert "Would delete 0 document(s)" in dry.output and "Dry run" in dry.output


def test_invoices_export(env) -> None:
    _, tmp_path, arrival = env
    run("reservations", "sync")
    out_file = tmp_path / "invoices.csv"
    result = run("invoices", "export", "--from", str(arrival), "--to", str(arrival), "--out",
                 str(out_file))
    assert result.exit_code == 0
    lines = out_file.read_text().splitlines()
    assert lines[0].startswith("reservation_code,backend_id,guest_name")
    assert lines[-1].endswith("total,Total,620,EUR")
    as_json = run("invoices", "export", "--from", str(arrival), "--to", str(arrival), "--json")
    assert '"kind": "cleaning"' in as_json.output


def test_sync_all_prints_counts_only(env) -> None:
    result = run("sync", "--all")
    assert result.exit_code == 0
    assert "reservations=1" in result.output and "documents_stored=1" in result.output
    assert "Ada" not in result.output and "Here is my ID" not in result.output
    store = Store(load_config().db_path)
    assert " ok " in store.get_meta("last_sync", "fake")
    assert run("sync").exit_code == 2, "--all is required"


def test_sync_all_notes_what_the_backend_cannot_do(env, monkeypatch) -> None:
    limited = FakeBackend(attachments=False)
    limited.reservations = env[0].reservations
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: limited)
    result = run("sync", "--all")
    assert result.exit_code == 0
    assert "documents skipped" in result.output and "not supported by fake" in result.output


def test_sync_reads_new_documents_and_the_owner_reviews_the_guests(env, monkeypatch) -> None:
    ada = Guest(surname="EXAMPLE", given_names="ADA", sex="F", birth_date=date(1985, 5, 5),
                nationality="DEU", document_type="passport", document_number="C01X00T47",
                document_country="DEU")
    found = Identity(guest=ada, kind="mrz", verified=True, person_key="1985-05-05")
    monkeypatch.setattr(idscan, "availability", lambda: None)
    monkeypatch.setattr(idscan, "mrz_model", lambda data_dir: "ocrb")
    monkeypatch.setattr(guest_service, "default_reader",
                        lambda config: lambda data, ext: [found])

    synced = run("sync", "--all")
    assert "documents_read=1" in synced.output and "guests_added=1" in synced.output
    assert "EXAMPLE" not in synced.output and "C01X00T47" not in synced.output

    shown = run("guests", "show", "HMSYNTH001")
    assert "EXAMPLE" in shown.output and "C01X00T47" in shown.output
    assert "read automatically" in shown.output
    again = run("guests", "scan")
    assert "Read 0 document(s)" in again.output, "a document is read once"
    assert "Read 1 document(s)" in run("guests", "scan", "--rescan",
                                       "--reservation", "HMSYNTH001").output

    assert "1 guest(s) of HMSYNTH001 marked as reviewed" in \
        run("guests", "confirm", "HMSYNTH001").output
    assert "reviewed" in run("guests", "show", "HMSYNTH001").output


def test_guests_scan_says_what_is_missing(env) -> None:
    result = run("guests", "scan")
    assert result.exit_code == 1
    assert "documents cannot be read here: no recogniser in the tests" in result.output
    note = run("sync", "--all")
    assert note.exit_code == 0 and "1 document(s) not read for guest data" in note.output


def test_guest_register_by_hand(env) -> None:
    _, _, arrival = env
    run("reservations", "sync")
    added = run("guests", "add", "HMSYNTH001", "--surname", "Example", "--given-names", "Ada",
                "--sex", "f", "--birth-date", "1985-05-05", "--nationality", "DE",
                "--document-type", "passport", "--document-number", "C01X00T47")
    assert added.exit_code == 0 and "Added guest(s) 1 to HMSYNTH001" in added.output
    assert "Added guest(s) 2, 3" in run("guests", "add", "HMSYNTH001", "--count", "2",
                                        "--nationality", "FRA").output

    listed = run("guests", "list", "--month", f"{arrival:%Y-%m}")
    assert "HMSYNTH001" in listed.output and "DEU x1, FRA x2" in listed.output
    shown = run("guests", "show", "HMSYNTH001")
    assert "Example" in shown.output and "DEU Germany" in shown.output

    edited = run("guests", "edit", "HMSYNTH001", "1", "--birth-place", "Springfield",
                 "--birth-country", "DE")
    assert "Guest 1 of HMSYNTH001 saved and marked as reviewed" in edited.output
    assert "Springfield DEU" in run("guests", "show", "HMSYNTH001").output
    assert "Guest 2 is now the lead guest" in run("guests", "lead", "HMSYNTH001", "2").output
    assert "Guest 3 removed" in run("guests", "remove", "HMSYNTH001", "3").output

    for bad, why in ((("--sex", "X"), "sex must be M, F or empty"),
                     (("--birth-date", "5 May 1985"), "birth_date"),
                     (("--nationality", "Atlantis"), "nationality")):
        refused = run("guests", "add", "HMSYNTH001", *bad)
        assert refused.exit_code == 1 and "invalid guest data" in refused.output, bad
        assert why in refused.output and "Traceback" not in refused.output
    missing = run("guests", "edit", "HMSYNTH001", "99", "--sex", "M")
    assert missing.exit_code == 1 and "no guest with id 99" in missing.output

    assert run("guests", "purge").exit_code == 1, "retention_days is 0 and no --older-than given"
    dry = run("guests", "purge", "--older-than", "30")
    assert "Would erase the personal data of 0 guest(s)" in dry.output and "Dry run" in dry.output


def test_documents_can_be_added_by_hand(env) -> None:
    _, tmp_path, _ = env
    run("reservations", "sync")
    photo = tmp_path / "passport.png"
    photo.write_bytes(PNG)
    first = run("docs", "add", "HMSYNTH001", str(photo))
    assert first.exit_code == 0 and "passport.png: stored as document 1 of HMSYNTH001" in \
        first.output
    assert "already stored" in run("docs", "add", "HMSYNTH001", str(photo)).output
    assert photo.exists(), "the file it was added from is left alone"
    stored = next((tmp_path / "docs").rglob("*.enc"))
    assert PNG not in stored.read_bytes()

    note = tmp_path / "note.txt"
    note.write_text("not a document")
    refused = run("docs", "add", "HMSYNTH001", str(note))
    assert refused.exit_code == 1 and "not a picture" in refused.output


def test_export_files_from_the_example_profiles(env) -> None:
    _, tmp_path, arrival = env
    shutil.copytree(EXAMPLES, tmp_path / "exports")
    configure(tmp_path, f'exports_dir = "{tmp_path}/exports"\n')
    run("reservations", "sync")
    listed = run("export", "list")
    assert "statistics-example" in listed.output and "register-example" in listed.output

    target = tmp_path / "arrivals.json"
    written = run("export", "run", "statistics-example", "--month", f"{arrival:%Y-%m}",
                  "--out", str(target))
    assert written.exit_code == 0, written.output
    assert "Wrote 1 record(s) for 1 reservation(s)" in written.output
    assert "the origin of 3 person(s) was assumed" in written.output
    assert json.loads(target.read_text()) == [{
        "property": "EXAMPLE-0001", "arrival": f"{arrival:%Y%m%d}",
        "departure": f"{arrival + timedelta(days=4):%Y%m%d}", "origin": "DEU", "persons": "3"}]
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert "Ada" not in target.read_text(), "a head count holds no name"

    empty = run("export", "run", "statistics-example", "--month", "2020-01")
    assert "No arrivals to export for 2020-01" in empty.output

    lines = tmp_path / "guests.txt"
    refused = run("export", "run", "register-example", "--reservation", "HMSYNTH001",
                  "--out", str(lines))
    assert refused.exit_code == 1 and not lines.exists()
    assert "left out" in refused.output and "no guest registered" in refused.output
    assert "no file was written" in refused.output

    for name in ("Ada", "Ben", "Cy"):
        run("guests", "add", "HMSYNTH001", "--surname", "Example", "--given-names", name,
            "--sex", "F", "--birth-date", "1985-05-05", "--birth-country", "DE",
            "--nationality", "DE", "--document-type", "passport",
            "--document-number", "C01X00T47", "--document-country", "DE")
    done = run("export", "run", "register-example", "--reservation", "HMSYNTH001",
               "--out", str(lines))
    assert done.exit_code == 0, done.output
    assert "Wrote 3 record(s)" in done.output and "personal data: delete it" in done.output
    rows = lines.read_bytes().split(b"\r\n")
    assert [len(row) for row in rows] == [111, 111, 111]
    assert [row[:2] for row in rows] == [b"FH", b"FM", b"FM"], "family head, then members"
    assert rows[0][2:12] == f"{arrival:%d/%m/%Y}".encode()

    unknown = run("export", "run", "nope")
    assert unknown.exit_code == 1 and "no export profile named 'nope'" in unknown.output


def test_knowledge_base_from_stored_conversations(env) -> None:
    backend, tmp_path, arrival = env
    past = load_config().today() - timedelta(days=200)
    backend.reservations += [
        make_reservation("2", "HMSYNTH002", arrival=arrival, departure=arrival + timedelta(2)),
        make_reservation("3", "HMSYNTH003", arrival=arrival, departure=arrival + timedelta(2)),
        make_reservation("4", "HMSYNTH004", arrival=past, departure=past + timedelta(days=3)),
    ]
    backend.threads["2"] = talk("2", "Is there parking near the flat?",
                                "Yes, there is free parking in the courtyard.", 3)
    backend.threads["3"] = talk("3", "Do you have parking near the flat for our car?",
                                "Yes, free parking in the courtyard behind the house.", 4)
    backend.threads["4"] = talk("4", "What is the wifi password?",
                                "It is on the card next to the router.", 5)
    backend.threads["4"][0].attachments = [
        Attachment(backend="fake", message_id="q4", inline_data=PNG)]
    run("messages", "sync")

    built = run("kb", "build")
    assert "2 answered question(s) found in 3 stored thread(s)" in built.output
    assert "Search is by keywords" in built.output

    history = run("kb", "build", "--history", "365")
    assert "Fetched 4 thread(s), 2 new message(s)" in history.output
    assert "Attachments of past stays were not downloaded" in history.output
    assert "3 answered question(s) found in 4 stored thread(s)" in history.output
    store = Store(load_config().db_path)
    assert [row.message_id for row in store.attachments("fake", ["pending"])] == [], \
        "the old document was not queued"

    found = run("kb", "search", "Where can we park the car?")
    assert "free parking in the courtyard" in found.output and "matched by keywords" in \
        found.output
    assert "wifi" not in found.output
    assert "Nothing similar among 3 answered question(s)" in \
        run("kb", "search", "Is the swimming pool heated?").output

    topics = run("kb", "topics")
    assert "Is there parking near the flat?" in topics.output and "wifi" not in topics.output
    notes = tmp_path / "topics.md"
    written = run("kb", "topics", "--out", str(notes))
    assert "Wrote 1 topic(s)" in written.output and "Asked 2 times" in notes.read_text()
    assert stat.S_IMODE(notes.stat().st_mode) == 0o600


def test_assistant_is_off_until_it_is_configured(env) -> None:
    run("messages", "sync")
    status = run("assistant", "status")
    assert status.exit_code == 0
    assert "off" in status.output and "never: it only drafts, you send" in status.output
    refused = run("assistant", "draft", "HMSYNTH001")
    assert refused.exit_code == 1 and "assistant is off" in refused.output


def test_assistant_drafts_and_never_sends(env, monkeypatch) -> None:
    backend, tmp_path, _ = env
    configure(tmp_path, f'\n[assistant]\nprovider = "local"\nmodel = "test-model"\n'
                        f'house_info = "{tmp_path}/house_info.md"\n')
    run("messages", "sync")
    asked: list[str] = []

    def generate(system: str, user: str) -> str:
        asked.append(user)
        return "Hi Ada, thank you. Check-in is [TO CHECK: time]."

    monkeypatch.setattr(assistant, "generator", lambda config, secrets: (generate, "test-model"))
    drafted = run("assistant", "draft", "HMSYNTH001")
    assert drafted.exit_code == 0, drafted.output
    assert "Hi Ada, thank you." in drafted.output and "not sent" in drafted.output
    assert "Nothing was sent" in drafted.output and "1 [TO CHECK: ...] note(s)" in drafted.output
    assert "no house information file" in drafted.output
    assert backend.sent == [] and "Here is my ID" in asked[0]
    store = Store(load_config().db_path)
    record = store.audit_log()[0]
    assert record["action"] == "assistant.draft" and "Hi Ada" not in str(record), \
        "the audit log holds sizes, not text"

    unsent = run("messages", "send", "HMSYNTH001", "--text",
                 "Check-in is [TO CHECK: time].", "--send")
    assert unsent.exit_code == 1 and backend.sent == [], "an unfinished draft cannot be sent"

    monkeypatch.setattr(assistant_local, "models", lambda base_url, timeout=5: ["other-model"])
    status = run("assistant", "status", "--check")
    assert "the local model server at http://127.0.0.1:11434/v1" in status.output
    assert "offers: other-model" in status.output
    assert "it has no model named test-model" in status.output


def test_assistant_key_is_stored_hidden(env) -> None:
    stored = run("assistant", "setup", input="sk-synthetic-key\n")
    assert stored.exit_code == 0 and "Anthropic API key stored" in stored.output
    assert "sk-synthetic-key" not in stored.output, "the key is never echoed"
    assert 'provider = "anthropic"' in stored.output, "says how to switch it on"
    assert cli.default_secrets().get(ANTHROPIC_KEY) == "sk-synthetic-key"
    assert "removed" in run("assistant", "setup", "--remove").output
    assert cli.default_secrets().get(ANTHROPIC_KEY) is None
    assert run("assistant", "setup", input="\n").exit_code == 1


def test_export_profiles_are_installed_and_set_up_from_the_command_line(env) -> None:
    _, tmp_path, arrival = env
    configure(tmp_path, f'exports_dir = "{tmp_path}/exports"\n')
    run("reservations", "sync")
    nothing = run("export", "list")
    assert nothing.exit_code == 0 and "No export profile is installed yet" in nothing.output
    assert "export install" in nothing.output
    unknown = run("export", "run", "statistics-example")
    assert unknown.exit_code == 1 and "none is installed" in " ".join(unknown.output.split())

    bundle = tmp_path / "bundle" / "exports"
    shutil.copytree(EXAMPLES, bundle)
    profile = bundle / "statistics-example.toml"
    profile.write_text(profile.read_text().replace('property_code = "EXAMPLE-0001"',
                                                   'property_code = ""'))
    installed = run("export", "install", str(tmp_path / "bundle"))
    assert installed.exit_code == 0, installed.output
    assert "Profiles installed: register-example, statistics-example" in installed.output
    assert "Code tables written: 3" in installed.output
    assert "to do: profile statistics-example needs your own property_code" in installed.output
    assert "rentalkit export set statistics-example property_code" in installed.output

    listed = run("export", "list")
    assert "statistics-example" in listed.output and "to do:" in listed.output
    refused = run("export", "run", "statistics-example", "--month", f"{arrival:%Y-%m}")
    assert refused.exit_code == 1 and "is not set up yet" in refused.output
    assert not list(tmp_path.glob("arrivals_*.json"))

    assert run("export", "set", "statistics-example", "property_code", "MY-CODE-7").exit_code == 0
    assert "to do:" not in run("export", "list").output
    target = tmp_path / "out.json"
    done = run("export", "run", "statistics-example", "--month", f"{arrival:%Y-%m}",
               "--out", str(target))
    assert done.exit_code == 0, done.output
    assert json.loads(target.read_text())[0]["property"] == "MY-CODE-7"

    again = run("export", "install", str(tmp_path / "bundle"))
    assert "Profiles kept as they are" in again.output and "statistics-example" in again.output
    assert run("export", "install", str(tmp_path / "bundle"), "--replace").exit_code == 0
    assert json.loads(target.read_text())[0]["property"] == "MY-CODE-7"
    wrong = run("export", "set", "statistics-example", "iban", "x")
    assert wrong.exit_code == 1 and "no value named 'iban'" in wrong.output
    assert run("export", "install", str(tmp_path / "nowhere")).exit_code != 0


def test_pictures_of_one_stay_and_why_some_are_missing(env) -> None:
    backend, tmp_path, arrival = env
    past = load_config().today() - timedelta(days=200)
    backend.reservations.append(make_reservation(
        "4", "HMSYNTH004", arrival=past, departure=past + timedelta(days=3),
        name="Zed Private"))
    backend.threads["4"] = [
        Message(backend="fake", id="old1", reservation_id="4", sender=Sender.guest,
                sent_at=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
                body="our passports, see https://pics.example.invalid/zed-private.jpg",
                attachments=[Attachment(backend="fake", message_id="old1", inline_data=JPG)],
                raw={"attachments": [{"type": "image", "url": "https://files.example.invalid/x"}],
                     "sender": {"picture_url": "https://files.example.invalid/face.jpg"}}),
    ]
    backend.threads["1"].append(
        Message(backend="fake", id="m2", reservation_id="1", sender=Sender.guest,
                sent_at=datetime(2026, 12, 1, 11, 0, tzinfo=UTC), body="and the second one",
                attachments=[Attachment(
                    backend="fake", message_id="m2",
                    url="https://files.example.invalid/secret-path/id.jpg?signature=abc&w=9")]))

    synced = run("sync", "--all")
    assert "documents_stored=1" in synced.output and "documents_missed=1" in synced.output
    assert "documents_failed=0" in synced.output
    history = run("kb", "build", "--history", "365")
    assert "Attachments of past stays were not downloaded" in history.output
    assert "docs sync --reservation" in history.output

    check = run("docs", "check")
    assert check.exit_code == 0, check.output
    text = check.output
    assert "Attachments the messages announce: 3 (stored 1, duplicate 0, pending 0, " \
           "missed 1, skipped 1, purged 0, dismissed 0, ignored 0)" in text
    assert "Documents on disk: 1 (png 1)" in text and "every one of them can be opened" in text
    assert "Messages whose own data holds a picture tag (HTML): 0" in text
    # Four tries: the sync and `kb build --history` each ask with the link of their own
    # reading, and once more with the link of a new reading of the conversation.
    assert "HMSYNTH001" in text and "message m2 #0: missed, 4 tries" in text
    assert "https://files.example.invalid/....jpg ?signature,w (" in text
    assert "reason: expired" in text
    assert "message old1 #0: skipped, 0 tries, no link; reason: none recorded" in text
    assert "attachments[].url: in 1 message(s); link to files.example.invalid" in text
    assert "attachments[].type: in 1 message(s); text" in text
    assert "sender.picture_url: in 1 message(s); link to files.example.invalid" in text
    assert "inside guest message texts: pics.example.invalid x1 (other links in guest " \
           "texts: 0)" in text
    for private in ("secret-path", "abc", "Zed", "Private", "passports", "Ada", "Example",
                    "second one", "zed-private", "face.jpg"):
        assert private not in text, f"{private!r} must not be in a report meant to be shared"

    shown = run("messages", "show", "HMSYNTH001")
    assert "attachment: stored as document 1" in shown.output
    assert "attachment: could not be downloaded: expired" in shown.output
    assert "docs sync --reservation HMSYNTH001" in shown.output

    backend.blobs[("m2", 0)] = b"<html>Please sign in</html>"
    tried = run("docs", "check", "--reservation", "HMSYNTH001", "--try", "5")
    assert "Trying 1 attachment(s) now, each after reading its conversation again" \
        in tried.output
    assert "what came back is a web page, not a picture or a PDF" in tried.output
    assert "old1" not in tried.output, "only the reservation that was asked for"
    store = Store(load_config().db_path)
    assert [row.status for row in store.thread_attachments("HMSYNTH001")] == [
        "stored", "missed"], "trying stores nothing"

    one = run("docs", "sync", "--reservation", "HMSYNTH004")
    assert one.exit_code == 0 and "Documents: 1 stored" in one.output
    assert [d.res_key for d in Store(load_config().db_path).documents()] == [
        "HMSYNTH001", "HMSYNTH004"]
    backend.threads["4"] = [backend.threads["4"][0].model_copy(update={"attachments": []})]
    backend.reservations.append(make_reservation(
        "5", "HMSYNTH005", arrival=arrival, departure=arrival + timedelta(days=2)))
    backend.threads["5"] = talk("5", "Is there parking?", "Yes.", 6)
    run("messages", "sync")
    none = run("docs", "sync", "--reservation", "HMSYNTH005")
    assert "reports no attachment in the conversation of HMSYNTH005" in none.output
    assert "docs add HMSYNTH005" in none.output


def test_missed_and_older_pictures_are_fetched_for_every_stay_or_put_aside(env) -> None:
    backend, tmp_path, arrival = env
    past = load_config().today() - timedelta(days=200)
    backend.reservations.append(make_reservation(
        "4", "HMSYNTH004", arrival=past, departure=past + timedelta(days=3)))
    backend.threads["4"] = [
        Message(backend="fake", id="old1", reservation_id="4", sender=Sender.guest,
                sent_at=datetime(2026, 5, 1, 10, 0, tzinfo=UTC), body="our passports",
                attachments=[Attachment(backend="fake", message_id="old1", inline_data=JPG)])]
    for name in ("m2", "m3"):
        backend.threads["1"].append(
            Message(backend="fake", id=name, reservation_id="1", sender=Sender.guest,
                    sent_at=datetime(2026, 12, 1, 11, 0, tzinfo=UTC), body="one more",
                    attachments=[Attachment(backend="fake", message_id=name,
                                            url=f"https://files.example.invalid/{name}")]))
    assert "documents_missed=2" in run("sync", "--all").output
    assert run("kb", "build", "--history", "365").exit_code == 0

    def states() -> dict[str, str]:
        store = Store(load_config().db_path)
        found = {row.message_id: row.status
                 for key in ("HMSYNTH001", "HMSYNTH004")
                 for row in store.thread_attachments(key)}
        store.close()
        return found

    assert states() == {"m1": "stored", "m2": "missed", "m3": "missed", "old1": "skipped"}
    backend.blobs[("m2", 0)] = JPG + b"-another"  # the platform hands this one out again
    again = run("docs", "sync", "--retry-missed")
    assert again.exit_code == 0 and "Documents: 1 stored" in again.output
    assert "docs sync --retry-missed" in again.output, "the one still missing is named"
    assert states() == {"m1": "stored", "m2": "stored", "m3": "missed", "old1": "skipped"}

    everything = run("docs", "sync", "--past")
    assert "Documents: 1 stored" in everything.output
    assert states()["old1"] == "stored"

    aside = run("docs", "dismiss", "HMSYNTH001", "--message", "m3")
    assert "1 attachment(s) of HMSYNTH001 marked as dealt with" in aside.output
    assert states()["m3"] == "dismissed"
    assert "no attachment that could not be downloaded" in run(
        "docs", "dismiss", "HMSYNTH001").output
    quiet = run("sync", "--all")
    assert "documents_missed=0" in quiet.output and "missed attachments" not in quiet.output
    assert "dismissed 1" in run("docs", "check").output
    assert "you marked it as dealt with" in run("messages", "show", "HMSYNTH001").output


def test_the_window_ahead_can_be_set(env) -> None:
    backend, tmp_path, arrival = env
    far = load_config().today() + timedelta(days=200)
    backend.reservations.append(make_reservation(
        "6", "HMSYNTH006", arrival=far, departure=far + timedelta(days=2)))
    backend.threads["6"] = talk("6", "Can we check in early?", "Yes, from noon.", 7)
    assert "threads=1 " in run("sync", "--all", "--ahead", "30").output
    assert "threads=2 " in run("sync", "--all").output
    assert "Synced 1 thread(s)" in run("messages", "sync", "--ahead", "30").output
    assert "Synced 2 thread(s)" in run("messages", "sync").output
