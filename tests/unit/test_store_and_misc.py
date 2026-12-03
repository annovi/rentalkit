from __future__ import annotations

import stat
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from rentalkit.backends.http import Throttle, redact_headers
from rentalkit.backends.util import classify_line, num, parse_date, parse_dt
from rentalkit.config import Config, load_config, write_default_config
from rentalkit.errors import ConfigError, RentalkitError
from rentalkit.models import Attachment, InvoiceKind, Message, ReservationStatus, Sender
from rentalkit.secrets import FileSecrets, default_secrets
from rentalkit.services import invoices, reservations
from rentalkit.store import Store
from tests.fakes import FakeBackend, make_reservation

# -------------------------------------------------------------------------- store


def test_database_file_is_private(tmp_path) -> None:
    path = tmp_path / "data" / "rentalkit.db"
    Store(path).close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_reservation_round_trip_keeps_types_and_raw(store) -> None:
    res = make_reservation(price="450.50")
    res.raw = {"anything": {"nested": [1, 2]}}
    res.created_at = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
    store.upsert_reservations([res])
    (back,) = store.reservations()
    assert back.total_price == Decimal("450.50") and isinstance(back.total_price, Decimal)
    assert back.arrival == date(2027, 3, 10) and back.status is ReservationStatus.confirmed
    assert back.created_at == res.created_at and back.raw == res.raw


def test_upsert_updates_instead_of_duplicating(store) -> None:
    store.upsert_reservations([make_reservation()])
    store.upsert_reservations([make_reservation(status=ReservationStatus.cancelled)])
    (only,) = store.reservations()
    assert only.status is ReservationStatus.cancelled


def test_date_filters(store) -> None:
    store.upsert_reservations([
        make_reservation("1", "HM1", arrival=date(2027, 1, 30), departure=date(2027, 2, 2)),
        make_reservation("2", "HM2", arrival=date(2027, 2, 10), departure=date(2027, 2, 12)),
    ])

    def codes(**kw):
        return [r.airbnb_code for r in store.reservations(**kw)]

    feb = dict(start=date(2027, 2, 1), end=date(2027, 2, 28))
    assert codes(by="arrival", **feb) == ["HM2"]
    assert codes(by="overlap", **feb) == ["HM1", "HM2"]
    assert codes(by="departure", **feb) == ["HM1", "HM2"]
    assert codes(by="overlap", start=date(2027, 3, 1)) == []


def test_backend_switch_keeps_one_row_per_airbnb_code(store) -> None:
    store.upsert_reservations([make_reservation("b-1", "HMSAME", backend="beds24")])
    store.upsert_reservations([make_reservation("s-9", "HMSAME", backend="smoobu",
                                                status=ReservationStatus.cancelled)])
    (only,) = store.reservations()
    assert only.backend == "smoobu" and only.status is ReservationStatus.cancelled
    assert len(store.reservations(dedupe=False)) == 2
    assert store.find_reservation("hmsame", "beds24").backend == "beds24"
    assert store.find_reservation("s-9").backend == "smoobu"
    assert store.find_reservation("nope") is None


def test_thread_survives_a_backend_switch_without_duplicates(store) -> None:
    old = make_reservation("b-1", "HMSAME", backend="beds24")
    new = make_reservation("s-9", "HMSAME", backend="smoobu")
    when = datetime(2027, 3, 1, 10, 0, tzinfo=UTC)

    def m(backend, id_, body, sender=Sender.guest):
        return Message(backend=backend, id=id_, reservation_id="x", sender=sender, sent_at=when,
                       body=body)

    store.upsert_messages(old, [m("beds24", "1", "Hello"), m("beds24", "2", "Only in the old")])
    store.upsert_messages(new, [m("smoobu", "70", "Hello"), m("smoobu", "71", "New one")])
    bodies = [x.body for x in store.thread("HMSAME", "smoobu")]
    assert sorted(bodies) == ["Hello", "New one", "Only in the old"]


def test_resolve_gives_a_helpful_error(store) -> None:
    with pytest.raises(RentalkitError, match="reservations sync"):
        reservations.resolve(store, "HMNOPE")


