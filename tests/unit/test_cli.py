"""CLI behaviour: dry runs by default, typed confirmations, clean errors."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import load_config
from rentalkit.models import Attachment, Message, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.store import Store
from tests.fakes import PNG, FakeBackend, make_reservation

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
    return backend, tmp_path, arrival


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
