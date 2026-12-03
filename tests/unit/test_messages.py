from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from rentalkit import store as store_module
from rentalkit.errors import NotSupportedError, RentalkitError
from rentalkit.models import Attachment, Message, Sender
from rentalkit.services import knowledge, messages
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
    result = messages.sync_messages(backend, store, today=TODAY, days=60, ahead_days=60)
    assert (result.threads, result.new_messages) == (1, 3), "September arrival is outside"
    assert ("m3", 0) in result.fresh_attachments
    again = messages.sync_messages(backend, store, today=TODAY, days=60, ahead_days=60)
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


def test_unread_follows_the_order_of_the_conversation_when_no_message_has_a_time() -> None:
    def untimed(id_: str, sender: Sender) -> Message:
        return Message(backend="fake", id=id_, reservation_id="1", sender=sender, body="hi")

    answered = [untimed("1", Sender.guest), untimed("2", Sender.host)]
    assert messages.unread_count(answered) == 0
    waiting = [*answered, untimed("3", Sender.guest), untimed("4", Sender.guest)]
    assert messages.unread_count(waiting) == 2
    assert messages.unread_count([untimed("1", Sender.guest)]) == 1


def test_an_automatic_message_does_not_answer_the_guest() -> None:
    thread = [msg("a", Sender.guest, 0), msg("b", Sender.automatic, 5)]
    assert messages.unread_count(thread) == 1
    thread.append(msg("c", Sender.host, 7))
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


# ------------------------------------------------- replies delivered in the background

SENT = datetime(2027, 3, 1, 10, 30, tzinfo=UTC)  # after every message of the fixture


@pytest.fixture
def clock(backend, monkeypatch):
    """One clock for the store and for the platform that only takes a message."""
    backend.delivers_later = True

    def set_to(**after_sending: float) -> datetime:
        moment = SENT + timedelta(**after_sending)
        backend.now = lambda: moment
        monkeypatch.setattr(store_module, "_now", lambda: moment.isoformat(timespec="seconds"))
        return moment

    set_to()
    return set_to


def test_a_reply_the_platform_delivers_later_is_shown_as_it_was_sent(
        backend, store, clock) -> None:
    """The platform only takes the message: reading the conversation right away would
    not show it, and the owner would send it a second time."""
    messages.sync_messages(backend, store, today=TODAY)
    res = store.find_reservation("HMSYNTH001")
    store.mark_local_read(res.key)
    assert messages.send_message(backend, store, res, "Yes, 15:00 is fine", deliver=True) is True
    thread = store.thread(res.key)
    assert [m.id for m in thread] == ["m1", "m2", "m3", "sent-ref1"], "kept, and not read again"
    kept = thread[-1]
    assert kept.pending and not kept.unconfirmed and kept.sender is Sender.host
    assert kept.body == "Yes, 15:00 is fine" and messages.in_delivery(thread)
    assert messages.unread_count(thread) == 0 and not knowledge.awaiting_reply(thread)
    assert [record["action"] for record in store.audit_log()] == ["message.send"]

    # A reading that does not show it yet changes nothing while it is recent.
    clock(minutes=1)
    assert messages.sync_messages(backend, store, today=TODAY).new_messages == 0
    assert store.thread(res.key)[-1].pending and not store.thread(res.key)[-1].unconfirmed


def test_the_platforms_copy_takes_the_place_of_the_reply_kept_here(
        backend, store, clock) -> None:
    messages.sync_messages(backend, store, today=TODAY)
    res = store.find_reservation("HMSYNTH001")
    messages.send_message(backend, store, res, "Yes, 15:00 is fine", deliver=True)
    messages.send_message(backend, store, res, "The key is in the box", deliver=True)

    # The first comes back with its reference, the second only with its words.
    named = msg("m4", Sender.host, 31, "Yes, 15:00 is fine  (as the platform changed it)")
    named.previous_ids = ["sent-ref1"]
    worded = msg("m5", Sender.host, 32, " The key is\nin the box ")
    backend.threads["1"] += [named, worded]
    clock(minutes=2)
    result = messages.sync_messages(backend, store, today=TODAY)
    thread = store.thread(res.key)
    assert [m.id for m in thread] == ["m1", "m2", "m3", "m4", "m5"]
    assert not messages.in_delivery(thread)
    assert result.new_messages == 1, "the copy that took a kept reply's place is not new"