def test_upcoming_and_default_listing(store) -> None:
    store.upsert_reservations([
        make_reservation("1", "HM1", arrival=date(2027, 1, 5), departure=date(2027, 1, 8)),
        make_reservation("2", "HM2", arrival=date(2027, 2, 5), departure=date(2027, 2, 8)),
        make_reservation("3", "HM3", arrival=date(2027, 3, 5), departure=date(2027, 3, 8),
                         status=ReservationStatus.cancelled),
    ])
    assert [r.airbnb_code for r in reservations.upcoming(store, date(2027, 1, 6))] == ["HM2"]
    assert [r.airbnb_code for r in reservations.in_house(store, date(2027, 1, 6))] == ["HM1"]
    assert reservations.in_house(store, date(2027, 1, 8)) == [], "departure day is not a night"
    assert len(reservations.list_reservations(store, None, None)) == 2
    assert len(reservations.list_reservations(store, None, None, statuses=None)) == 3


# ----------------------------------------------------------------------- invoices


def test_invoice_export_rows_and_total(store) -> None:
    backend = FakeBackend()
    store.upsert_reservations([
        make_reservation("1", "HM1", backend="fake"),
        make_reservation("2", "HM2", backend="fake", status=ReservationStatus.cancelled),
        make_reservation("3", "HM3", backend="fake", arrival=date(2028, 1, 1),
                         departure=date(2028, 1, 3)),
    ])
    records = invoices.collect(backend, store, date(2027, 1, 1), date(2027, 12, 31))
    assert [r.reservation.airbnb_code for r in records] == ["HM1"]
    assert records[0].total == Decimal("620"), "the payout line is not added to the total"
    rows = invoices.to_rows(records)
    assert [r["kind"] for r in rows] == ["accommodation", "cleaning", "payout", "total"]
    assert rows[-1]["amount"] == "620" and rows[0]["reservation_code"] == "HM1"
    assert '"total": "620"' in invoices.to_json(records)
    assert len(store.invoice(records[0].reservation)) == 3


def test_invoice_export_keeps_going_when_one_reservation_cannot_be_read(store) -> None:
    import json

    from rentalkit.errors import AuthError, BackendError
    from rentalkit.models import InvoiceKind, InvoiceLine

    class Patchy(FakeBackend):
        def get_invoice(self, reservation_id: str):
            if reservation_id == "2":
                raise BackendError("fake did not return booking 2")
            return [
                InvoiceLine(kind=InvoiceKind.accommodation, description="Stay",
                            amount=Decimal("500"), currency="EUR"),
                InvoiceLine(kind=InvoiceKind.payment, description="Card",
                            amount=Decimal("500"), currency="EUR"),
            ]

    backend = Patchy()
    store.upsert_reservations([
        make_reservation("1", "HM1", backend="fake"),
        make_reservation("2", "HM2", backend="fake", arrival=date(2027, 5, 1),
                         departure=date(2027, 5, 3)),
        make_reservation("3", "HM3", backend="fake", arrival=date(2027, 6, 1),
                         departure=date(2027, 6, 3)),
    ])
    cached = [InvoiceLine(kind=InvoiceKind.accommodation, description="Earlier",
                          amount=Decimal("300"), currency="EUR")]
    store.save_invoice(store.find_reservation("HM2", "fake"), cached)

    records = invoices.collect(backend, store, date(2027, 1, 1), date(2027, 12, 31))
    assert [(r.reservation.airbnb_code, bool(r.problem)) for r in records] == [
        ("HM1", False), ("HM2", True), ("HM3", False)]
    assert records[0].total == Decimal("500"), "a payment is not added to the charges"
    rows = invoices.to_rows(records)
    assert [(r["reservation_code"], r["kind"], r["amount"]) for r in rows] == [
        ("HM1", "accommodation", "500"), ("HM1", "payment", "500"), ("HM1", "total", "500"),
        ("HM2", "unavailable", ""),
        ("HM3", "accommodation", "500"), ("HM3", "payment", "500"), ("HM3", "total", "500"),
    ]
    exported = json.loads(invoices.to_json(records))
    assert exported[1]["total"] is None and "could not be read" in exported[1]["unavailable"]
    assert "unavailable" not in exported[0]
    assert store.invoice(records[1].reservation) == cached, "what was cached is left alone"

    class Locked(FakeBackend):
        def get_invoice(self, reservation_id: str):
            raise AuthError("token expired")

    with pytest.raises(AuthError):
        invoices.collect(Locked(), store, date(2027, 1, 1), date(2027, 12, 31))


