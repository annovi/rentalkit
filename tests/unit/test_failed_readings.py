"""An HTTP 403 for one conversation is about that conversation when the platform gives
others.

The client raises HTTP 403 as an AuthError. A run that ended there would never get past
that conversation: the ones behind it stay unread and their pictures are not fetched,
run after run, with advice (new credentials) that cannot help. So a run goes on, and
takes the 403 for that conversation's refusal as soon as the platform is seen to give
another conversation to the same credentials: in the run itself, or as a control (one
that was read before). Only when nothing shows that is the error raised. HTTP 401 ends
a run at once, as it always did.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from rentalkit.errors import AuthError, BackendError, RateLimitError
from rentalkit.models import Attachment, Message, Sender
from rentalkit.services import documents, messages
from rentalkit.services.documents import Vault
from rentalkit.services.sync import LAST_ERROR_KEY, sync_all
from rentalkit.store import MAX_REFUSALS, Store
from tests.fakes import PNG, FakeBackend, make_reservation

TODAY = date(2027, 3, 1)
# What a platform may put into its answer: it must never reach a record or a report.
PLATFORM_WORDS = "Ada Example may not be shown"


def code(n: int) -> str:
    return f"HMSYNTH{n:03}"


def picture(n: int) -> bytes:
    return PNG + f"-of-stay-{n}".encode()


class Platform(FakeBackend):
    """Stays 1 to `stays`, each with one picture in its conversation: ahead of today, in
    the days a sync reads, or long ago (the later the number, the later the arrival).
    `answers` makes a conversation answer with an HTTP status instead, the way the client
    raises it. Every reading asked for is noted, in order."""

    def __init__(self, stays: int, *, ahead: bool = False, today: date = TODAY) -> None:
        super().__init__()
        self.today = today
        self.asked: list[str] = []
        self.answers: dict[str, int] = {}
        for n in range(1, stays + 1):
            self.add(n, ahead=ahead)

    def add(self, n: int, *, ahead: bool) -> None:
        arrival = (self.today + timedelta(days=n) if ahead
                   else self.today - timedelta(days=400 - 30 * n))
        self.reservations.append(make_reservation(
            str(n), code(n), arrival=arrival, departure=arrival + timedelta(days=2)))
        self.threads[str(n)] = [Message(
            backend="fake", id=f"m{n}", reservation_id=str(n), sender=Sender.guest,
            sent_at=datetime(2027, 2, 1, 9, 0, tzinfo=UTC), body="my ID",
            attachments=[Attachment(backend="fake", message_id=f"m{n}",
                                    url=f"https://files.example.invalid/m{n}")])]
        self.blobs[(f"m{n}", 0)] = picture(n)

    def list_messages(self, reservation_id: str) -> list[Message]:
        self.asked.append(reservation_id)
        status = self.answers.get(reservation_id)
        what = f"GET /reservations/{reservation_id}/messages"
        if status == 401:
            raise AuthError(f"fake rejected the credentials (HTTP 401) on {what} "
                            f"({PLATFORM_WORDS}). Store new ones with `rentalkit auth setup`.")
        if status == 403:
            raise AuthError(
                "fake accepts the credentials but does not let them do this (HTTP 403 on "
                f"{what} ({PLATFORM_WORDS})). Create credentials that may read this and "
                "store them with `rentalkit auth setup`.")
        if status == 429:
            raise BackendError("fake takes no more requests of this kind for the moment "
                               f"(HTTP 429 on {what}): try again in a minute")
        if status is not None:
            raise BackendError(f"fake API error: HTTP {status} on {what} ({PLATFORM_WORDS})")
        return super().list_messages(reservation_id)


def earlier(store: Store, backend: Platform) -> None:
    """Store every conversation the way an earlier version left the older ones: the text,
    with nothing on record about what it announces or about the reading."""
    store.upsert_reservations(backend.reservations)
    for reservation in backend.reservations:
        store.upsert_messages(reservation, backend.threads[reservation.backend_id],
                              attachments=False)
    store._db.execute("DELETE FROM attachments")
    store._db.execute("DELETE FROM thread_readings")
    store._db.commit()


def read_before(store: Store, backend: Platform, n: int, *, at: str | None = None) -> None:
    """The conversation of stay `n` as a run of this version read it (at `at`)."""
    reservation = next(r for r in backend.reservations if r.backend_id == str(n))
    store.upsert_reservations([reservation])
    store.upsert_messages(reservation, backend.threads[str(n)], attachments=True)
    if at:
        store._db.execute("UPDATE thread_readings SET read_at = ? WHERE res_key = ?",
                          (at, code(n)))
        store._db.commit()


def tries_on_record(store: Store) -> dict[str, int]:
    """The conversations with a failed try on record, each with its count of refusals."""
    rows = store._db.execute("SELECT res_key, refusals FROM thread_readings "
                             "WHERE failed_at IS NOT NULL ORDER BY res_key").fetchall()
    return {row["res_key"]: row["refusals"] for row in rows}


def synced(backend: Platform, store: Store) -> messages.MessageSync:
    backend.asked.clear()
    return messages.sync_messages(backend, store, today=TODAY, days=30)


def past(backend: Platform, store: Store, vault: Vault) -> documents.DocSync:
    backend.asked.clear()
    return documents.sync_documents(backend, store, vault, past=True)


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


# ---------------------------------------------------------------------- the rule


def test_a_403_is_held_until_the_run_is_given_a_conversation(store) -> None:
    backend = Platform(3)
    rule = messages.FailedReadings(backend, store)
    backend.answers = {"1": 403}
    with pytest.raises(AuthError) as refused:
        backend.list_messages("1")
    assert rule.failed(code(1), refused.value) == messages.REFUSED
    assert tries_on_record(store) == {code(1): 0}, \
        "the failed try is on record at once, so that it comes behind the others; no count"
    assert store.refusals("fake") == {}

    rule.given(code(2))
    assert store.refusals("fake") == {code(1): (1, "HTTP 403")}, \
        "these credentials read conversations: the 403 was about that one"
    with pytest.raises(AuthError) as refused:
        backend.list_messages("1")
    rule.failed(code(3), refused.value)
    assert store.refusals("fake")[code(3)] == (1, "HTTP 403"), "and so is every later one"
    rule.close()


def test_a_run_that_was_given_nothing_raises_the_403_when_it_closes(store) -> None:
    backend = Platform(2)
    backend.answers = {"1": 403}
    rule = messages.FailedReadings(backend, store)
    with pytest.raises(AuthError) as refused:
        backend.list_messages("1")
    rule.failed(code(1), refused.value)
    with pytest.raises(AuthError, match="HTTP 403"):
        rule.close()
    assert store.refusals("fake") == {}, "nothing showed that it was about that one"
    rule.close()  # raised once


def test_other_refusals_count_at_once_and_no_answer_never_counts(store) -> None:
    backend = Platform(3)
    rule = messages.FailedReadings(backend, store, limit=2)
    assert rule.failed(code(1), BackendError("fake API error: HTTP 404 on GET /x")) \
        == messages.REFUSED
    assert store.refusals("fake") == {code(1): (1, "HTTP 404")}
    for key in (code(2), code(3)):
        assert not rule.stopped
        assert rule.failed(key, BackendError("fake API error: HTTP 503 on GET /x")) \
            == messages.NO_ANSWER
    assert rule.stopped, "two in a row without an answer: the run stops asking"
    assert store.refusals("fake") == {code(1): (1, "HTTP 404")}
    assert tries_on_record(store) == {code(1): 1, code(2): 0, code(3): 0}
    assert rule.unanswered == {code(2), code(3)}, "the ones that got no answer, by name"
    rule.close()


def test_a_conversation_the_step_before_could_not_read_is_not_counted_a_second_time(
    store,
) -> None:
    """The reading of the messages counted what it was answered. The download step that
    follows it in the same run asks again for a conversation whose picture waits: that
    is the same refusal, not a second one, and an HTTP 403 for it is not held either."""
    backend = Platform(3)
    store.note_reading_failed("fake", code(1), refused="HTTP 404")  # the step before
    rule = messages.FailedReadings(backend, store, before={code(1), code(2)})
    assert rule.failed(code(1), BackendError("fake API error: HTTP 404 on GET /x")) \
        == messages.REFUSED
    assert store.refusals("fake") == {code(1): (1, "HTTP 404")}, "still the one refusal"
    backend.answers = {"2": 403}
    with pytest.raises(AuthError) as refused:
        backend.list_messages("2")
    assert rule.failed(code(2), refused.value) == messages.REFUSED
    backend.asked.clear()
    rule.close()  # nothing is held: no control is asked for, and nothing is raised
    assert backend.asked == [] and tries_on_record(store) == {code(1): 1, code(2): 0}

    assert rule.failed(code(3), BackendError("fake API error: HTTP 404 on GET /x")) \
        == messages.REFUSED
    assert store.refusals("fake")[code(3)] == (1, "HTTP 404"), \
        "one only this step asked for counts as before"


def test_an_answer_this_program_cannot_handle_is_no_refusal_whatever_its_text(store) -> None:
    rule = messages.FailedReadings(Platform(1), store)
    assert rule.failed(code(1), KeyError("HTTP 404")) == messages.NO_ANSWER
    assert store.refusals("fake") == {} and rule.in_a_row == 1


def test_the_limit_of_readings_a_minute_counts_for_nothing_in_the_rule(store) -> None:
    rule = messages.FailedReadings(Platform(1), store, limit=2)
    wait = BackendError("fake takes no more requests of this kind for the moment "
                        "(HTTP 429 on GET /x): try again in a minute")
    rule.failed(code(1), BackendError("fake API error: HTTP 503 on GET /x"))
    assert rule.failed(code(2), wait) == messages.TOO_SOON
    assert rule.in_a_row == 1 and not rule.stopped, "it neither counts nor starts again"
    assert store.refusals("fake") == {} and rule.unanswered == {code(1)}


@pytest.mark.parametrize("error", [
    AuthError("fake rejected the credentials (HTTP 401) on GET /x. Store new ones."),
    AuthError("no credentials stored for fake")])
def test_an_error_about_the_credentials_themselves_is_raised_as_it_is(store, error) -> None:
    rule = messages.FailedReadings(Platform(1), store)
    with pytest.raises(AuthError) as raised:
        rule.failed(code(1), error)
    assert raised.value is error and tries_on_record(store) == {}


# ------------------------------------------------------------------- the control


def test_the_control_asks_the_conversation_read_last_and_stores_nothing(store) -> None:
    backend = Platform(3)
    for n in (1, 2, 3):
        read_before(store, backend, n, at=f"2027-02-0{n}T10:00:00+00:00")
    backend.threads["3"].append(Message(backend="fake", id="new", reservation_id="3",
                                        sender=Sender.guest, body="one more"))
    assert messages.control_reading(backend, store) == messages.GIVEN
    assert backend.asked == ["3"]
    assert [m.id for m in store.thread(code(3))] == ["m3"], "only looked at"


def test_the_control_passes_over_what_is_refused_itself_or_asks_to_wait(store) -> None:
    backend = Platform(5)
    for n in range(1, 6):
        read_before(store, backend, n, at=f"2027-02-0{n}T10:00:00+00:00")
    backend.answers = {"5": 403, "4": 429}
    assert messages.control_reading(backend, store) == messages.GIVEN
    assert backend.asked == ["5", "4", "3"]


def test_at_most_three_conversations_are_asked_as_the_control(store) -> None:
    backend = Platform(5)
    for n in range(1, 6):
        read_before(store, backend, n, at=f"2027-02-0{n}T10:00:00+00:00")
    backend.answers = {str(n): 404 for n in range(1, 6)}
    assert messages.control_reading(backend, store) == messages.NOT_GIVEN
    assert backend.asked == ["5", "4", "3"]
    assert store.refusals("fake") == {}, "what the control is answered is not put on record"


def test_a_control_that_gets_no_answer_ends_the_check(store) -> None:
    backend = Platform(3)
    for n in (1, 2, 3):
        read_before(store, backend, n, at=f"2027-02-0{n}T10:00:00+00:00")
    backend.answers = {"3": 503}
    assert messages.control_reading(backend, store) == messages.NO_ANSWER
    assert backend.asked == ["3"]


def test_the_control_is_none_of_those_left_out_and_none_that_failed_since(store) -> None:
    backend = Platform(4)
    for n in (1, 2, 3, 4):
        read_before(store, backend, n, at=f"2027-02-0{n}T10:00:00+00:00")
    store.note_reading_failed("fake", code(3))
    assert store.last_read_threads("fake") == [code(4), code(2), code(1)]
    assert messages.control_reading(backend, store, {code(4)}) == messages.GIVEN
    assert backend.asked == ["2"]


def test_without_a_conversation_read_before_there_is_no_control(store) -> None:
    backend = Platform(3)
    earlier(store, backend)
    assert store.last_read_threads("fake") == []
    assert messages.control_reading(backend, store) == messages.NOT_GIVEN
    assert backend.asked == []


def test_a_conversation_of_another_backend_is_no_control(store) -> None:
    backend = Platform(1)
    read_before(store, backend, 1)
    store._db.execute("UPDATE thread_readings SET backend = 'other'")
    store._db.commit()
    assert store.last_read_threads("fake") == []
    assert store.last_read_threads("other") == [], "its reservation is known from fake only"


@pytest.mark.parametrize(("status", "error"), [(401, AuthError), (None, RateLimitError)])
def test_what_ends_a_run_ends_the_control_too(store, status, error) -> None:
    backend = Platform(1)
    read_before(store, backend, 1)
    if status:
        backend.answers = {"1": status}
    else:
        def limited(reservation_id: str) -> list[Message]:
            raise RateLimitError("fake: still rate limited (HTTP 429) after 5 tries")
        backend.list_messages = limited  # type: ignore[method-assign]
    with pytest.raises(error):
        messages.control_reading(backend, store)


# ------------------------------------------------------- the sync of the messages


def test_a_conversation_answered_403_does_not_stop_the_others(store) -> None:
    backend = Platform(6, ahead=True)
    backend.answers = {"3": 403}
    result = synced(backend, store)
    assert backend.asked == ["1", "2", "3", "4", "5", "6"]
    assert result.threads == 5 and not result.gave_up
    assert (result.failed, result.reasons) == (["3"], {"3": "HTTP 403"})
    assert result.codes == {"3": code(3)}, "the booking code of each failed conversation"
    assert sorted(result.fresh_attachments) == [(f"m{n}", 0) for n in (1, 2, 4, 5, 6)]
    assert store.refusals("fake") == {code(3): (1, "HTTP 403")}
    assert PLATFORM_WORDS not in str(store.refusals("fake")) + result.failures()

    for _ in range(MAX_REFUSALS - 1):
        synced(backend, store)
    assert store.refused_threads("fake") == {code(3): "HTTP 403"}, \
        "never read and refused again: put aside"


def test_a_403_for_the_first_conversation_asked_for_counts_once_another_is_given(
    store,
) -> None:
    backend = Platform(4, ahead=True)
    backend.answers = {"1": 403}
    result = synced(backend, store)
    assert backend.asked == ["1", "2", "3", "4"]
    assert result.threads == 3 and result.failed == ["1"]
    assert store.refusals("fake") == {code(1): (1, "HTTP 403")}


def test_when_every_conversation_answers_403_the_run_ends_after_three_readings(
    store,
) -> None:
    backend = Platform(8, ahead=True)
    backend.answers = {str(n): 403 for n in range(1, 9)}
    for _ in range(2):
        result = messages.MessageSync()
        backend.asked.clear()
        with pytest.raises(AuthError, match=r"accepts the credentials .*HTTP 403"):
            messages.sync_messages(backend, store, today=TODAY, days=30, result=result)
        assert backend.asked == ["1", "2", "3"], "not every conversation of two years"
        assert result.failed == ["1", "2", "3"], "the caller still has what was noted"
    assert store.refusals("fake") == {} and store.refused_threads("fake") == {}, \
        "credentials that read no conversation say nothing about any of them"

    backend.answers.clear()
    assert synced(backend, store).threads == 8, "with access, each one is read"


def test_one_that_was_read_before_shows_that_three_403_are_about_those_three(store) -> None:
    backend = Platform(8, ahead=True)
    assert synced(backend, store).threads == 8
    backend.answers = {"1": 403, "2": 403, "3": 403}
    result = synced(backend, store)
    assert backend.asked[:3] == ["1", "2", "3"]
    assert backend.asked[3] in ("4", "5", "6", "7", "8"), "the control, read before"
    assert backend.asked[4:] == ["4", "5", "6", "7", "8"], "and the reading goes on"
    assert result.threads == 5 and result.failed == ["1", "2", "3"] and not result.gave_up
    assert store.refusals("fake") == {code(n): (1, "HTTP 403") for n in (1, 2, 3)}


def test_at_the_end_of_a_run_the_control_decides_about_a_403_still_held(store) -> None:
    backend = Platform(2, ahead=True)
    backend.add(9, ahead=False)  # an older stay, outside the days a sync reads
    read_before(store, backend, 9)
    backend.threads["9"].append(Message(backend="fake", id="new", reservation_id="9",
                                        sender=Sender.guest, body="one more"))
    backend.answers = {"1": 403, "2": 403}
    result = synced(backend, store)
    assert backend.asked == ["1", "2", "9"]
    assert result.failed == ["1", "2"] and result.threads == 0
    assert store.refusals("fake") == {code(1): (1, "HTTP 403"), code(2): (1, "HTTP 403")}
    assert [m.id for m in store.thread(code(9))] == ["m9"], "the control is only looked at"


def test_without_a_control_a_run_that_was_given_nothing_ends_as_no_access(store) -> None:
    backend = Platform(2, ahead=True)
    backend.answers = {"1": 403, "2": 403}
    backend.asked.clear()
    with pytest.raises(AuthError, match="HTTP 403"):
        messages.sync_messages(backend, store, today=TODAY, days=30)
    assert backend.asked == ["1", "2"]
    assert store.refusals("fake") == {} and tries_on_record(store) == {code(1): 0, code(2): 0}


def test_a_control_that_is_refused_too_leaves_the_403_an_error_about_the_access(
    store,
) -> None:
    backend = Platform(3, ahead=True)
    backend.add(9, ahead=False)
    read_before(store, backend, 9)
    backend.answers = {"1": 403, "2": 403, "3": 403, "9": 403}
    backend.asked.clear()
    with pytest.raises(AuthError, match="HTTP 403"):
        messages.sync_messages(backend, store, today=TODAY, days=30)
    assert backend.asked == ["1", "2", "3", "9"]
    assert store.refusals("fake") == {}


def test_a_403_followed_by_a_platform_that_stops_answering_is_raised_without_a_control(
    store,
) -> None:
    backend = Platform(8, ahead=True)
    backend.add(9, ahead=False)
    read_before(store, backend, 9)
    backend.answers = {"1": 403, **{str(n): 503 for n in range(2, 9)}}
    result = messages.MessageSync()
    backend.asked.clear()
    with pytest.raises(AuthError, match="HTTP 403"):
        messages.sync_messages(backend, store, today=TODAY, days=30, result=result)
    assert backend.asked == ["1", "2", "3", "4", "8"], \
        "three in a row without an answer and one from the other end; no control after that"
    assert result.gave_up and store.refusals("fake") == {}


def refused_alone_before(backend: Platform, store: Store, n: int) -> None:
    """Two runs in which the conversation of stay `n` alone answered HTTP 403 while the
    others were handed out: its refusal is counted, with that answer."""
    backend.answers = {str(n): 403}
    for _ in range(2):
        synced(backend, store)
    assert store.refusals("fake") == {code(n): (2, "HTTP 403")}


def test_a_403_on_record_as_its_conversations_refusal_is_not_raised_when_the_platform_stops(
    store,
) -> None:
    """Earlier runs showed that this 403 is about the one conversation. In a run in
    which the others get no answer nothing new can be shown, and nothing needs to be:
    the run must report a platform that does not answer, not ask for new credentials."""
    backend = Platform(8, ahead=True)
    refused_alone_before(backend, store, 1)
    backend.answers = {"1": 403, **{str(n): 503 for n in range(2, 9)}}
    result = synced(backend, store)  # nothing is raised
    assert backend.asked == ["1", "2", "3", "4", "8"], "and no control is asked for"
    assert result.gave_up and result.threads == 0
    assert result.failures() == (
        f"HTTP 403 (reservation {code(1)}); HTTP 503 (reservations {code(2)}, {code(3)}, "
        f"{code(4)}, {code(8)}); not tried: the platform does not answer; the next run "
        "retries (3 conversations)")
    assert store.refusals("fake") == {code(1): (2, "HTTP 403")}, "no count is added"


def test_a_403_on_record_is_not_raised_when_the_control_gets_no_answer_either(store) -> None:
    """Too few conversations for the run to stop asking: it closes with the control,
    and that gets no answer."""
    backend = Platform(3, ahead=True)
    backend.add(9, ahead=False)
    read_before(store, backend, 9)
    refused_alone_before(backend, store, 1)
    backend.answers = {"1": 403, "2": 503, "3": 503, "9": 503}
    result = synced(backend, store)
    assert backend.asked == ["1", "2", "3", "9"]
    assert not result.gave_up and result.failed == ["1", "2", "3"]
    assert store.refusals("fake") == {code(1): (2, "HTTP 403")}


def test_a_403_on_record_is_still_raised_when_the_control_is_refused_too(store) -> None:
    """The credentials may really have lost the right to read conversations: what is
    on record for one of them does not speak against that."""
    backend = Platform(3, ahead=True)
    backend.add(9, ahead=False)
    read_before(store, backend, 9)
    refused_alone_before(backend, store, 1)
    backend.answers = {"1": 403, "2": 403, "3": 403, "9": 403}
    backend.asked.clear()
    with pytest.raises(AuthError, match="HTTP 403"):
        messages.sync_messages(backend, store, today=TODAY, days=30)
    assert backend.asked == ["1", "2", "3", "9"]
    assert store.refusals("fake") == {code(1): (2, "HTTP 403")}


def test_a_403_with_another_answer_on_record_is_raised_when_the_platform_stops(store) -> None:
    """What is on record for the conversation is an HTTP 404: nothing ever showed that a
    403 for it is about that conversation."""
    backend = Platform(8, ahead=True)
    backend.answers = {"1": 404}
    synced(backend, store)
    assert store.refusals("fake") == {code(1): (1, "HTTP 404")}
    backend.answers = {"1": 403, **{str(n): 503 for n in range(2, 9)}}
    with pytest.raises(AuthError, match="HTTP 403"):
        messages.sync_messages(backend, store, today=TODAY, days=30)


def test_http_401_ends_the_sync_of_the_messages_at_once(store) -> None:
    backend = Platform(4, ahead=True)
    backend.answers = {"2": 401}
    backend.asked.clear()
    with pytest.raises(AuthError, match="HTTP 401"):
        messages.sync_messages(backend, store, today=TODAY, days=30)
    assert backend.asked == ["1", "2"]
    assert tries_on_record(store) == {}, "nothing is said about the conversation"


def test_the_limit_of_readings_a_minute_does_not_start_the_count_of_a_stop_again(
    store,
) -> None:
    backend = Platform(8, ahead=True)
    backend.answers = {"1": 503, "2": 503, "3": 429, "4": 503}
    result = synced(backend, store)
    assert backend.asked == ["1", "2", "3", "4", "8", "5", "6", "7"], (
        "three without an answer, with one that only asks to wait between them: one more "
        "from the other end, which answers, so the reading goes on")
    assert result.threads == 4 and not result.gave_up


# --------------------------------------------- the reading of earlier conversations


def test_an_earlier_conversation_answered_403_does_not_stop_the_others(store, vault) -> None:
    assert MAX_REFUSALS == 2
    backend = Platform(6)
    earlier(store, backend)
    backend.answers = {"4": 403}
    first = past(backend, store, vault)
    assert backend.asked == ["6", "5", "4", "3", "2", "1"]
    assert (first.earlier_read, first.stored) == (5, 5), "what the others hold is fetched"
    assert first.earlier_failed == [code(4)] and first.earlier_refused == {}
    assert store.refusals("fake") == {code(4): (1, "HTTP 403")}

    second = past(backend, store, vault)
    assert backend.asked[0] == "4" and len(backend.asked) == 2, \
        "only that one is left; one read before shows that the others are still given"
    assert second.earlier_refused == {code(4): "HTTP 403"}
    assert (second.earlier_left, second.earlier_failed) == (0, [])
    assert store.refused_threads("fake") == {code(4): "HTTP 403"}

    third = past(backend, store, vault)
    assert backend.asked == [] and third.earlier_refused == {}, "put aside: not asked again"


def test_a_403_for_the_first_earlier_conversation_counts_once_another_is_given(
    store, vault
) -> None:
    backend = Platform(3)
    earlier(store, backend)
    backend.answers = {"3": 403}
    result = past(backend, store, vault)
    assert backend.asked == ["3", "2", "1"]
    assert (result.earlier_read, result.stored, result.earlier_failed) == (2, 2, [code(3)])
    assert store.refusals("fake") == {code(3): (1, "HTTP 403")}


def test_when_every_earlier_conversation_answers_403_the_run_ends_after_three_readings(
    store, vault
) -> None:
    backend = Platform(6)
    earlier(store, backend)
    backend.answers = {str(n): 403 for n in range(1, 7)}
    backend.asked.clear()
    with pytest.raises(AuthError, match="HTTP 403"):
        documents.sync_documents(backend, store, vault, past=True, relists=300)
    assert backend.asked == ["6", "5", "4"], "not three hundred"
    assert store.refusals("fake") == {}
    assert store.unchecked_threads("fake") == [code(n) for n in (3, 2, 1, 6, 5, 4)], \
        "the three that were tried come behind the others next time"

    backend.asked.clear()
    with pytest.raises(AuthError, match="HTTP 403"):
        documents.sync_documents(backend, store, vault, past=True, relists=300)
    assert backend.asked == ["3", "2", "1"]
    assert store.refused_threads("fake") == {}, "two such runs put nothing aside"

    backend.answers.clear()
    result = past(backend, store, vault)
    assert (result.earlier_read, result.earlier_left, result.stored) == (6, 0, 6)


def test_http_401_ends_the_reading_of_earlier_conversations_at_once(store, vault) -> None:
    backend = Platform(3)
    earlier(store, backend)
    backend.answers = {"2": 401}
    backend.asked.clear()
    with pytest.raises(AuthError, match="HTTP 401"):
        documents.sync_documents(backend, store, vault, past=True)
    assert backend.asked == ["3", "2"]
    assert tries_on_record(store) == {}
    assert len(store.documents()) == 1, "what was read before the error is stored"


# ------------------------------------- the conversations of pictures that wait


def waiting_pictures(store: Store, backend: Platform) -> None:
    """Every conversation was read by this version, and its picture still waits: a run
    has to read the conversation again for a link."""
    for n in range(1, len(backend.reservations) + 1):
        read_before(store, backend, n)


def test_a_403_for_the_conversation_of_a_waiting_picture_does_not_stop_the_others(
    store, vault
) -> None:
    backend = Platform(4)
    waiting_pictures(store, backend)
    backend.answers = {"2": 403}
    result = documents.sync_documents(backend, store, vault)
    assert sorted(backend.asked) == ["1", "2", "3", "4"]
    assert result.stored == 3 and result.failed == ["m2"], "a try that may work next time"
    (row,) = store.thread_attachments(code(2))
    assert (row.status, row.attempts) == ("pending", 1)
    assert row.error == "the conversation could not be read again (AuthError)"
    assert store.refusals("fake") == {code(2): (1, "HTTP 403")}


def test_when_every_conversation_of_a_waiting_picture_answers_403_the_run_ends(
    store, vault
) -> None:
    backend = Platform(8)
    waiting_pictures(store, backend)
    backend.answers = {str(n): 403 for n in range(1, 9)}
    with pytest.raises(AuthError, match="HTTP 403"):
        documents.sync_documents(backend, store, vault)
    assert len(backend.asked) == 6 and len(set(backend.asked)) == 6, \
        "three, and three of the others as the control: refused too. Not all eight"
    assert {(row.status, row.attempts) for row in store.attachments("fake", ["pending"])} == {
        ("pending", 0)}, "no try of a picture is used by an error about the access"
    assert store.refusals("fake") == {}


# ------------------------------------------- one conversation, asked for by the owner


def test_asking_for_one_conversation_that_answers_403_says_so_when_others_are_given(
    store, vault
) -> None:
    backend = Platform(2)
    read_before(store, backend, 1)
    earlier_one = backend.reservations[1]
    store.upsert_reservations([earlier_one])
    backend.answers = {"2": 403}
    with pytest.raises(BackendError) as refused:
        documents.fetch_thread(backend, store, vault, earlier_one)
    assert not isinstance(refused.value, AuthError), "new credentials would change nothing"
    assert str(refused.value) == (
        "fake refuses this one conversation (HTTP 403), while it gives others with the "
        "same credentials: new credentials would not change that")
    assert backend.asked == ["2", "1"]
    assert store.refusals("fake") == {code(2): (1, "HTTP 403")}
    assert messages.failure_reason(refused.value) == "HTTP 403"


def test_asking_for_one_conversation_that_answers_403_is_an_error_about_the_access_else(
    store, vault
) -> None:
    backend = Platform(2)
    store.upsert_reservations(backend.reservations)
    backend.answers = {"2": 403}
    with pytest.raises(AuthError, match="HTTP 403"):
        documents.fetch_thread(backend, store, vault, backend.reservations[1])
    assert backend.asked == ["2"] and tries_on_record(store) == {}

    read_before(store, backend, 1)
    backend.answers = {"2": 403, "1": 403}
    with pytest.raises(AuthError, match="HTTP 403"):
        documents.fetch_thread(backend, store, vault, backend.reservations[1])
    assert store.refusals("fake") == {}, "the control was refused too"


@pytest.mark.parametrize(("status", "counted"), [(404, 1), (503, 0), (429, 0)])
def test_other_answers_to_one_conversation_asked_for_are_treated_as_before(
    store, vault, status, counted
) -> None:
    backend = Platform(2)
    read_before(store, backend, 1)
    store.upsert_reservations(backend.reservations)
    backend.answers = {"2": status}
    with pytest.raises(BackendError, match=f"HTTP {status}"):
        documents.fetch_thread(backend, store, vault, backend.reservations[1])
    assert backend.asked == ["2"], "no control"
    assert tries_on_record(store) == {code(2): counted}


# ------------------------------------------------------------- the scheduled sync


def test_a_scheduled_sync_reads_the_others_and_stores_their_pictures(
    store, vault, config
) -> None:
    backend = Platform(5, ahead=True, today=config.today())
    backend.answers = {"2": 403}
    report = sync_all(backend, store, vault, config, reader=lambda data, ext: [])
    assert backend.asked == ["1", "2", "3", "4", "5"]
    assert (report.threads, report.documents_stored) == (4, 4)
    assert store.refusals("fake") == {code(2): (1, "HTTP 403")}
    assert not any("auth setup" in line for line in report.errors), \
        "nothing asks for new credentials"


def stored_with_a_waiting_picture(store: Store, backend: Platform, n: int) -> None:
    """The conversation of stay `n` as a version before the readings were recorded left
    it: its text is stored, its picture waits, and no reading is on record."""
    read_before(store, backend, n)
    store._db.execute("DELETE FROM thread_readings WHERE res_key = ?", (code(n),))
    store._db.commit()


@pytest.mark.parametrize("status", [404, 403])
def test_one_refusal_in_one_run_is_one_refusal_also_when_both_steps_ask(
    store, vault, config, status
) -> None:
    """The reading of the messages is refused a conversation; the download step asks for
    it again seconds later, because a picture of it waits. Counted twice, a single
    passing refusal would put the conversation aside in the run that says "the next run
    asks for them again"."""
    assert MAX_REFUSALS == 2
    backend = Platform(4, ahead=True, today=config.today())
    store.upsert_reservations(backend.reservations)
    stored_with_a_waiting_picture(store, backend, 2)
    assert store.unchecked_threads("fake") == [code(2)]
    backend.answers = {"2": status}
    report = sync_all(backend, store, vault, config, reader=lambda data, ext: [])
    assert backend.asked == ["1", "2", "3", "4", "2"], \
        "asked for again for its picture, as before; and no control after that"
    assert report.errors == [
        "messages: 1 conversation(s) were refused by fake. The next run asks for them "
        f"again. HTTP {status} (reservation {code(2)})"]
    assert store.refusals("fake") == {code(2): (1, f"HTTP {status}")}
    assert store.refused_threads("fake") == {}, "not put aside after one refusal"
    assert store.unchecked_threads("fake") == [code(2)], "still offered to --past"
    (row,) = store.thread_attachments(code(2))
    assert (row.status, row.attempts) == ("pending", 1), "the picture has used its try"

    backend.asked.clear()
    sync_all(backend, store, vault, config, reader=lambda data, ext: [])
    assert store.refused_threads("fake") == {code(2): f"HTTP {status}"}, \
        "refused at a second run: now it is put aside"


