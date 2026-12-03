"""Knowledge base: what guests asked before and how the owner answered.

Built on this machine from the message threads already stored here: every guest message
that got a reply becomes a question/answer pair. A new question is matched against the
old ones by keywords (always available, nothing to install) and, when a local embeddings
model is configured, also by meaning, which works across languages.

Keyword matching looks at the sentences that ask something, weighs rare words more than
common ones and accepts words that begin alike or contain each other, so "parking" finds
"park" and "Garage" finds "Tiefgarage". It cannot know that "car" and "vehicle" mean the
same: that is what the embeddings model adds.

Nothing here talks to a channel manager or to a remote service. The pairs are message
text, so they are treated like the messages themselves: never logged.
"""

from __future__ import annotations

import array
import hashlib
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from ..errors import RentalkitError
from ..models import Message, Sender
from ..store import Store

# Texts in, one vector per text out.
Embedder = Callable[[list[str]], list[list[float]]]

MAX_QUESTION_CHARS = 1500
MAX_ANSWER_CHARS = 2500
EMBED_BATCH = 16
_K1, _B = 1.5, 0.75  # the usual BM25 constants
_RRF = 60  # rank fusion constant
_GRAM = 4  # word pieces of this length link "park", "parking" and "Parkplatz"
MIN_COVERAGE = 0.3  # share of a question's (weighted) words an old one must contain
MIN_CONTAINED = 0.75  # or: share of an old question that a long message contains
_STEM_MATCH = 0.8  # two words that begin alike: "parking" and "parken"
_INSIDE_MATCH = 0.5  # a short word inside a longer one: "Bett" in "Kinderbett"
MIN_MEANING = 0.5  # cosine below this is not called similar
# A word seen in every stored conversation is filler only once there are enough of them.
# Until then the index behaves as if this many more conversations had not used the word.
_PRIOR_DOCS = 20
_REST_WEIGHT = 0.25  # what a message says outside its questions counts this much
KEYWORD_TOPIC_THRESHOLD = 0.3
MEANING_TOPIC_THRESHOLD = 0.75

# Words that carry no topic, in the languages guests mostly write (Dutch, English,
# French, German, Italian, Spanish), without accents. Search works without this list for
# any other language; it is only less sharp there.
STOPWORDS = frozenset("""
a an the and or but if is are was were be been am do does did have has had i you he she it
we they me my your our their us them this that these those there here what which who when
where why how can could would should will shall may might must to of in on at for with from
by about as into not no yes so too very just also any some all please thanks thank hello hi
hey dear regards best ok okay get got let know like need want im its than then up out more
much many
il lo la gli le un uno una ed ma se che chi cui non si di da con su per tra fra del dello
della dei degli delle al allo alla ai agli alle dal dalla nel nella sul sulla mi ti ci vi li
ne io tu lui lei noi voi loro mio mia tuo tua suo sua nostro nostra vostro vostra questo
questa quello quella qui qua come dove quando perche cosa quale quanto sono sei siamo siete
era ho hai ha abbiamo avete hanno puo posso possiamo potete vorrei vorremmo grazie ciao
buongiorno buonasera salve prego saluti cordiali anche piu molto gia ancora ce
der die das den dem des ein eine einen einem einer eines und oder aber wenn ob dass ist sind
war waren bin bist sein hat haben habe hatte ich du er sie es wir ihr mich mir dich dir uns
euch ihnen mein meine dein deine unser unsere ihre ihren dieser diese dieses was wer wie wo
wann warum welche kann konnen konnte konnten wurde wurden mochte mochten soll darf durfen
muss zu zum zur von vom im an am auf fur mit aus bei nach uber um nicht kein keine ja nein
auch noch schon sehr nur bitte danke hallo guten tag gruss grusse viele liebe gibt
les des du de et ou mais que qui quoi pas oui je il elle nous vous ils elles on te mon ma
mes ton ta tes son sa ses notre nos votre vos leur leurs cet cette ces est sont suis etes
sommes etait ai as avons avez ont peut peux pouvons pouvez pourriez voudrais voudrions au
aux en dans sur pour avec par chez quand comment pourquoi quel quelle quels quelles bonjour
bonsoir salut merci svp plait cordialement aussi tres plus deja encore
el los las unos unas pero quien sin sobre yo ella nosotros vosotros ellos nos mis sus
nuestro nuestra este esta estos estas ese esa es soy somos hay he has hemos han tiene tienen
tengo tenemos puedo puede podemos pueden podria podriamos donde cuando cuanto cual porque
hola buenos buenas dias tardes gracias favor saludos tambien muy mas ya
het een of maar als dat zijn ben bent heb hebt heeft hebben ik je jij u hij zij ze wij
jullie mij mijn jouw uw ons onze hun dit deze wat wie hoe waar wanneer waarom welke kan
kunnen kunt zou zouden wil willen mag mogen moet te van op aan voor met uit bij naar over om
niet geen nee ook nog al zeer erg graag alstublieft dank bedankt hoi goedemorgen goedemiddag
groeten er
""".split())  # noqa: SIM905