# ------------------------------------------------------------------ small helpers


def test_redaction_covers_every_credential_header() -> None:
    headers = {"token": "a", "refreshToken": "b", "code": "c", "Authorization": "Bearer d",
               "X-API-Key": "e", "X-Signature": "f", "Accept": "application/json"}
    redacted = redact_headers(headers)
    assert redacted.pop("Accept") == "application/json"
    assert set(redacted.values()) == {"<redacted>"}


def test_throttle_waits_only_for_the_same_key() -> None:
    now, sleeps = [100.0], []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    throttle = Throttle(30, sleep=sleep, clock=lambda: now[0])
    throttle.wait("a")
    throttle.wait("b")
    assert sleeps == []
    now[0] += 10
    throttle.wait("a")
    assert sleeps == [20.0]


def test_parsing_helpers() -> None:
    assert parse_dt("2027-03-01T10:00:00Z") == datetime(2027, 3, 1, 10, 0, tzinfo=UTC)
    assert parse_dt("2027-03-01 10:00") == datetime(2027, 3, 1, 10, 0, tzinfo=UTC)
    assert parse_dt("2027-03-01T12:00:00+02:00") == datetime(2027, 3, 1, 10, 0, tzinfo=UTC)
    assert parse_dt("") is None and parse_dt("garbage") is None
    # The stay date is taken as written, never shifted into another timezone.
    assert parse_date("2027-03-10T00:30:00+01:00") == date(2027, 3, 10)
    assert num(Decimal("150.00")) == 150 and isinstance(num(Decimal("150.00")), int)
    assert num(Decimal("165.50")) == 165.5
    assert classify_line("Final cleaning") is InvoiceKind.cleaning
    assert classify_line("City tax") is InvoiceKind.tax
    assert classify_line("Private transfer") is InvoiceKind.other, "'vat' inside a word"


# ------------------------------------------------------------------------- config


def test_config_defaults_and_file(tmp_path, monkeypatch) -> None:
    path = tmp_path / "config.toml"
    monkeypatch.setenv("RENTALKIT_CONFIG", str(path))
    assert load_config().backend == "beds24", "defaults apply when the file is missing"
    write_default_config()
    cfg = load_config()
    assert cfg.property_timezone == "UTC" and cfg.prices.max_price == Decimal("500")
    assert not str(cfg.docs_dir).startswith("~") and cfg.beds24.price_slot == "price1"
    with pytest.raises(ConfigError, match="already exists"):
        write_default_config()


