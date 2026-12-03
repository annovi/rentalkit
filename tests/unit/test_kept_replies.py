"""A reply kept as it was sent is settled wherever its stay lies: its conversation is
read by every sync until the platform's copy has taken its place or the reply was flagged
and its notice has had its week. One whose conversation cannot be read at all is flagged
too, and dropped: it must not stay "being delivered", and be asked for, for good."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit import store as store_module
from rentalkit.config import Config, load_config
from rentalkit.errors import BackendError, NotSentError, WriteError
from rentalkit.models import Attachment, Message, Reservation, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import idscan, knowledge, messages
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import PNG, FakeBackend, make_reservation

TODAY = date(2027, 3, 1)
SENT = datetime(2027, 3, 1, 10, 30, tzinfo=UTC)
REPLY = "Yes, I will post it to you"


def stay(backend_id: str, first: int, last: int, *, backend: str = "fake",
         code: str = "HMSYNTH001") -> Reservation:
    """A stay from `first` to `last`, counted in days from today (negative: ago)."""
    return make_reservation(backend_id, code, backend=backend,
                            arrival=TODAY + timedelta(days=first),
                            departure=TODAY + timedelta(days=last))


def said(id_: str, sender: Sender, body: str, *, after: timedelta = timedelta(0),
         reservation_id: str = "1", backend: str = "fake",
         attachments: list[Attachment] | None = None) -> Message:
    return Message(backend=backend, id=id_, reservation_id=reservation_id, sender=sender,
                   sent_at=SENT + after, body=body, attachments=attachments or [])


def read_by(backend: FakeBackend) -> list[str]:
    """Make the backend note which conversations it is asked for."""
    asked: list[str] = []
    listing = backend.list_messages

    def noted(reservation_id: str) -> list[Message]:
        asked.append(reservation_id)
        return listing(reservation_id)

    backend.list_messages = noted  # type: ignore[method-assign]
    return asked


def unconfirmed_records(store) -> list[dict]:
    return [record["detail"] for record in store.audit_log()
            if record["action"] == "message.unconfirmed"]


@pytest.fixture
def backend() -> FakeBackend:
    """A stay that ended 40 days ago; the guest writes about something left behind."""
    fake = FakeBackend()
    fake.delivers_later = True
    fake.reservations = [stay("1", -45, -40)]
    fake.threads["1"] = [said("m1", Sender.guest, "Did I leave my charger?",
                              after=timedelta(hours=-1))]
    return fake


@pytest.fixture
def clock(backend, monkeypatch):
    """One clock for the store and for the platform that only takes a message."""

    def set_to(**after_sending: float) -> datetime:
        moment = SENT + timedelta(**after_sending)
        backend.now = lambda: moment
        monkeypatch.setattr(store_module, "_now", lambda: moment.isoformat(timespec="seconds"))
        return moment

    set_to()
    return set_to


@pytest.fixture
def replied(backend, store, clock):
    """The conversation was read once with a wider window, and the owner answered."""
    assert messages.sync_messages(backend, store, today=TODAY, days=60).threads == 1
    reservation = store.find_reservation("HMSYNTH001")
    assert messages.send_message(backend, store, reservation, REPLY, deliver=True)
    assert [m.id for m in store.thread("HMSYNTH001")] == ["m1", "sent-ref1"]
    return reservation


def test_the_platforms_copy_replaces_a_reply_to_a_stay_outside_the_window(
        backend, store, clock, replied) -> None:
    backend.threads["1"].append(said("m2", Sender.host, REPLY, after=timedelta(seconds=20)))
    clock(minutes=2)
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert result.threads == 1, "read, although the stay ended 40 days ago"
    thread = store.thread("HMSYNTH001")
    assert [m.id for m in thread] == ["m1", "m2"] and not messages.in_delivery(thread)

    asked = read_by(backend)
    clock(minutes=22)
    assert messages.sync_messages(backend, store, today=TODAY, days=30).threads == 0
    assert asked == [], "settled: the conversation is outside the window again"


def test_a_reply_to_a_stay_outside_the_window_is_flagged_when_it_never_arrives(
        backend, store, clock, replied) -> None:
    clock(minutes=10)
    assert messages.sync_messages(backend, store, today=TODAY, days=30).threads == 1
    thread = store.thread("HMSYNTH001")
    assert thread[-1].id == "sent-ref1" and thread[-1].unconfirmed
    assert knowledge.awaiting_reply(thread), "it does not count as the owner's answer"
    assert unconfirmed_records(store) == [{"reservation": "HMSYNTH001",
                                           "characters": len(REPLY)}]

    # The notice stays for a week, and the conversation is read until it is gone.
    asked = read_by(backend)
    clock(days=7, minutes=9)
    messages.sync_messages(backend, store, today=TODAY, days=30)
    assert asked == ["1"] and store.thread("HMSYNTH001")[-1].unconfirmed
    clock(days=7, minutes=11)
    messages.sync_messages(backend, store, today=TODAY, days=30)
    assert [m.id for m in store.thread("HMSYNTH001")] == ["m1"]
    asked.clear()
    messages.sync_messages(backend, store, today=TODAY, days=30)
    assert asked == [] and len(unconfirmed_records(store)) == 1


def test_a_stay_read_only_for_its_reply_is_read_as_text(backend, store, clock, replied) -> None:
    """Its pictures are noted, not downloaded: the stay is outside the days covered."""
    backend.threads["1"].append(said(
        "m2", Sender.guest, "This one", after=timedelta(minutes=1),
        attachments=[Attachment(backend="fake", message_id="m2", inline_data=PNG)]))
    clock(minutes=2)
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert (result.threads, result.new_messages) == (1, 1)
    assert result.fresh_attachments == {}
    assert [(row.message_id, row.status)
            for row in store.thread_attachments("HMSYNTH001")] == [("m2", "skipped")]


def test_a_reply_to_a_booking_beyond_the_days_ahead_is_settled_too(store, clock) -> None:
    backend = FakeBackend()
    backend.delivers_later = True
    backend.now = lambda: SENT
    backend.reservations = [stay("1", 100, 103)]
    backend.threads["1"] = [said(
        "m1", Sender.guest, "Our IDs", after=timedelta(hours=-1),
        attachments=[Attachment(backend="fake", message_id="m1", inline_data=PNG)])]
    messages.sync_messages(backend, store, today=TODAY, days=30, ahead_days=7)
    assert store.thread("HMSYNTH001") == [], "100 days ahead is beyond the week asked for"
    store.upsert_reservations(backend.reservations)
    messages.send_message(backend, store, backend.reservations[0], REPLY, deliver=True)

    clock(minutes=10)
    result = messages.sync_messages(backend, store, today=TODAY, days=30, ahead_days=7)
    assert result.threads == 1 and result.fresh_attachments == {}
    thread = store.thread("HMSYNTH001")
    assert [m.id for m in thread] == ["m1", "sent-ref1"] and thread[-1].unconfirmed
    assert [row.status for row in store.thread_attachments("HMSYNTH001")] == ["skipped"]


def test_after_a_change_of_backend_the_conversation_is_read_where_the_stay_is_known(
        backend, store, clock, replied) -> None:
    other = FakeBackend()
    other.name = "other"
    asked = read_by(other)
    clock(minutes=10)
    messages.sync_messages(other, store, today=TODAY, days=30)
    assert asked == [], "the new backend has not listed that stay: it cannot ask for it"
    assert not store.thread("HMSYNTH001")[-1].unconfirmed

    # Once the stay is known through the new backend, the reply is looked for there.
    store.upsert_reservations([stay("77", -45, -40, backend="other")])
    other.threads["77"] = [said("x1", Sender.host, REPLY, after=timedelta(seconds=30),
                                reservation_id="77", backend="other")]
    messages.sync_messages(other, store, today=TODAY, days=30)
    assert asked == ["77"]
    assert not messages.in_delivery(store.thread("HMSYNTH001", "other"))


# ------------------------------------------------------- flagged before it is dropped


@pytest.fixture
def current(backend, store, clock):
    """A stay inside the window, read once, and a reply the platform never shows."""
    backend.reservations = [stay("1", 9, 13)]
    messages.sync_messages(backend, store, today=TODAY)
    messages.send_message(backend, store, store.find_reservation("HMSYNTH001"), REPLY,
                          deliver=True)
    return backend


def test_a_reply_first_looked_for_after_a_week_is_flagged_not_dropped(
        current, store, clock) -> None:
    """No sync ran for a week (the machine was off). The reply must not vanish without
    the owner ever having been told that it may not have arrived."""
    clock(days=7, minutes=5)
    messages.sync_messages(current, store, today=TODAY)
    thread = store.thread("HMSYNTH001")
    assert thread[-1].id == "sent-ref1" and thread[-1].unconfirmed
    assert len(unconfirmed_records(store)) == 1

    clock(days=14, minutes=4)
    messages.sync_messages(current, store, today=TODAY)
    assert store.thread("HMSYNTH001")[-1].unconfirmed, "a week from the flagging is not over"
    clock(days=14, minutes=6)
    messages.sync_messages(current, store, today=TODAY)
    assert [m.id for m in store.thread("HMSYNTH001")] == ["m1"]
    assert len(unconfirmed_records(store)) == 1


def test_a_flagged_reply_keeps_its_notice_for_a_week_from_the_flagging(
        current, store, clock) -> None:
    clock(days=6)
    messages.sync_messages(current, store, today=TODAY)
    assert store.thread("HMSYNTH001")[-1].unconfirmed
    clock(days=12, hours=23)
    messages.sync_messages(current, store, today=TODAY)
    assert store.thread("HMSYNTH001")[-1].unconfirmed, "flagged on day 6: kept until day 13"
    clock(days=13, minutes=1)
    messages.sync_messages(current, store, today=TODAY)
    assert [m.id for m in store.thread("HMSYNTH001")] == ["m1"]


def test_a_reply_flagged_without_a_time_is_dropped_a_week_after_it_was_sent(
        current, store, clock) -> None:
    """Rows flagged before the time of the flagging was kept: the week counts from the
    sending, as it did then."""
    store._db.execute("UPDATE messages SET raw = ? WHERE id = 'sent-ref1'",
                      ('{"unconfirmed": true}',))
    store._db.commit()
    clock(days=6, hours=23)
    messages.sync_messages(current, store, today=TODAY)
    assert store.thread("HMSYNTH001")[-1].unconfirmed
    clock(days=7, minutes=1)
    messages.sync_messages(current, store, today=TODAY)
    assert [m.id for m in store.thread("HMSYNTH001")] == ["m1"]
    assert unconfirmed_records(store) == [], "it was flagged, and audited, before"


def test_the_store_names_the_reservations_that_hold_a_kept_reply(current, store) -> None:
    assert store.kept_reply_keys() == ["HMSYNTH001"]
    current.threads["1"].append(said("m2", Sender.host, REPLY, after=timedelta(seconds=5)))
    messages.sync_messages(current, store, today=TODAY)
    assert store.kept_reply_keys() == []


# ------------------------------------------------ a conversation that cannot be read


def refusing(backend: FakeBackend, status: int = 404) -> list[str]:
    """Make the platform fail every reading this way; returns the conversations asked for."""
    asked: list[str] = []

    def reading(reservation_id: str) -> list[Message]:
        asked.append(reservation_id)
        raise BackendError(f"fake API error: HTTP {status} on GET /reservations/"
                           f"{reservation_id}/messages")

    backend.list_messages = reading  # type: ignore[method-assign]
    return asked


def test_a_reply_whose_conversation_cannot_be_read_is_flagged_and_then_dropped(
        backend, store, clock, replied) -> None:
    """The platform no longer hands out the conversation of a stay that ended. The reply
    to it must not stay "being delivered" for good, with an error at every run."""
    asked = refusing(backend)
    clock(hours=23)
    assert messages.sync_messages(backend, store, today=TODAY, days=30).failed == ["1"]
    last = store.thread("HMSYNTH001")[-1]
    assert last.pending and not last.unconfirmed, "less than a day: it may be a passing fault"
    assert unconfirmed_records(store) == []

    clock(days=1, minutes=1)
    messages.sync_messages(backend, store, today=TODAY, days=30)
    last = store.thread("HMSYNTH001")[-1]
    assert last.unconfirmed and last.unchecked
    assert knowledge.awaiting_reply(store.thread("HMSYNTH001"))
    assert unconfirmed_records(store) == [{"reservation": "HMSYNTH001",
                                           "characters": len(REPLY),
                                           "conversation": "not read"}]

    # The notice stays a week from the day it was set; the conversation is asked for until
    # then, in case it can be read after all.
    clock(days=8)
    messages.sync_messages(backend, store, today=TODAY, days=30)
    assert store.thread("HMSYNTH001")[-1].unchecked
    clock(days=8, minutes=2)
    messages.sync_messages(backend, store, today=TODAY, days=30)
    assert [m.id for m in store.thread("HMSYNTH001")] == ["m1"]
    assert store.kept_reply_keys() == []

    asked.clear()
    result = messages.sync_messages(backend, store, today=TODAY, days=30)
    assert asked == [] and result.failed == [], "no run fails for that conversation any more"
    assert len(unconfirmed_records(store)) == 1


def test_a_reading_that_works_later_settles_a_reply_flagged_while_it_could_not_be_read(
        backend, store, clock, replied) -> None:
    listing = backend.list_messages
    refusing(backend, 503)
    clock(days=2)
    messages.sync_messages(backend, store, today=TODAY, days=30)
    assert store.thread("HMSYNTH001")[-1].unchecked

    # The conversation can be read again and does not show the reply: the notice says so.
    backend.list_messages = listing  # type: ignore[method-assign]
    clock(days=2, minutes=20)
    assert messages.sync_messages(backend, store, today=TODAY, days=30).threads == 1
    last = store.thread("HMSYNTH001")[-1]
    assert last.unconfirmed and not last.unchecked
    assert len(unconfirmed_records(store)) == 1, "flagged once"

    # And when the platform's copy comes after all, it takes the place of the reply.
    backend.threads["1"].append(said("m2", Sender.host, REPLY, after=timedelta(seconds=20)))
    clock(days=2, minutes=40)
    messages.sync_messages(backend, store, today=TODAY, days=30)
    thread = store.thread("HMSYNTH001")
    assert [m.id for m in thread] == ["m1", "m2"] and not messages.in_delivery(thread)


def test_a_reply_whose_stay_the_active_backend_does_not_know_is_flagged_too(
        backend, store, clock, replied) -> None:
    """After a change of channel manager nobody can be asked for that conversation."""
    other = FakeBackend()
    other.name = "other"
    asked = read_by(other)
    clock(days=1, minutes=1)
    messages.sync_messages(other, store, today=TODAY, days=30)
    assert asked == [] and store.thread("HMSYNTH001")[-1].unchecked
    clock(days=8, minutes=2)
    messages.sync_messages(other, store, today=TODAY, days=30)
    assert [m.id for m in store.thread("HMSYNTH001")] == ["m1"]


def test_a_conversation_left_for_the_next_run_does_not_flag_its_reply(
        store, clock) -> None:
    """Not tried because the platform does not answer: nothing was learnt about it."""
    fake = FakeBackend()
    fake.delivers_later = True
    fake.now = lambda: SENT
    fake.reservations = [stay(str(n), n, n + 2, code=f"HMSYNTH{n:03}") for n in range(1, 7)]
    messages.sync_messages(fake, store, today=TODAY, days=30)
    messages.send_message(fake, store, store.find_reservation("HMSYNTH004"), REPLY,
                          deliver=True)
    asked = refusing(fake, 503)
    clock(days=3)
    result = messages.sync_messages(fake, store, today=TODAY, days=30)
    assert asked == ["1", "2", "3", "6"] and result.gave_up
    assert not store.thread("HMSYNTH004")[-1].unconfirmed


# ------------------------------------------------------------ a send that is on record


def sends(store) -> list[dict]:
    return [record["detail"] for record in store.audit_log()
            if record["action"] == "message.send"]


def test_a_reply_whose_answer_was_lost_is_on_record(backend, store, clock) -> None:
    """The request had left, so the reply may have gone out: the try is on record like a
    reply the platform took, with the kind of the fault and never its words."""
    messages.sync_messages(backend, store, today=TODAY, days=60)
    reservation = store.find_reservation("HMSYNTH001")

    def lost(reservation_id: str, body: str) -> Message | None:
        try:
            raise httpx.ReadTimeout("timed out")
        except httpx.ReadTimeout as exc:
            raise WriteError("network error talking to fake (ReadTimeout). The request had "
                             "been sent and may have been carried out: look on fake before "
                             "you repeat it.") from exc

    backend.send_message = lost  # type: ignore[method-assign]
    with pytest.raises(WriteError, match="may have been carried out"):
        messages.send_message(backend, store, reservation, REPLY, deliver=True)
    assert sends(store) == [{"reservation": "HMSYNTH001", "characters": len(REPLY),
                             "outcome": "unknown", "error": "ReadTimeout"}]
    assert REPLY not in str(store.audit_log())


@pytest.mark.parametrize("refusal", [
    NotSentError("fake takes two messages a minute for one reservation"),
    BackendError("fake API error: HTTP 422 on POST /reservations/1/messages"),
])
def test_a_reply_that_was_not_taken_is_not_on_record(backend, store, clock, refusal) -> None:
    messages.sync_messages(backend, store, today=TODAY, days=60)
    reservation = store.find_reservation("HMSYNTH001")

    def refused(reservation_id: str, body: str) -> Message | None:
        raise refusal

    backend.send_message = refused  # type: ignore[method-assign]
    with pytest.raises(type(refusal)):
        messages.send_message(backend, store, reservation, REPLY, deliver=True)
    assert sends(store) == []


# --------------------------------------------------- what the owner is told on sending

PASSWORD = "correct horse battery"


def test_the_page_promises_the_notice_after_a_sync_not_within_minutes(
        tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = FakeBackend()
    backend.delivers_later = True
    arrival = config.today() + timedelta(days=10)
    backend.reservations = [make_reservation("1", "HMSYNTH001", arrival=arrival,
                                             departure=arrival + timedelta(days=4))]
    state = WebState(config, secrets, backend)
    client = TestClient(create_app(state), follow_redirects=False)

    def csrf(page: str) -> str:
        return re.search(r'name="csrf" value="([^"]+)"', client.get(page).text).group(1)

    client.post("/login", data={"csrf": csrf("/login"), "password": PASSWORD})
    token = csrf("/")
    assert client.post("/sync", data={"csrf": token}).status_code == 303
    client.get("/")  # shows, and so clears, what the sync said
    sent = client.post("/messages/HMSYNTH001/send", data={"csrf": token, "body": "See you soon"})
    assert sent.status_code == 303
    page = " ".join(client.get("/messages/HMSYNTH001").text.split())
    assert "Message handed to fake, which delivers it in the background" in page
    assert "after the next sync" in page and "five minutes or more from now" in page
    assert "a few minutes from now" not in page

    # A day later its conversation still could not be read: the page says that, and not
    # that the conversation did not show it.
    later = datetime.now(UTC) + timedelta(days=1, minutes=5)
    monkeypatch.setattr(store_module, "_now", lambda: later.isoformat(timespec="seconds"))
    opened = state.open_store()
    opened.settle_unread("HMSYNTH001")
    opened.close()
    page = " ".join(client.get("/messages/HMSYNTH001").text.split())
    assert ("Sent from here, but the conversation at fake could not be read since: it may "
            "not have reached the guest.") in page
    assert "did not show it minutes later" not in page


def test_the_command_promises_the_notice_after_a_sync_not_within_minutes(
        tmp_path, monkeypatch) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(path))
    monkeypatch.setenv("COLUMNS", "200")
    backend = FakeBackend()
    backend.delivers_later = True
    arrival = load_config().today() + timedelta(days=10)
    backend.reservations = [make_reservation("1", "HMSYNTH001", arrival=arrival,
                                             departure=arrival + timedelta(days=4))]
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    runner = CliRunner()
    assert runner.invoke(cli.app, ["reservations", "sync"]).exit_code == 0
    sent = runner.invoke(cli.app, ["messages", "send", "1", "--text", "See you soon", "--send"])
    text = " ".join(sent.output.split())
    assert sent.exit_code == 0 and "Handed to fake, which delivers it in the background" in text
    assert "after the next sync" in text and "five minutes or more from now" in text
    assert "a few minutes from now" not in text

    later = datetime.now(UTC) + timedelta(days=1, minutes=5)
    monkeypatch.setattr(store_module, "_now", lambda: later.isoformat(timespec="seconds"))
    opened = store_module.Store(tmp_path / "db" / "r.db")
    opened.settle_unread("HMSYNTH001")
    opened.close()
    shown = " ".join(runner.invoke(cli.app, ["messages", "show", "1"]).output.split())
    assert ("sent from here, but the conversation at fake could not be read since: it may "
            "not have reached the guest") in shown
