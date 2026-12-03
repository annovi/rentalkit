"""What became of the pictures guests sent: a report that holds no personal data.

It is for the owner to read and, when something is wrong, to pass on when asking for
help. It shows ids, counts, the host names of links and the reasons recorded for each
attachment. It never shows a name, a message text, a whole link or a token.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from ..backends.base import RentalBackend
from ..errors import AttachmentUnavailableError, RentalkitError
from ..models import Attachment, Message
from ..store import ATTACHMENT_STATUSES, MANUAL, AttachmentRow, DocumentRow, Store
from .documents import BROWSER_PICTURES, Vault, detect_type, not_a_file
from .messages import failure_reason

# Words in a field name that suggest it carries, or points to, a file.
FIELD_HINTS = ("attach", "image", "photo", "picture", "file", "media", "document")
FILE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".avif", ".pdf")
_LINK = re.compile(r"https?://[^\s<>\"')\]]+")
_ENCODED = re.compile(r"[A-Za-z0-9+/=\s]{200,}")


def _name(piece: str) -> str | None:
    """The name one piece of a query has to show, or None: a piece without `=`, and one
    in which nothing but `=` follows the first, which is how an encoded token ends
    (`dG9rZW4=`, `dG9rZQ==`). A name whose value is empty is given up for that."""
    name, _, value = piece.partition("=")
    return name if name and value.strip("=") else None


def describe_link(url: str | None) -> str:
    """A link without what could identify anybody: host, file suffix, parameter names.

    Only what stands before an `=` that a value follows is a name. Any other piece of
    the query may be a token (`...?TOKEN`, `...?dG9rZW4=`): it is counted, never shown.
    """
    if not url:
        return "no link"
    try:
        parts = urlsplit(url)
        host = parts.hostname or "?"
    except ValueError:
        return f"unreadable link ({len(url)} characters)"
    suffix = ""
    last = parts.path.rsplit("/", 1)[-1]
    if "." in last and len(last.rsplit(".", 1)[-1]) <= 5:
        suffix = "." + last.rsplit(".", 1)[-1].lower()
    names = [_name(piece) for piece in parts.query.split("&") if piece]
    shown = sorted({name for name in names if name})
    bare = names.count(None)
    if bare:
        shown.append(f"{bare} value(s) without a name")
    query = f" ?{','.join(shown)}" if shown else ""
    return f"{parts.scheme}://{host}/...{suffix}{query} ({len(url)} characters)"


def _shape(value: Any) -> str:
    """What kind of thing a field holds, without the thing."""
    if isinstance(value, bool):
        return "yes/no"
    if isinstance(value, int | float):
        return "number"
    text = str(value)
    if text.startswith(("http://", "https://")):
        try:
            return f"link to {urlsplit(text).hostname or '?'}"
        except ValueError:
            return "link"
    if text.startswith("<stripped:"):
        return "file content (not kept in the database)"
    if _ENCODED.fullmatch(text):
        return "encoded content"
    return "text"


def _fields(data: Any, path: str = "", inside: bool = False) -> list[tuple[str, str]]:
    """(field path, shape) of every non-empty field whose name, or the name of a group it
    belongs to, suggests a file."""
    found: list[tuple[str, str]] = []
    if isinstance(data, dict):
        for key, value in data.items():
            here = f"{path}.{key}" if path else str(key)
            hinted = inside or any(hint in str(key).lower() for hint in FIELD_HINTS)
            if isinstance(value, dict | list):
                found += _fields(value, here, hinted)
            elif hinted and value not in (None, ""):
                found.append((here, _shape(value)))
    elif isinstance(data, list):
        for item in data[:20]:
            if isinstance(item, dict | list):
                found += _fields(item, path + "[]", inside)
            elif inside and item not in (None, ""):
                found.append((path + "[]", _shape(item)))
    return found


@dataclass
class AttachmentLine:
    row: AttachmentRow
    arrival: str  # YYYY-MM of the stay, or "?"
    link: str
    probe: str = ""


@dataclass
class Report:
    backend: str
    conversations: int = 0
    messages: int = 0
    counts: dict[str, int] = field(default_factory=dict)  # attachments by state
    lines: list[AttachmentLine] = field(default_factory=list)
    # field path -> (messages that have it, the shapes seen)
    fields: dict[str, tuple[int, list[str]]] = field(default_factory=dict)
    file_links: dict[str, int] = field(default_factory=dict)  # host -> links in guest text
    other_links: int = 0  # links in guest texts that do not look like files
    embedded: int = 0  # messages whose own data holds a picture tag (HTML)
    elsewhere: dict[str, int] = field(default_factory=dict)  # other backend -> attachments
    # Conversations stored by an earlier version and never read by this one: whatever
    # they announce is not among the attachments counted here.
    unchecked: int = 0
    # Conversations the platform refused more than once: put aside, their attachments
    # unknown (see `Store.refused_threads`).
    refused: int = 0


def report(store: Store, backend_name: str, *, res_key: str | None = None) -> Report:
    """Read what is stored. Nothing is fetched."""
    result = Report(backend=backend_name)
    seen_fields: dict[str, tuple[int, set[str]]] = {}
    hosts: Counter[str] = Counter()
    keys: set[str] = set()
    for message in store.raw_messages(backend_name, res_key=res_key):
        keys.add(message["res_key"])
        result.messages += 1
        result.embedded += "<img" in (message["raw"] or "").lower()
        try:
            raw = json.loads(message["raw"])
        except ValueError:
            raw = {}
        per_message: dict[str, set[str]] = {}
        for path, shape in _fields(raw):
            per_message.setdefault(path, set()).add(shape)
        for path, shapes in per_message.items():
            count, known = seen_fields.get(path, (0, set()))
            seen_fields[path] = (count + 1, known | shapes)
        if message["sender"] == "guest":
            for link in _LINK.findall(message["body"] or ""):
                try:
                    parts = urlsplit(link)
                except ValueError:
                    continue
                if parts.path.lower().endswith(FILE_SUFFIXES):
                    hosts[parts.hostname or "?"] += 1
                else:
                    result.other_links += 1
    result.conversations = len(keys)
    result.fields = {path: (count, sorted(shapes))
                     for path, (count, shapes) in sorted(seen_fields.items())}
    result.file_links = dict(hosts.most_common())
    rows = store.attachments(backend_name, ATTACHMENT_STATUSES, res_key=res_key)
    result.counts = dict(Counter(row.status for row in rows))
    # A file the owner handed in for a second stay is on record like an attachment, but
    # no channel manager was ever its backend.
    result.elsewhere = dict(Counter(
        row.backend for row in store.attachments(None, ATTACHMENT_STATUSES, res_key=res_key)
        if row.backend not in (backend_name, MANUAL)))
    unchecked = store.unchecked_threads(backend_name)
    result.unchecked = len(unchecked) if res_key is None else int(res_key in unchecked)
    refused = store.refused_threads(backend_name)
    result.refused = len(refused) if res_key is None else int(res_key in refused)
    order = {"missed": 0, "pending": 1, "skipped": 2, "dismissed": 3, "ignored": 4,
             "purged": 5, "duplicate": 6, "stored": 7}
    for row in sorted(rows, key=lambda r: (order.get(r.status, 9), r.res_key, r.message_id,
                                           r.idx)):
        reservation = store.find_reservation(row.res_key, backend_name)
        arrival = f"{reservation.arrival:%Y-%m}" if reservation else "?"
        result.lines.append(AttachmentLine(row=row, arrival=arrival,
                                           link=describe_link(row.url)))
    return result


# What can be wrong with a stored document, and what the owner can do about each.
NO_FILE = "the file is not in the documents folder"
NO_KEY = "cannot be decrypted (the key is missing or is another one)"
NO_DOCUMENT = "is not a picture or a PDF (a web page or an error text)"
OTHER_KIND = "its content is of another kind than recorded"
ADVICE = {
    NO_FILE: "Restore the documents folder from a backup. Failing that, save the picture "
             "from the booking platform and add it (`rentalkit docs add <code> <file>`): "
             "the very same file is put back in its place. Any other is stored as a new "
             "document, and the one without its file stays listed until the documents of "
             "its stay are deleted.",
    NO_KEY: "Restore the key the documents were stored with: the keychain entry, or the "
            "secrets file together with its master key.",
    NO_DOCUMENT: "What an earlier version stored that way (the answer of a link that had "
                 "expired) is removed, and the picture asked for again, by the next "
                 "`rentalkit docs sync`.",
    OTHER_KIND: "An earlier version stored it before it could tell that kind (a video, "
                "say). Nothing is lost: the Documents page hands the file out as it is, "
                "and it is deleted with the documents of its stay.",
}


@dataclass
class Stored:
    """The documents on disk, read back: how many, of which kind, and what is wrong."""

    total: int = 0
    kinds: dict[str, int] = field(default_factory=dict)  # file type -> count
    problems: dict[str, int] = field(default_factory=dict)  # what is wrong -> count
    # what is wrong -> the ids of the documents it is wrong with
    affected: dict[str, list[int]] = field(default_factory=dict)
    converted: int = 0  # pictures a browser does not draw by itself


def stored(store: Store, vault: Vault, *, res_key: str | None = None) -> Stored:
    """Open every stored document once. A document that has something wrong is named by
    its id. Paths are never reported: they hold a name."""
    result = Stored()
    kinds: Counter[str] = Counter()
    for doc in store.documents(res_key):
        result.total += 1
        kinds[doc.ext] += 1
        if doc.mime_type.startswith("image/") and doc.ext not in BROWSER_PICTURES:
            result.converted += 1
        problem = _wrong_with(vault, doc)
        if problem:
            result.affected.setdefault(problem, []).append(doc.id)
    result.kinds = dict(sorted(kinds.items()))
    result.problems = {problem: len(ids) for problem, ids in result.affected.items()}
    return result


def _wrong_with(vault: Vault, doc: DocumentRow) -> str | None:
    """What is wrong with one stored document, or None."""
    if not (vault.root / doc.path).is_file():
        return NO_FILE
    try:
        data = vault.read(doc.path)
    except RentalkitError:
        return NO_KEY
    if not_a_file(data):
        return NO_DOCUMENT
    return OTHER_KIND if detect_type(data)[0] != doc.ext else None


def _kind(data: bytes) -> str:
    problem = not_a_file(data)
    if problem:
        return problem
    ext, _ = detect_type(data)
    what = "a file of an unknown kind" if ext == "bin" else f"a {ext} file"
    return f"{what} of {max(len(data) // 1024, 1)} kB"


def _said(exc: Exception) -> str:
    """The text of an error that this package worded by itself, from a message id, a
    host name or a status: a link that is not fetched, a download that fails."""
    return " ".join(str(exc).split())[:200] or type(exc).__name__


def _answered(exc: Exception) -> str:
    """What the platform answered to a request, for a report that is passed on when
    asking for help: the HTTP status or the kind of error, as in the log of the
    scheduled job. The text of such an error may quote the platform's answer, and nobody
    knows what a platform writes into one. An error about a file that cannot be had is
    this package's own sentence and is kept."""
    if isinstance(exc, AttachmentUnavailableError):
        return _said(exc)
    return failure_reason(exc)