def test_default_paths_are_expanded_even_when_missing_from_the_file(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('backend = "smoobu"\n')
    cfg = load_config(path)
    for value in (cfg.docs_dir, cfg.db_path, cfg.templates_dir):
        assert value.is_absolute() and "~" not in str(value)
    assert Config().templates_dir.is_absolute()


def test_the_container_example_is_a_valid_config() -> None:
    """The file people copy for the always-on host must load, with everything under /data."""
    example = Path(__file__).resolve().parents[2] / "deploy" / "nas" / "config.toml.example"
    cfg = load_config(example)
    for value in (cfg.docs_dir, cfg.db_path, cfg.templates_dir, cfg.exports_dir,
                  cfg.assistant.house_info):
        assert str(value).startswith("/data/"), "what the owner keeps is on the mounted folder"
    assert str(cfg.ocr_data_dir) == "/opt/rentalkit/tessdata", "the model built into the image"
    assert cfg.assistant.provider == "off" and cfg.retention_days == 0 and cfg.home_country == ""


def test_bad_config_is_reported_without_a_stack_trace(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('backend = "booking"\n[beds24]\nprice_slot = "price99"\n')
    with pytest.raises(ConfigError) as info:
        load_config(path)
    assert "backend" in str(info.value) and "price_slot" in str(info.value)
    path.write_text("backend = ")
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(path)


def test_today_is_the_property_date_not_the_machine_date() -> None:
    kiritimati, niue = Config(property_timezone="Pacific/Kiritimati"), Config(
        property_timezone="Pacific/Niue")
    assert (kiritimati.today() - niue.today()).days >= 1


def test_cloud_synced_docs_dir_is_flagged(tmp_path) -> None:
    risky = Config(docs_dir="~/Library/Mobile Documents/com~apple~CloudDocs/ids")
    assert risky.docs_dir_warnings()
    assert Config(docs_dir=tmp_path / "RentalDocs").docs_dir_warnings() == []


# ------------------------------------------------------------------- file secrets


def test_file_secrets_round_trip_and_encryption(tmp_path) -> None:
    path = tmp_path / "secrets" / "store.json"
    secrets = FileSecrets(path, "master-key-1")
    secrets.set("beds24.refresh_token", "very-secret-value")
    secrets.set("other", "x")
    assert "very-secret-value" not in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    reopened = FileSecrets(path, "master-key-1")
    assert reopened.get("beds24.refresh_token") == "very-secret-value"
    reopened.delete("other")
    assert FileSecrets(path, "master-key-1").get("other") is None
    with pytest.raises(ConfigError, match="master key does not match"):
        FileSecrets(path, "wrong").get("beds24.refresh_token")


def test_default_secrets_selection(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("RENTALKIT_SECRETS_FILE", raising=False)
    assert type(default_secrets()).__name__ == "KeyringSecrets"
    monkeypatch.setenv("RENTALKIT_SECRETS_FILE", str(tmp_path / "s.json"))
    monkeypatch.delenv("RENTALKIT_MASTER_KEY", raising=False)
    monkeypatch.delenv("RENTALKIT_MASTER_KEY_FILE", raising=False)
    with pytest.raises(ConfigError, match="no master key"):
        default_secrets()
    key_file = tmp_path / "master"
    key_file.write_text("from-a-docker-secret\n")
    monkeypatch.setenv("RENTALKIT_MASTER_KEY_FILE", str(key_file))
    store = default_secrets()
    store.set("a", "b")
    assert default_secrets().get("a") == "b"


def test_a_database_from_an_earlier_version_is_upgraded_in_place(tmp_path) -> None:
    """A stored database keeps working: the attachments table gains what it lacks."""
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE attachments (
            backend TEXT NOT NULL, message_id TEXT NOT NULL, idx INTEGER NOT NULL,
            res_key TEXT NOT NULL, name TEXT, mime_type TEXT, url TEXT,
            status TEXT NOT NULL DEFAULT 'pending', document_id INTEGER, error TEXT,
            updated_at TEXT NOT NULL, PRIMARY KEY (backend, message_id, idx));
        INSERT INTO attachments (backend, message_id, idx, res_key, url, status, error,
                                 updated_at)
        VALUES ('fake', 'm1', 0, 'HMSYNTH001', 'https://files.example.invalid/a', 'missed',
                'link expired or content gone', '2026-12-01T10:00:00+00:00');
    """)
    old.commit()
    old.close()

    store = Store(path)
    (row,) = store.attachments("fake", ["missed"])
    assert (row.message_id, row.attempts, row.error) == ("m1", 0, "link expired or content gone")
    store.set_attachment_status(row, "missed", error="again", attempted=True)
    assert store.thread_attachments("HMSYNTH001")[0].attempts == 1
    store.close()
    assert Store(path).attachment_counts("fake") == {"missed": 1}, "opening twice is harmless"


def _stored_picture(store, reservation, message_id: str) -> int:
    """A message with a picture, stored under `message_id` as an earlier version did."""
    when = datetime(2027, 3, 1, 10, 0, tzinfo=UTC)
    store.upsert_messages(reservation, [Message(
        backend="fake", id=message_id, reservation_id="1", sender=Sender.guest, sent_at=when,
        body="my ID", attachments=[Attachment(
            backend="fake", message_id=message_id, url="https://files.example.invalid/a")])])
    (row,) = store.thread_attachments(reservation.key)
    doc_id = store.add_document(sha256="a" * 64, size=3, ext="jpg", mime_type="image/jpeg",
                                path="2027-03/x/1.jpg.enc", attachment=row)
    store.set_attachment_status(row, "stored", document_id=doc_id)
    return doc_id


def test_a_message_keeps_what_is_stored_for_it_when_its_id_changes(store) -> None:
    """A new version of an adapter may name messages differently: nothing shows up twice,
    and nothing is downloaded twice."""
    reservation = make_reservation()
    store.upsert_reservations([reservation])
    doc_id = _stored_picture(store, reservation, "0123456789abcdef")
    store.mark_local_read(reservation.key)
    renamed = Message(
        backend="fake", id="airbnb-77", reservation_id="1", sender=Sender.guest, body="my ID",
        sent_at=datetime(2027, 3, 1, 10, 0, tzinfo=UTC), previous_ids=["0123456789abcdef"],
        attachments=[Attachment(backend="fake", message_id="airbnb-77",
                                url="https://files.example.invalid/b")])

    for _ in range(2):  # the second time there is nothing left to move
        assert store.upsert_messages(reservation, [renamed]) == 0, "not a new message"
        (only,) = store.thread(reservation.key)
        assert only.id == "airbnb-77" and only.local_read
        (row,) = store.thread_attachments(reservation.key)
        assert (row.message_id, row.status, row.document_id) == ("airbnb-77", "stored", doc_id)
        assert store.document(doc_id).message_id == "airbnb-77"


def test_an_id_that_stood_for_several_messages_is_checked_again(store) -> None:
    reservation = make_reservation()
    store.upsert_reservations([reservation])
    doc_id = _stored_picture(store, reservation, "shared")
    when = datetime(2027, 3, 1, 10, 0, tzinfo=UTC)

    def picture(id_: str) -> Message:
        return Message(
            backend="fake", id=id_, reservation_id="1", sender=Sender.guest, sent_at=when,
            previous_ids=["shared"], previous_shared=True,
            attachments=[Attachment(backend="fake", message_id=id_,
                                    url=f"https://files.example.invalid/{id_}")])

    assert store.upsert_messages(reservation, [picture("mshared"), picture("mshared-2")]) == 1
    assert [m.id for m in store.thread(reservation.key)] == ["mshared", "mshared-2"]
    rows = {row.message_id: row for row in store.thread_attachments(reservation.key)}
    assert sorted(rows) == ["mshared", "mshared-2"]
    assert all(row.status == "pending" and row.document_id is None for row in rows.values()), \
        "whose picture the stored one is, is found out by its content at the next download"
    assert store.document(doc_id) is not None, "the stored file is kept meanwhile"


def test_pictures_put_aside_are_not_revived_by_a_sync(store) -> None:
    reservation = make_reservation()
    store.upsert_reservations([reservation])
    when = datetime(2027, 3, 1, 10, 0, tzinfo=UTC)

    def listing(url: str) -> list[Message]:
        return [Message(backend="fake", id="m1", reservation_id="1", sender=Sender.guest,
                        sent_at=when, attachments=[Attachment(
                            backend="fake", message_id="m1", url=url)])]

    store.upsert_messages(reservation, listing("https://files.example.invalid/1"))
    (row,) = store.thread_attachments(reservation.key)
    store.set_attachment_status(row, "missed", error="expired", attempted=True)
    assert store.attachment_keys("fake", ["missed"]) == [reservation.key]
    assert store.dismiss_attachments(reservation.key, message_id="m1") == 1
    store.upsert_messages(reservation, listing("https://files.example.invalid/2"))
    assert store.thread_attachments(reservation.key)[0].status == "dismissed"
    assert store.attachments(None, ["missed"]) == []
    assert store.requeue_attachments("fake", reservation.key) == 0, "not without being asked"
    assert store.requeue_attachments("fake", reservation.key, ["dismissed"]) == 1
