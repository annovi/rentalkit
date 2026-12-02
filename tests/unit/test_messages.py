from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from rentalkit.errors import NotSupportedError, RentalkitError
from rentalkit.models import Attachment, Message, Sender
from rentalkit.services import messages
from tests.fakes import PNG, FakeBackend, make_reservation

TODAY = date(2027, 3, 1)


def msg(id_: str, sender: Sender, minute: int, body: str = "hi", *, read: bool | None = None,
        attachments: list[Attachment] | None = None, backend: str = "fake",
        reservation_id: str = "1") -> Message:
    return Message(backend=backend, id=id_, reservation_id=reservation_id, sender=sender,
                   sent_at=datetime(2027, 3, 1, 10, minute, tzinfo=UTC), body=body, read=read,
                   attachments=attachments or [])


@pytest.fixture
def backend() -> FakeBackend:
    fake = FakeBackend()
    fake.reservations = [
        make_reservation("1", "HMSYNTH001"),
        make_reservation("2", "HMSYNTH002", arrival=date(2027, 9, 1), departure=date(2027, 9, 4)),
    ]
    fake.threads["1"] = [
        msg("m1", Sender.guest, 0, "Hello, we arrive at 15:00", read=True),
        msg("m2", Sender.host, 5, "Great, see you then"),
        msg("m3", Sender.guest, 7, "Here is my ID", read=False,
            attachments=[Attachment(backend="fake", message_id="m3", inline_data=PNG)]),
    ]
    return fake


def test_sync_pulls_only_bookings_in_the_window(backend, store) -> None:
    result = messages.sync_messages(backend, store, today=TODAY, days=60)
    assert (result.threads, result.new_messages) == (1, 3), "September arrival is outside"
    assert ("m3", 0) in result.fresh_attachments
    again = messages.sync_messages(backend, store, today=TODAY, days=60)
    assert again.new_messages == 0, "a second sync stores nothing new"
    assert [m.id for m in store.thread("HMSYNTH001")] == ["m1", "m2", "m3"]


def test_sync_needs_message_support(store) -> None:
    with pytest.raises(NotSupportedError, match="reading messages: not supported by fake"):
        messages.sync_messages(FakeBackend(read_messages=False), store, today=TODAY)


def test_inbox_lists_threads_newest_first_with_unread_count(backend, store) -> None:
    backend.reservations[1] = make_reservation("2", "HMSYNTH002", arrival=date(2027, 3, 20),
                                               departure=date(2027, 3, 22), name="Bob Sample")
    backend.threads["2"] = [msg("n1", Sender.guest, 30, "Is parking available? " * 10,
                                read=True, reservation_id="2")]
    messages.sync_messages(backend, store, today=TODAY)
    first, second = messages.inbox(store, "fake")
    assert first.res_key == "HMSYNTH002" and first.unread == 0
    assert first.reservation and first.reservation.guest_name == "Bob Sample"
    assert len(first.preview) == 70 and first.preview.endswith("...")
    assert second.res_key == "HMSYNTH001" and second.unread == 1 and second.count == 3
    (only,) = messages.inbox(store, "fake", unread_only=True)
    assert only.res_key == "HMSYNTH001"


def test_unread_without_a_platform_flag_means_unanswered() -> None:
    thread = [msg("a", Sender.guest, 0), msg("b", Sender.host, 5), msg("c", Sender.guest, 9)]
    assert messages.unread_count(thread) == 1
    thread[2].local_read = True
    assert messages.unread_count(thread) == 0


def test_mark_read_goes_to_the_platform_when_supported(backend, store) -> None:
    messages.sync_messages(backend, store, today=TODAY)
    res = store.find_reservation("HMSYNTH001")
    assert messages.mark_read(backend, store, res) == "remote"
    assert backend.read == ["m3"], "only unread guest messages are sent"
    assert messages.inbox(store, "fake", unread_only=True) == []


def test_mark_read_is_kept_locally_when_not_supported(store) -> None:
    backend = FakeBackend(mark_read=False)
    backend.reservations = [make_reservation("1", "HMSYNTH001")]
    backend.threads["1"] = [msg("a", Sender.guest, 0)]
    messages.sync_messages(backend, store, today=TODAY)
    res = store.find_reservation("HMSYNTH001")
    assert messages.unread_count(store.thread(res.key)) == 1
    assert messages.mark_read(backend, store, res) == "local"
    assert backend.read == []
    assert messages.unread_count(store.thread(res.key)) == 0
    messages.sync_messages(backend, store, today=TODAY)
    assert messages.unread_count(store.thread(res.key)) == 0, "a later sync keeps it read"


def test_send_is_a_dry_run_unless_told(backend, store) -> None:
    res = make_reservation("1", "HMSYNTH001")
    store.upsert_reservations([res])
    assert messages.send_message(backend, store, res, "See you soon", deliver=False) is False
    assert backend.sent == [] and store.audit_log() == []
    assert messages.send_message(backend, store, res, " See you soon ", deliver=True) is True
    assert backend.sent == [("1", "See you soon")]
    (record,) = store.audit_log()
    assert record["action"] == "message.send"
    assert record["detail"] == {"reservation": "HMSYNTH001", "characters": 12}
    assert "See you" not in str(record), "the audit log holds no message text"


def test_send_refuses_empty_text_and_unsupported_backends(backend, store) -> None:
    res = make_reservation("1", "HMSYNTH001")
    with pytest.raises(RentalkitError, match="empty"):
        messages.send_message(backend, store, res, "   ", deliver=True)
    with pytest.raises(NotSupportedError, match="sending messages: not supported by fake"):
        messages.send_message(FakeBackend(send_messages=False), store, res, "x", deliver=True)


def test_send_refuses_a_reservation_from_another_backend(backend, store) -> None:
    other = make_reservation("77", "HMSYNTH001", backend="beds24")
    with pytest.raises(RentalkitError, match="last synced from beds24"):
        messages.send_message(backend, store, other, "x", deliver=True)
    assert backend.sent == []


# ---------------------------------------------------------------------- templates


def test_packaged_templates_render(tmp_path) -> None:
    dirs = messages.template_dirs(tmp_path / "missing")
    names = messages.list_templates(dirs)
    assert {"welcome_en", "id_request_en", "checkout_en"} <= set(names)
    res = make_reservation(adults=2, children=1)
    for name in names:
        text = messages.render_template(name, res, dirs)
        assert "Ada" in text and "{{" not in text and "<" not in text, "plain text only"
    welcome = messages.render_template("welcome_en", res, dirs)
    assert "10/03/2027" in welcome and "4 nights, 3 guests" in welcome
    single = make_reservation(arrival=date(2027, 3, 10), departure=date(2027, 3, 11), adults=1)
    assert "(1 night, 1 guest)" in messages.render_template("welcome_en", single, dirs)


def test_user_template_overrides_and_unknown_variable_is_an_error(tmp_path) -> None:
    (tmp_path / "welcome_en.txt.j2").write_text("Custom hello {{ guest_first_name }}")
    (tmp_path / "broken.txt.j2").write_text("Hello {{ no_such_variable }}")
    dirs = messages.template_dirs(tmp_path)
    res = make_reservation()
    assert messages.render_template("welcome_en", res, dirs) == "Custom hello Ada"
    with pytest.raises(RentalkitError, match="no_such_variable"):
        messages.render_template("broken", res, dirs)
    with pytest.raises(RentalkitError, match="available: .*welcome_en"):
        messages.render_template("nope", res, dirs)