class Prober:
    """Tries attachments now and says what comes back. Nothing is stored.

    Each conversation is read again first, once: a link that was stored earlier may have
    stopped working, and only a reading tells what the platform hands out now.
    """

    def __init__(self, backend: RentalBackend, store: Store) -> None:
        self.backend = backend
        self.store = store
        self._threads: dict[str, tuple[list[Message] | None, str]] = {}

    def _listed(self, row: AttachmentRow) -> tuple[Attachment | None, str]:
        """The attachment as the platform lists it now, or why that is not known."""
        if row.res_key not in self._threads:
            reservation = self.store.find_reservation(row.res_key, self.backend.name)
            if reservation is None or reservation.backend != self.backend.name:
                self._threads[row.res_key] = (
                    None, "its reservation is not among those synced from this backend")
            else:
                try:
                    thread = self.backend.list_messages(reservation.backend_id)
                    self._threads[row.res_key] = (thread, "")
                except RentalkitError as exc:
                    self._threads[row.res_key] = (
                        None, f"reading the conversation again gave: {_answered(exc)}")
        thread, note = self._threads[row.res_key]
        if thread is None:
            return None, note
        for message in thread:
            if message.id == row.message_id or row.message_id in message.previous_ids:
                for attachment in message.attachments:
                    if attachment.index == row.idx:
                        return attachment, ""
        return None, "the conversation, read again just now, no longer lists this attachment"

    def probe(self, row: AttachmentRow) -> str:
        listed, note = self._listed(row)
        if listed is not None and listed.inline_data is not None:
            return f"the platform sent the content itself: {_kind(listed.inline_data)}"
        if listed is None:
            attachment, which = row.to_attachment(), "the link on file"
        elif listed.url and listed.url != row.url:
            attachment, which = listed, "a new link"
        else:
            attachment, which = listed, "the same link as on file"
        prefix = f"{note}; " if note else ""
        client = getattr(self.backend, "client", None)
        if attachment.url and client is not None:
            try:
                answer = client.download(attachment.url)
            except RentalkitError as exc:
                # A plain download of the link: the client words this error itself.
                return f"{prefix}{which} gave an error: {_said(exc)}"
            kind = answer.content_type.split(";", 1)[0].strip() or "no type given"
            return (f"{prefix}{which} answered HTTP {answer.status_code} ({kind}) from "
                    f"{answer.host}: {_kind(answer.content)}")
        try:
            data = self.backend.fetch_attachment(attachment)
        except RentalkitError as exc:
            return f"{prefix}asking the platform for the file gave: {_answered(exc)}"
        return f"{prefix}asking the platform for the file gave {_kind(data)}"