@dataclass(frozen=True)
class Entry:
    """One question a guest asked and the reply that followed."""

    id: str  # stable across rebuilds
    res_key: str
    asked_at: datetime | None
    question: str
    answer: str

    @property
    def text_sha(self) -> str:
        return hashlib.sha256(self.question.encode()).hexdigest()


@dataclass(frozen=True)
class Match:
    entry: Entry
    how: str  # "keywords", "meaning" or "both"


@dataclass
class Topic:
    """Questions that say the same thing."""

    entries: list[Entry] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def question(self) -> str:
        """The shortest way it was asked."""
        return min(self.entries, key=lambda e: len(e.question)).question

    @property
    def answer(self) -> str:
        """The most recent answer."""
        return self.entries[0].answer


# ------------------------------------------------------------------------- pairs


def tokens(text: str) -> list[str]:
    """Lower-case words without accents. Works for languages written with spaces."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text)
                    if not unicodedata.combining(c))
    return [word for word in re.findall(r"[^\W_]+", plain.casefold()) if len(word) > 1]


def _pieces(word: str) -> list[str]:
    if len(word) <= _GRAM:
        return []
    return [word[i:i + _GRAM] for i in range(len(word) - _GRAM + 1)]


def _words(text: str) -> list[str]:
    """The content words of a text, in order."""
    return [word for word in tokens(text) if word not in STOPWORDS]


def terms(text: str) -> list[str]:
    """What a text is indexed on: its content words, and the pieces of the longer ones.

    The pieces stand in for a stemmer in any language: "parking", "parked" and
    "Parkplatz" all contain "park".
    """
    found: list[str] = []
    for word in _words(text):
        found.append(word)
        found.extend(_pieces(word))
    return found


_SENTENCE_END = re.compile(r"(?<=[.!?？؟])\s+|\n+")
_ASKS = re.compile(r"[?？؟]\W*$")


def _asking(text: str) -> list[str]:
    """The sentences of a message that end in a question mark."""
    return [part for part in _SENTENCE_END.split(text) if part and _ASKS.search(part)]


def questions(text: str) -> list[str]:
    """The sentences of a message that ask something; the whole message when none does.

    Guests wrap one question in greetings, travel plans and thanks. Matching on the
    sentence that ends in a question mark keeps "we arrive on Saturday by train" from
    hiding "what time is check-in?".
    """
    return _asking(text) or [text]


@dataclass(frozen=True)
class _Text:
    """A text as the matcher sees it."""

    words: frozenset[str]  # its content words
    terms: frozenset[str]  # the words and the pieces of the longer ones
    starts: frozenset[str]  # how its words begin

    @classmethod
    def of(cls, text: str) -> _Text:
        words = _words(text)
        return cls(frozenset(words), frozenset(terms(text)),
                   frozenset(word[:_GRAM] for word in words if len(word) >= _GRAM))


def _similar(word: str, other: _Text) -> float:
    """How much of `word` the other text has: 1 for the word itself, less for a word that
    begins alike or shares pieces with it, 0 for nothing."""
    if word in other.words:
        return 1.0
    pieces = _pieces(word)
    if pieces:
        best = sum(piece in other.terms for piece in pieces) / len(pieces)
    else:
        best = _INSIDE_MATCH if len(word) == _GRAM and word in other.terms else 0.0
    if len(word) >= _GRAM and word[:_GRAM] in other.starts:
        best = max(best, _STEM_MATCH)
    return best


def _runs(thread: list[Message]) -> list[tuple[Sender, list[Message]]]:
    """Consecutive messages of one sender. System notices, automatic messages and empty
    messages are skipped: what an automation sent is not an answer to learn from. So is a
    reply that may not have reached the guest."""
    runs: list[tuple[Sender, list[Message]]] = []
    for message in thread:
        if message.sender in (Sender.system, Sender.automatic) or not message.body.strip():
            continue
        if message.unconfirmed:
            continue
        if runs and runs[-1][0] is message.sender:
            runs[-1][1].append(message)
        else:
            runs.append((message.sender, [message]))
    return runs


def _joined(messages: list[Message], limit: int) -> str:
    text = "\n".join(message.body.strip() for message in messages)
    return text if len(text) <= limit else text[:limit].rstrip() + " ..."


def _worth_keeping(question: str, answer: str) -> bool:
    """Not a bare "thanks" followed by "you're welcome"."""
    asked = len(tokens(question))
    return (asked >= 3 or (asked >= 1 and "?" in question)) and len(tokens(answer)) >= 3


def pairs(res_key: str, thread: list[Message]) -> list[Entry]:
    """Every guest message (or run of them) in `thread` that the host replied to."""
    found: list[Entry] = []
    runs = _runs(thread)
    for (who, asked), (next_who, replied) in zip(runs, runs[1:], strict=False):
        if who is not Sender.guest or next_who is not Sender.host:
            continue
        question = _joined(asked, MAX_QUESTION_CHARS)
        answer = _joined(replied, MAX_ANSWER_CHARS)
        if not _worth_keeping(question, answer):
            continue
        first = asked[0]
        entry_id = hashlib.sha256(f"{first.backend}|{first.id}".encode()).hexdigest()[:12]
        found.append(Entry(id=entry_id, res_key=res_key, asked_at=first.sent_at,
                           question=question, answer=answer))
    return found


def last_question(thread: list[Message]) -> str:
    """What the guest wrote last: the text a reply has to answer. Empty when nothing."""
    guest_runs = [messages for who, messages in _runs(thread) if who is Sender.guest]
    return _joined(guest_runs[-1], MAX_QUESTION_CHARS) if guest_runs else ""


def awaiting_reply(thread: list[Message]) -> bool:
    """True when the guest wrote last."""
    runs = _runs(thread)
    return bool(runs) and runs[-1][0] is Sender.guest


# ------------------------------------------------------------------------- index


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector] if norm else list(vector)


def _pack(vector: list[float]) -> bytes:
    return array.array("f", _unit(vector)).tobytes()


def _unpack(blob: bytes) -> list[float]:
    values = array.array("f")
    values.frombytes(blob)
    return values.tolist()


def _dot(left: list[float], right: list[float]) -> float:
    if len(left) != len(right):
        return 0.0
    return sum(a * b for a, b in zip(left, right, strict=True))


class KnowledgeBase:
    """The pairs with a keyword index over them."""

    def __init__(self, entries: list[Entry]) -> None:
        self.entries = entries
        self._docs: list[Counter[str]] = []
        self._texts: list[_Text] = []
        # What each old question asks, sentence by sentence, as content words.
        self._asked: list[list[frozenset[str]]] = []
        for entry in entries:
            parts = questions(entry.question)
            asked = Counter(term for part in parts for term in terms(part))
            # The question counts double: a new question should match old questions
            # first, but words of the answer ("parking", "towels") help as well.
            self._docs.append(asked + asked + Counter(terms(entry.answer)))
            self._texts.append(_Text.of("\n".join([*parts, entry.answer])))
            self._asked.append([frozenset(_words(part)) for part in parts])
        self._lengths = [sum(doc.values()) for doc in self._docs]
        self._average = (sum(self._lengths) / len(self._lengths)) if self._lengths else 1.0
        frequency: Counter[str] = Counter()
        for doc in self._docs:
            frequency.update(doc.keys())
        total = len(self._docs) + _PRIOR_DOCS
        self._idf = {term: math.log(1 + (total - seen + 0.5) / (seen + 0.5))
                     for term, seen in frequency.items()}
        self._rare = math.log(1 + (total + 0.5) / 0.5)  # weight of a term never seen

    def __len__(self) -> int:
        return len(self.entries)

    def by_id(self, entry_id: str) -> Entry | None:
        return next((entry for entry in self.entries if entry.id == entry_id), None)

    # --------------------------------------------------------------- rankings

    def _weight(self, term: str) -> float:
        return self._idf.get(term, self._rare)

    def _covered(self, wanted: frozenset[str], other: _Text) -> float:
        """Share of the words `wanted` that `other` has, rare words weighing more."""
        whole = sum(self._weight(word) for word in wanted)
        if not whole:
            return 0.0
        return sum(self._weight(word) * _similar(word, other) for word in wanted) / whole

    def _by_keywords(self, query: str) -> list[int]:
        """Entry indexes, best first, for the entries that are about the same thing.

        An entry is taken when it has enough of one of the query's questions. "Enough" is
        a share of the words, each weighted by how rare it is, so a match on the one word
        that matters counts and a match on filler does not. A message that asks without a
        question mark is matched as a whole; as that drowns a question in a long message,
        an entry is then also taken when the message has nearly all of one of the entry's
        own questions (and at least two words of it).
        """
        whole = _Text.of(query)
        if not whole.words:
            return []
        asking = _asking(query)
        sentences = asking or [query]
        asked = [part for part in (frozenset(_words(sentence)) for sentence in sentences)
                 if part] or [whole.words]
        focus = {term for sentence in sentences for term in terms(sentence)}
        scored: list[tuple[float, int]] = []
        for index, doc in enumerate(self._docs):
            taken = any(self._covered(part, self._texts[index]) >= MIN_COVERAGE
                        for part in asked)
            if not taken and not asking:
                taken = any(
                    sum(_similar(word, whole) >= _STEM_MATCH for word in part) >= 2
                    and self._covered(part, whole) >= MIN_CONTAINED
                    for part in self._asked[index])
            if not taken:
                continue
            length = self._lengths[index] / self._average
            score = sum(
                (1.0 if term in focus else _REST_WEIGHT) * self._weight(term)
                * doc[term] * (_K1 + 1) / (doc[term] + _K1 * (1 - _B + _B * length))
                for term in whole.terms if term in doc
            )
            scored.append((score, index))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [index for _, index in scored]

    def _by_meaning(self, query_vector: list[float],
                    vectors: dict[str, list[float]]) -> list[int]:
        query_vector = _unit(query_vector)
        scored = [(_dot(query_vector, vectors[entry.id]), index)
                  for index, entry in enumerate(self.entries) if entry.id in vectors]
        scored.sort(key=lambda item: (-item[0], item[1]))
        if not scored:
            return []
        floor = max(MIN_MEANING, scored[0][0] - 0.2)
        return [index for score, index in scored if score >= floor]

    def search(
        self,
        query: str,
        *,
        limit: int = 3,
        exclude_res_key: str | None = None,
        query_vector: list[float] | None = None,
        vectors: dict[str, list[float]] | None = None,
    ) -> list[Match]:
        """The past questions closest to `query`, best first.

        With a query vector and entry vectors the two rankings (keywords, meaning) are
        merged; an entry near the top of both wins.
        """
        if limit < 1 or not query.strip():
            return []
        keyword_rank = self._by_keywords(query)
        meaning_rank = (self._by_meaning(query_vector, vectors)
                        if query_vector and vectors else [])
        fused: dict[int, float] = {}
        for ranking in (keyword_rank, meaning_rank):
            for position, index in enumerate(ranking):
                fused[index] = fused.get(index, 0.0) + 1 / (_RRF + position + 1)
        in_keywords, in_meaning = set(keyword_rank), set(meaning_rank)
        matches: list[Match] = []
        for index in sorted(fused, key=lambda i: (-fused[i], i)):
            entry = self.entries[index]
            if exclude_res_key is not None and entry.res_key == exclude_res_key:
                continue
            if index in in_keywords and index in in_meaning:
                how = "both"
            else:
                how = "keywords" if index in in_keywords else "meaning"
            matches.append(Match(entry=entry, how=how))
            if len(matches) == limit:
                break
        return matches

    # ------------------------------------------------------------------ topics

    def _weighted(self, index: int) -> dict[str, float]:
        """The question as a unit vector of word weights (rare words weigh more)."""
        counts = Counter(term for part in questions(self.entries[index].question)
                         for term in terms(part))
        weights = {term: count * self._idf.get(term, 0.0) for term, count in counts.items()}
        norm = math.sqrt(sum(value * value for value in weights.values()))
        return {term: value / norm for term, value in weights.items()} if norm else {}

    def topics(
        self,
        *,
        vectors: dict[str, list[float]] | None = None,
        threshold: float | None = None,
        min_count: int = 2,
    ) -> list[Topic]:
        """Groups of questions that say the same thing, the most frequent first.

        By words unless every entry has a vector, in which case by meaning. Each
        question joins the first group whose opening question it resembles.
        """
        by_meaning = bool(vectors) and all(entry.id in vectors for entry in self.entries)
        if threshold is None:
            threshold = MEANING_TOPIC_THRESHOLD if by_meaning else KEYWORD_TOPIC_THRESHOLD
        word_vectors = [] if by_meaning else [self._weighted(i) for i in range(len(self))]

        def similarity(left: int, right: int) -> float:
            if by_meaning:
                assert vectors is not None
                return _dot(vectors[self.entries[left].id], vectors[self.entries[right].id])
            first, second = word_vectors[left], word_vectors[right]
            if len(first) > len(second):
                first, second = second, first
            return sum(weight * second.get(term, 0.0) for term, weight in first.items())

        groups: list[list[int]] = []
        for index in range(len(self)):
            home = next((group for group in groups
                         if similarity(group[0], index) >= threshold), None)
            if home is None:
                groups.append([index])
            else:
                home.append(index)
        topics = [Topic(entries=[self.entries[i] for i in group])
                  for group in groups if len(group) >= min_count]
        topics.sort(key=lambda topic: -topic.count)
        return topics


def load(store: Store, backend_name: str) -> KnowledgeBase:
    """Every answered question in the stored threads, the most recent first."""
    entries: list[Entry] = []
    for key in store.thread_keys():
        entries.extend(pairs(key, store.thread(key, backend_name)))
    entries.sort(key=lambda e: (e.asked_at is not None, e.asked_at), reverse=True)
    return KnowledgeBase(entries)


# ----------------------------------------------------------------------- vectors


def entry_vectors(store: Store, kb: KnowledgeBase, model: str) -> dict[str, list[float]]:
    """The stored vector of each entry that has one, by entry id."""
    if not model:
        return {}
    stored = store.knowledge_vectors(model)
    return {entry.id: _unpack(stored[entry.text_sha])
            for entry in kb.entries if entry.text_sha in stored}


def build_vectors(store: Store, kb: KnowledgeBase, embed: Embedder, model: str) -> int:
    """Compute and store the vectors still missing. Returns how many were added."""
    stored = store.knowledge_vectors(model)
    todo: dict[str, str] = {}
    for entry in kb.entries:
        if entry.text_sha not in stored:
            todo.setdefault(entry.text_sha, entry.question)
    shas = list(todo)
    for start in range(0, len(shas), EMBED_BATCH):
        batch = shas[start:start + EMBED_BATCH]
        result = embed([todo[sha] for sha in batch])
        if len(result) != len(batch) or not all(result):
            raise RentalkitError("the embeddings server returned an unexpected answer")
        store.save_knowledge_vectors(
            model, {sha: _pack(vector) for sha, vector in zip(batch, result, strict=True)})
    return len(shas)


def query_vector(embed: Embedder, text: str) -> list[float]:
    result = embed([text])
    if len(result) != 1 or not result[0]:
        raise RentalkitError("the embeddings server returned an unexpected answer")
    return result[0]


# ------------------------------------------------------------------------ export


def topics_markdown(topics: list[Topic], limit: int) -> str:
    """The frequent questions as a text to edit into a house information file."""
    lines = ["# Frequent guest questions", "",
             "Generated from past conversations. Edit it: keep the facts, drop the names.", ""]
    for topic in topics[:limit]:
        lines += [f"## {' '.join(topic.question.split())}", "",
                  f"Asked {topic.count} times. Latest answer:", "", topic.answer.strip(), ""]
    return "\n".join(lines)