def test_a_conversation_only_the_download_step_asks_for_is_counted_there(
    store, vault, config
) -> None:
    """The stay lies before the days the sync reads, so the reading of the messages does
    not ask for it. Its picture waits: the download step does, and its refusal counts."""
    backend = Platform(3, ahead=True, today=config.today())
    backend.add(4, ahead=False)
    store.upsert_reservations(backend.reservations)
    stored_with_a_waiting_picture(store, backend, 4)
    backend.answers = {"4": 404}
    sync_all(backend, store, vault, config, reader=lambda data, ext: [])
    assert backend.asked == ["1", "2", "3", "4"]
    assert store.refusals("fake") == {code(4): (1, "HTTP 404")}


def test_a_scheduled_run_reports_the_outage_and_not_the_403_it_knows_about(
    store, vault, config
) -> None:
    """The conversation is refused at every run and the run says so in a note. When the
    platform then stops answering for the others, the first line (the one kept for the
    Overview) must not tell the owner to create new credentials, and the run goes on
    with its other steps."""
    backend = Platform(8, ahead=True, today=config.today())
    backend.answers = {"1": 403}
    for _ in range(2):
        report = sync_all(backend, store, vault, config, reader=lambda data, ext: [])
    assert report.ok and "refuses it at every run (HMSYNTH001: HTTP 403)" in report.notes[0]

    backend.answers = {"1": 403, **{str(n): 503 for n in range(2, 9)}}
    backend.asked.clear()
    report = sync_all(backend, store, vault, config, reader=lambda data, ext: [])
    assert backend.asked == ["1", "2", "3", "4", "8"]
    assert report.errors == [
        "messages: 7 conversation(s) could not be read. Nothing is lost: the next run "
        f"reads them again. HTTP 503 (reservations {code(2)}, {code(3)}, {code(4)}, "
        f"{code(8)}); not tried: the platform does not answer; the next run retries "
        "(3 conversations)",
        "messages: 1 conversation(s) were refused by fake. The next run asks for them "
        f"again. HTTP 403 (reservation {code(1)})"]
    assert store.get_meta(LAST_ERROR_KEY, "fake") == report.errors[0]
    assert not any("auth setup" in line for line in report.errors + report.notes)
    assert store.refusals("fake") == {code(1): (2, "HTTP 403")}

    backend.answers = {"1": 403}  # the platform is back
    report = sync_all(backend, store, vault, config, reader=lambda data, ext: [])
    assert report.ok and report.threads == 7
    assert "refuses it at every run (HMSYNTH001: HTTP 403)" in report.notes[0]


# ----------------------------------------------------------------------- the store


def test_the_store_names_every_conversation_with_a_counted_refusal(store) -> None:
    backend = Platform(3)
    read_before(store, backend, 1)
    store.upsert_reservations(backend.reservations)
    store.note_reading_failed("fake", code(1), refused="HTTP 403")
    store.note_reading_failed("fake", code(2), refused="HTTP 404")
    store.note_reading_failed("fake", code(2), refused="HTTP 410")
    store.note_reading_failed("fake", code(3))
    assert store.refusals("fake") == {code(1): (1, "HTTP 403"), code(2): (2, "HTTP 410")}, \
        "read before or not; one without a count is not among them"
    assert store.refusals("other") == {}
    assert store.refused_threads("fake") == {code(2): "HTTP 410"}, "only one never read"

    store.note_reading("fake", code(2))
    assert store.refusals("fake") == {code(1): (1, "HTTP 403")}, "a reading ends the count"