def test_the_same_words_said_earlier_do_not_stand_for_a_new_reply(
        backend, store, clock) -> None:
    backend.threads["1"].append(msg("m4", Sender.host, 8, "Thank you!"))
    messages.sync_messages(backend, store, today=TODAY)
    res = store.find_reservation("HMSYNTH001")
    messages.send_message(backend, store, res, "Thank you!", deliver=True)
    clock(minutes=1)
    messages.sync_messages(backend, store, today=TODAY)
    assert [m.id for m in store.thread(res.key)][-2:] == ["m4", "sent-ref1"]


def test_a_reply_the_conversation_never_shows_is_said_to_be_unconfirmed(
        backend, store, clock) -> None:
    backend.threads["1"].append(msg("m4", Sender.guest, 9, "Is there a hairdryer?"))
    messages.sync_messages(backend, store, today=TODAY)
    res = store.find_reservation("HMSYNTH001")
    messages.send_message(backend, store, res, "Yes, in the bathroom", deliver=True)
    assert not knowledge.awaiting_reply(store.thread(res.key))
    assert messages.unread_count(store.thread(res.key)) == 1, "m3, which the platform flags"

    clock(minutes=4)
    messages.sync_messages(backend, store, today=TODAY)
    assert not store.thread(res.key)[-1].unconfirmed, "still within the time a delivery takes"

    clock(minutes=6)
    messages.sync_messages(backend, store, today=TODAY)
    thread = store.thread(res.key)
    assert thread[-1].id == "sent-ref1" and thread[-1].unconfirmed
    assert knowledge.awaiting_reply(thread), "the guest may still be waiting"
    assert messages.unread_count(thread) == 2, "m3 and m4: it does not count as the answer"
    records = [r for r in store.audit_log() if r["action"] == "message.unconfirmed"]
    assert [r["detail"] for r in records] == [{"reservation": "HMSYNTH001", "characters": 20}]
    clock(minutes=20)
    messages.sync_messages(backend, store, today=TODAY)
    assert len([r for r in store.audit_log() if r["action"] == "message.unconfirmed"]) == 1

    # It can still turn up: the platform's copy then takes its place.
    backend.threads["1"].append(msg("m5", Sender.host, 31, "Yes, in the bathroom"))
    messages.sync_messages(backend, store, today=TODAY)
    thread = store.thread(res.key)
    assert [m.id for m in thread][-1] == "m5" and not messages.in_delivery(thread)
    assert not knowledge.awaiting_reply(thread)


def test_an_unconfirmed_reply_is_dropped_after_a_week(backend, store, clock) -> None:
    messages.sync_messages(backend, store, today=TODAY)
    res = store.find_reservation("HMSYNTH001")
    messages.send_message(backend, store, res, "See you soon", deliver=True)
    clock(days=6)
    messages.sync_messages(backend, store, today=TODAY)
    assert store.thread(res.key)[-1].unconfirmed
    clock(days=13, minutes=1)  # a week after the reading that marked it
    messages.sync_messages(backend, store, today=TODAY)
    assert [m.id for m in store.thread(res.key)] == ["m1", "m2", "m3"]


def test_a_kept_reply_settles_after_a_change_of_backend_too(backend, store, clock) -> None:
    """The conversation is then read through another backend: the same words there stand
    for the reply, and without them it is not left "being delivered" for ever."""
    messages.sync_messages(backend, store, today=TODAY)
    res = store.find_reservation("HMSYNTH001")
    messages.send_message(backend, store, res, "See you soon", deliver=True)
    messages.send_message(backend, store, res, "Bring a towel", deliver=True)

    other = FakeBackend()
    other.name = "other"
    other.reservations = [make_reservation("77", "HMSYNTH001", backend="other")]
    other.threads["77"] = [msg("x1", Sender.host, 31, "See you soon", backend="other",
                               reservation_id="77")]
    clock(minutes=10)
    messages.sync_messages(other, store, today=TODAY)
    kept = [m for m in store.thread("HMSYNTH001", "other") if m.pending]
    assert [(m.body, m.unconfirmed) for m in kept] == [("Bring a towel", True)]
    assert "See you soon" in [m.body for m in store.thread("HMSYNTH001", "other")
                              if not m.pending]
