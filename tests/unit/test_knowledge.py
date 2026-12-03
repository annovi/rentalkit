"""Knowledge base: answered questions, search by keywords and by meaning, topics."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from rentalkit.errors import RentalkitError
from rentalkit.models import Message, Sender
from rentalkit.services import knowledge, messages
from tests.fakes import FakeBackend, make_reservation

START = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)


def thread(reservation_id: str, *lines: tuple[str, str]) -> list[Message]:
    """Messages from ("guest" | "host" | "system", text) pairs, one minute apart."""
    return [
        Message(backend="fake", id=f"{reservation_id}-{n}", reservation_id=reservation_id,
                sender=Sender(who), body=text, sent_at=START + timedelta(minutes=n))
        for n, (who, text) in enumerate(lines)
    ]


PARKING = thread(
    "1",
    ("host", "Welcome! Here is how to find the flat."),
    ("guest", "Hello, thank you!"),
    ("guest", "Is there a parking space for our car near the flat?"),
    ("system", "Reservation confirmed"),
    ("host", "Yes, there is free parking in the courtyard behind the house."),
    ("guest", "Great"),
    ("host", "See you soon"),
    ("guest", "What time can we check in on Friday?"),
)
TOWELS = thread(
    "2",
    ("guest", "Do you provide towels and bed linen?"),
    ("host", "Yes, towels and bed linen are in the wardrobe, one set per guest."),
    ("guest", "Can we park the car at the house?"),
    ("host", "There is free parking in the courtyard, the gate code is in the guide."),
)
GERMAN = thread(
    "3",
    ("guest", "Gibt es einen Stellplatz?"),
    ("host", "Ja, im Hof hinter dem Haus koennen Sie kostenlos parken."),
)


@pytest.fixture
def filled(store):
    reservations = [make_reservation(str(n), f"HMSYNTH00{n}") for n in (1, 2, 3)]
    store.upsert_reservations(reservations)
    for reservation, messages_ in zip(reservations, (PARKING, TOWELS, GERMAN), strict=True):
        store.upsert_messages(reservation, messages_)
    return store


def test_answered_questions_become_pairs() -> None:
    found = knowledge.pairs("HMSYNTH001", PARKING)
    assert len(found) == 1, "the welcome, the thanks and the unanswered question are no pairs"
    [pair] = found
    assert pair.question == ("Hello, thank you!\n"
                             "Is there a parking space for our car near the flat?")
    assert pair.answer.startswith("Yes, there is free parking")
    assert pair.res_key == "HMSYNTH001" and pair.asked_at == START + timedelta(minutes=1)
    assert knowledge.pairs("HMSYNTH001", PARKING)[0].id == pair.id, "ids are stable"
    assert knowledge.pairs("X", []) == []


def test_what_an_automation_sent_is_neither_an_answer_nor_a_break() -> None:
    """A scheduled message between a question and the host's reply does not become the
    answer, and a question followed only by one is still waiting for a reply."""
    scheduled = thread(
        "7",
        ("guest", "Is there a parking space for our car near the flat?"),
        ("automatic", "Your check-in instructions: the key box is at the door."),
        ("host", "Yes, there is free parking in the courtyard behind the house."),
        ("guest", "Can we leave our bags after the check-out time?"),
        ("automatic", "We hope you enjoy your stay. Check-out is at 10:00."),
    )
    [pair] = knowledge.pairs("HMSYNTH007", scheduled)
    assert pair.question.startswith("Is there a parking space")
    assert pair.answer == "Yes, there is free parking in the courtyard behind the house."
    assert knowledge.awaiting_reply(scheduled)
    assert knowledge.last_question(scheduled).startswith("Can we leave our bags")


def test_what_the_guest_wrote_last() -> None:
    assert knowledge.last_question(PARKING) == "What time can we check in on Friday?"
    assert knowledge.awaiting_reply(PARKING) and not knowledge.awaiting_reply(TOWELS)
    assert knowledge.last_question(thread("9", ("host", "Welcome"))) == ""


def test_long_messages_are_cut(store) -> None:
    long = thread("4", ("guest", "question " * 400), ("host", "answer " * 600))
    [pair] = knowledge.pairs("K", long)
    assert len(pair.question) <= knowledge.MAX_QUESTION_CHARS + 4
    assert len(pair.answer) <= knowledge.MAX_ANSWER_CHARS + 4 and pair.answer.endswith("...")


def test_search_by_keywords(filled) -> None:
    kb = knowledge.load(filled, "fake")
    assert len(kb) == 4
    found = kb.search("Where can we park our car?", limit=5)
    assert [m.entry.res_key for m in found] == ["HMSYNTH002", "HMSYNTH001", "HMSYNTH003"], \
        "'park' is found inside 'parking' and inside the German 'parken'"
    assert all(m.how == "keywords" for m in found)
    assert "courtyard" in found[0].entry.answer
    assert kb.search("Wo kann ich parken?", limit=1)[0].entry.res_key == "HMSYNTH003"

    assert [m.entry.res_key for m in kb.search("park car", exclude_res_key="HMSYNTH002")] \
        == ["HMSYNTH001", "HMSYNTH003"], "the conversation being answered is left out"
    assert kb.search("towels", limit=1)[0].entry.question.startswith("Do you provide towels")
    assert kb.search("Is the swimming pool heated?") == [], "nothing similar was ever asked"
    assert kb.search("") == [] and kb.search("parking", limit=0) == []
    assert kb.by_id(found[0].entry.id) == found[0].entry and kb.by_id("nope") is None


def test_the_question_inside_a_long_message_is_what_counts(store) -> None:
    reservations = [make_reservation(str(n), f"HMSYNTH00{n}") for n in (1, 2, 3)]
    store.upsert_reservations(reservations)
    asked = [
        ("What time is check-in?", "Check-in is from 15:00, the keys are in the key box."),
        ("We come by car on Saturday. Is there parking?", "Yes, park in the courtyard."),
        ("Is the train station far?", "Ten minutes on foot from the house."),
    ]
    for n, (reservation, (question, answer)) in enumerate(zip(reservations, asked, strict=True)):
        store.upsert_messages(reservation, thread(str(n + 1), ("guest", question),
                                                  ("host", answer)))
    kb = knowledge.load(store, "fake")

    assert knowledge.questions("Hello! We arrive at 15.30. Is that ok?\nThanks, Ada") \
        == ["Is that ok?"], "a time is not the end of a sentence"
    assert knowledge.questions("Please tell me where to park.") \
        == ["Please tell me where to park."], "no question mark: the whole message"

    chatty = ("Hi! We are so happy to come. We will arrive on Saturday around three by train "
              "from far away with our two children.\nWhat time can we check in?\n"
              "Thanks a lot, Ada")
    found = kb.search(chatty, limit=5)
    assert [m.entry.res_key for m in found] == ["HMSYNTH001"], \
        "Saturday, the train and 'far' are not what was asked"

    indirect = ("We come by train on Saturday and I wanted to ask you about the time of "
                "check-in for our family, thank you so much")
    assert [m.entry.res_key for m in kb.search(indirect, limit=5)] == ["HMSYNTH001"], \
        "no question mark, but the message holds the whole of an old question"
    assert kb.search("See you on Saturday then, we take the train") == [], \
        "one shared word of an old question is not a match"


def test_a_handful_of_conversations_is_enough(store) -> None:
    """With two stored answers, a word both of them use is still worth matching on."""
    reservations = [make_reservation(str(n), f"HMSYNTH00{n}") for n in (1, 2)]
    store.upsert_reservations(reservations)
    store.upsert_messages(reservations[0], thread(
        "1", ("guest", "Is there parking near the flat?"),
        ("host", "Yes: free parking in the courtyard.")))
    store.upsert_messages(reservations[1], thread(
        "2", ("guest", "Do you have parking near the flat for our car?"),
        ("host", "Yes, park in the courtyard behind the house.")))
    kb = knowledge.load(store, "fake")
    found = kb.search("Can we park the car?", limit=5)
    assert {m.entry.res_key for m in found} == {"HMSYNTH001", "HMSYNTH002"}
    assert found[0].entry.res_key == "HMSYNTH002", "the one that also mentions the car is first"
    assert kb.search("Is the swimming pool near the flat heated?") == [], \
        "'near the flat' alone does not make two questions the same"


def test_words_that_begin_alike_or_contain_each_other(store) -> None:
    reservations = [make_reservation(str(n), f"HMSYNTH00{n}") for n in (1, 2, 3)]
    store.upsert_reservations(reservations)
    asked = [
        ("Haben Sie eine Tiefgarage?", "Nein, aber der Hof ist abgeschlossen."),
        ("Is there parking?", "Yes, behind the house."),
        ("Gibt es ein Kinderbett?", "Ja, es steht im Schrank."),
    ]
    for n, (reservation, (question, answer)) in enumerate(zip(reservations, asked, strict=True)):
        store.upsert_messages(reservation, thread(str(n + 1), ("guest", question),
                                                  ("host", answer)))
    kb = knowledge.load(store, "fake")

    def found(query: str) -> list[str]:
        return [m.entry.res_key for m in kb.search(query, limit=5)]

    assert found("Gibt es eine Garage?") == ["HMSYNTH001"], "a word inside a compound"
    assert found("Where can we park?") == ["HMSYNTH002"], "'park' begins like 'parking'"
    assert found("Wir haben geparkt") == [], "no shared beginning: a stemmer would be needed"
    assert found("Bett fuer ein Kind?") == ["HMSYNTH003"]
    assert found("Is it a king size bed?") == [], \
        "'king' is inside 'parking', and that alone is not a match"


def test_search_by_meaning_works_across_languages(filled) -> None:
    """A stand-in for an embeddings model: every text about parking points the same way."""

    def embed(texts: list[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            parking = any(word in text.lower()
                          for word in ("park", "stellplatz", "car", "macchina"))
            vectors.append([1.0, 0.1] if parking else [0.1, 1.0])
        return vectors

    kb = knowledge.load(filled, "fake")
    assert knowledge.entry_vectors(filled, kb, "test-model") == {}
    assert knowledge.build_vectors(filled, kb, embed, "test-model") == 4
    assert knowledge.build_vectors(filled, kb, embed, "test-model") == 0, "only what is missing"
    vectors = knowledge.entry_vectors(filled, kb, "test-model")
    assert len(vectors) == 4 and filled.knowledge_vector_count("test-model") == 4

    query = "Dove posso lasciare la macchina?"
    assert kb.search(query) == [], "no shared word: keywords find nothing"
    found = kb.search(query, limit=5, vectors=vectors,
                      query_vector=knowledge.query_vector(embed, query))
    assert {m.entry.res_key for m in found} == {"HMSYNTH001", "HMSYNTH002", "HMSYNTH003"}
    assert all(m.how == "meaning" for m in found)

    both = kb.search("Can we park the car?", limit=1, vectors=vectors,
                     query_vector=knowledge.query_vector(embed, "Can we park the car?"))
    assert both[0].how == "both" and both[0].entry.res_key == "HMSYNTH002"

    assert filled.drop_knowledge_vectors(keep_model="other-model") == 4
    assert knowledge.entry_vectors(filled, kb, "test-model") == {}


def test_a_broken_embeddings_server_is_an_error_not_bad_data(filled) -> None:
    kb = knowledge.load(filled, "fake")
    with pytest.raises(RentalkitError, match="unexpected answer"):
        knowledge.build_vectors(filled, kb, lambda texts: [[1.0]], "m")
    with pytest.raises(RentalkitError, match="unexpected answer"):
        knowledge.query_vector(lambda texts: [], "x")


def test_frequent_questions(store) -> None:
    reservations = [make_reservation(str(n), f"HMSYNTH0{n:02}") for n in range(1, 7)]
    store.upsert_reservations(reservations)
    asked = [
        "Is there parking near the flat?",
        "Hi! Is there any parking near the flat for our car?",
        "Do you have parking near the flat?",
        "What is the wifi password?",
        "Could you send the wifi password please?",
        "Can we bring our dog?",
    ]
    for n, (reservation, question) in enumerate(zip(reservations, asked, strict=True)):
        store.upsert_messages(reservation, [
            Message(backend="fake", id=f"q{n}", reservation_id=reservation.backend_id,
                    sender=Sender.guest, body=question, sent_at=START + timedelta(days=n)),
            Message(backend="fake", id=f"a{n}", reservation_id=reservation.backend_id,
                    sender=Sender.host, body=f"Answer number {n} to that question.",
                    sent_at=START + timedelta(days=n, hours=1)),
        ])
    kb = knowledge.load(store, "fake")
    topics = kb.topics()
    assert [t.count for t in topics] == [3, 2], "the dog was asked about once: not a topic"
    assert topics[0].question == "Is there parking near the flat?", "the shortest wording"
    assert topics[0].answer == "Answer number 2 to that question.", "the latest answer"
    assert len(kb.topics(min_count=1)) == 3

    text = knowledge.topics_markdown(topics, limit=1)
    assert "## Is there parking near the flat?" in text and "Asked 3 times" in text
    assert "wifi" not in text


def test_history_keeps_the_text_of_past_stays_but_not_their_attachments(store) -> None:
    from rentalkit.models import Attachment
    from tests.fakes import PNG

    today = date(2027, 3, 1)
    backend = FakeBackend()
    old = make_reservation("1", "HMSYNTH001", arrival=date(2026, 6, 1),
                           departure=date(2026, 6, 5))
    soon = make_reservation("2", "HMSYNTH002", arrival=date(2027, 3, 10),
                            departure=date(2027, 3, 14))
    backend.reservations = [old, soon]
    for reservation_id in ("1", "2"):
        backend.threads[reservation_id] = [
            Message(backend="fake", id=f"m{reservation_id}", reservation_id=reservation_id,
                    sender=Sender.guest, body="Here is my passport, is there parking?",
                    sent_at=START,
                    attachments=[Attachment(backend="fake", message_id=f"m{reservation_id}",
                                            inline_data=PNG)]),
        ]

    assert messages.sync_messages(backend, store, today=today).threads == 1, \
        "the usual window does not reach last summer"
    result = messages.sync_messages(backend, store, today=today, back_days=365)
    assert result.threads == 2 and result.new_messages == 1
    assert len(store.thread("HMSYNTH001")) == 1, "the old conversation is there to learn from"
    pending = store.attachments("fake", ["pending"])
    assert [row.message_id for row in pending] == ["m2"], \
        "the document of a past stay is not queued for download"
    assert list(result.fresh_attachments) == [("m2", 0)]
