"""F6: download guest attachments into an encrypted local folder.

Guest identity documents are sensitive personal data. Contents are encrypted at rest,
never logged, and never sent anywhere. Logs carry message ids only.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import io
import logging
import os
import re
import sqlite3
import tempfile
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from ..backends.base import RentalBackend, require
from ..errors import (
    AttachmentTooLargeError,
    AttachmentUnavailableError,
    AuthError,
    BackendError,
    NotSupportedError,
    RateLimitError,
    RentalkitError,
)
from ..models import Attachment, Reservation
from ..secrets import DOCUMENTS_KEY, SecretStore
from ..store import MANUAL, AttachmentRow, DocumentRow, Store, not_kept
from .messages import THREAD_STATUSES, refusal

log = logging.getLogger("rentalkit.documents")

ENCRYPTED_SUFFIX = ".enc"
MAX_UPLOAD_BYTES = 25_000_000
# Pictures a web browser draws by itself. The other kinds phones produce (HEIC, TIFF)
# are shown as a JPEG made on the fly, when the packages for that are installed.
BROWSER_PICTURES = ("jpg", "png", "gif", "webp", "avif", "bmp")
CONVERTED_PICTURES = ("heic", "tif")


# -------------------------------------------------------------------- file type


def detect_type(data: bytes) -> tuple[str, str]:
    """(extension, mime type) from the content itself, never from a URL or a name."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg", "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif", "image/gif"
    if data.startswith(b"%PDF-"):
        return "pdf", "application/pdf"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        # The brands the file says it is compatible with follow the major brand.
        size = int.from_bytes(data[0:4], "big")
        others = data[16:min(max(size, 16), 256)]
        if brand in (b"avif", b"avis") or (brand in (b"mif1", b"msf1") and b"avif" in others):
            return "avif", "image/avif"
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"):
            return "heic", "image/heic"
        if brand == b"qt  ":
            return "mov", "video/quicktime"
        if brand in (b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1",
                     b"M4V ", b"dash", b"3gp4", b"3gp5", b"MSNV"):
            return "mp4", "video/mp4"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "tif", "image/tiff"
    if data.startswith(b"BM"):
        return "bmp", "image/bmp"
    return "bin", "application/octet-stream"


def can_convert() -> bool:
    """Whether a HEIC or TIFF picture can be turned into a JPEG here."""
    try:
        import PIL  # noqa: F401
        import pillow_heif  # noqa: F401
    except ImportError:
        return False
    return True


def as_jpeg(data: bytes, ext: str) -> bytes | None:
    """A picture of a kind browsers do not draw, as a JPEG. None when the packages for
    that are not installed or the picture cannot be read. Nothing is written to disk."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    if ext in ("heic", "avif"):
        try:
            import pillow_heif
        except ImportError:
            return None
        pillow_heif.register_heif_opener()
    try:
        with Image.open(io.BytesIO(data)) as opened:
            picture = ImageOps.exif_transpose(opened) or opened
            if picture.mode not in ("RGB", "L"):
                picture = picture.convert("RGB")
            out = io.BytesIO()
            picture.save(out, format="JPEG", quality=88)
            return out.getvalue()
    except Exception as exc:  # noqa: BLE001 - the imaging library raises many kinds
        log.warning("a %s picture could not be converted for viewing: %s", ext,
                    type(exc).__name__)
        return None


# ------------------------------------------------------------------------ paths


def _safe(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9-]+", "_", ascii_text).strip("_")


def build_relpath(
    reservation: Reservation | None, res_key: str, message_id: str, n: int, ext: str
) -> Path:
    """<arrival YYYY-MM>/<airbnb_code>_<guest_lastname>/<message_id>_<n>.<ext>.enc"""
    month = reservation.arrival.strftime("%Y-%m") if reservation else "unknown"
    code = _safe((reservation.airbnb_code if reservation else None) or res_key) or "reservation"
    last = _safe(reservation.last_name if reservation else "") or "guest"
    name = f"{_safe(message_id) or 'message'}_{n}.{ext}{ENCRYPTED_SUFFIX}"
    return Path(month) / f"{code}_{last}" / name


# ------------------------------------------------------------------------ vault


class Vault:
    """Encrypted document folder. The key lives in the secret store, not on disk here."""

    def __init__(self, docs_dir: Path, secrets: SecretStore) -> None:
        self.root = docs_dir
        self._secrets = secrets

    def _fernet(self, *, create: bool) -> Fernet:
        key = self._secrets.get(DOCUMENTS_KEY)
        if not key:
            if not create:
                raise RentalkitError(
                    "the document encryption key is missing from the secret store; "
                    "stored documents cannot be decrypted without it"
                )
            if self.has_files():
                # A new key would hide the loss: what is stored could never be opened.
                raise RentalkitError(
                    f"the document encryption key is missing from the secret store, but "
                    f"{self.root} holds encrypted documents. Restore the key (the keychain "
                    "entry, or the secrets file with its master key) before anything new is "
                    "stored"
                )
            key = Fernet.generate_key().decode()
            self._secrets.set(DOCUMENTS_KEY, key)
        return Fernet(key.encode())

    def require_key(self) -> None:
        """Make sure there is a key to encrypt with, creating one for an empty folder.
        Raises when the key was lost while encrypted documents exist."""
        self._fernet(create=True)

    def has_files(self) -> bool:
        """Whether the folder already holds an encrypted document."""
        try:
            return next(self.root.rglob(f"*{ENCRYPTED_SUFFIX}"), None) is not None
        except OSError:
            return False

    def _mkdirs(self, directory: Path) -> None:
        missing: list[Path] = []
        current = directory
        while not current.exists():
            missing.append(current)
            current = current.parent
        for path in reversed(missing):
            # Another run may have made it in the meantime: that is not a failure.
            path.mkdir(mode=0o700, exist_ok=True)
            os.chmod(path, 0o700)

    def write(self, relpath: Path, data: bytes) -> Path:
        target = self.root / relpath
        self._mkdirs(target.parent)
        token = self._fernet(create=True).encrypt(data)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(token)
        os.chmod(target, 0o600)
        return target

    def read(self, relpath: str | Path) -> bytes:
        target = self.root / relpath
        try:
            token = target.read_bytes()
        except OSError as exc:
            # Without the path: it holds a guest's last name, and this text reaches the
            # error page and the log of the scheduled job.
            raise RentalkitError(
                "the file of a stored document is not in the documents folder "
                "(`rentalkit docs check` says which)") from exc
        try:
            return self._fernet(create=False).decrypt(token)
        except InvalidToken as exc:
            raise RentalkitError(
                "cannot decrypt the document: the key in the secret store does not match"
            ) from exc

    def encrypt_text(self, text: str) -> str:
        """Encrypt a small piece of personal data (a guest record) for the database."""
        return self._fernet(create=True).encrypt(text.encode()).decode()

    def decrypt_text(self, token: str) -> str:
        try:
            return self._fernet(create=False).decrypt(token.encode()).decode()
        except InvalidToken as exc:
            raise RentalkitError(
                "cannot decrypt the guest record: the key in the secret store does not match"
            ) from exc

    def fingerprint(self, text: str) -> str:
        """Keyed hash of `text`: tells that two values are equal without storing them."""
        self._fernet(create=True)  # make sure the key exists
        key = (self._secrets.get(DOCUMENTS_KEY) or "").encode()
        return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()[:32]

    def delete(self, relpath: str | Path) -> None:
        target = self.root / relpath
        with contextlib.suppress(FileNotFoundError):
            target.unlink()
        # Remove folders left empty, up to the vault root.
        parent = target.parent
        while parent != self.root and self.root in parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent


# ------------------------------------------------------------------------- sync


@dataclass
class DocSync:
    stored: int = 0
    duplicates: int = 0
    failed: list[str] = field(default_factory=list)  # message ids, will be retried
    missed: list[str] = field(default_factory=list)  # message ids, every item still missed
    skipped: int = 0  # known pictures of stays whose pictures were not asked for
    # Stored earlier although they were no documents (a web page, an error text): removed
    # and asked for again.
    discarded: int = 0
    # Pictures whose conversation was not read again in this run: they wait for the next.
    later: int = 0
    # Conversations an earlier version stored as text, without a record of what they
    # announce (`past` only): how many were read again in this run to find their
    # attachments, how many are still to be read, and the reservations of those that
    # could not be read in this run (they are among the ones still to be read).
    earlier_read: int = 0
    earlier_left: int = 0
    earlier_failed: list[str] = field(default_factory=list)
    # Conversations this run put aside: the platform refused each of them again, and they
    # are no longer among the ones still to be read. With the platform's answer.
    earlier_refused: dict[str, str] = field(default_factory=dict)


# A download that keeps failing for another reason than an expired link is given up
# after this many tries, so that one broken item is not requested at every sync forever.
MAX_ATTEMPTS = 8
REASON_LIMIT = 200
# A file of a kind this package does not know is kept, unless it is smaller than this.
MIN_UNKNOWN_BYTES = 64
# Conversations read again in one run to get a link that still works. What is left waits
# for the next run.
MAX_RELISTS = 25
# After this many conversations in a row that cannot be read again the platform is taken
# not to be answering: the run stops asking and leaves the rest for the next one.
MAX_UNREAD_IN_A_ROW = 3
READ_TOO_SOON = ("the platform allows two readings of a conversation a minute; it is read "
                 "again at the next run")
JUNK_CHECKED_KEY = "documents.junk_checked"


def reason(exc: Exception) -> str:
    """Why a download failed, short enough to store and show. The texts come from this
    package (message id, HTTP status, error class): never from a document."""
    return " ".join(str(exc).split())[:REASON_LIMIT] or type(exc).__name__


def not_a_file(data: bytes) -> str | None:
    """Say why `data` is not a document, or None when it may be one.

    A link that has expired, or that needs a login, often answers with a web page or an
    error message instead of an error status. Text like that is not what a guest sent.
    """
    if not data:
        return "the platform returned nothing"
    if detect_type(data)[0] != "bin":
        return None
    head = data[:2048]
    text = None
    if b"\x00" not in head:
        # The cut may fall inside a character: allow for up to three bytes of it.
        for cut in range(4 if len(data) > len(head) else 1):
            with contextlib.suppress(UnicodeDecodeError):
                text = head[:len(head) - cut].decode("utf-8").lstrip("\ufeff \t\r\n")
                break
    if text is None:
        # Binary of a kind this package does not know: kept, unless it is too small to
        # be anything.
        if len(data) < MIN_UNKNOWN_BYTES:
            return (f"what came back is only {len(data)} bytes, too little for a picture "
                    "or a PDF")
        return None
    if text[:1] == "<":
        kind = "a web page"
    elif text[:1] in ("{", "["):
        kind = "a data message"
    else:
        kind = "plain text"
    return (f"what came back is {kind}, not a picture or a PDF: the link has probably "
            "expired or needs a login")


def describe(row: AttachmentRow) -> str:
    """What became of an attachment, in words the pages and the commands share."""
    if row.document_id and row.status in ("stored", "duplicate"):
        return f"stored as document {row.document_id}"
    if row.status == "pending":
        return "not downloaded yet" + (f" (last try: {row.error})" if row.error else "")
    if row.status == "missed":
        return "could not be downloaded" + (f": {row.error}" if row.error else "")
    if row.status == "skipped":
        return "not downloaded, because this stay is outside the days the sync covers"
    if row.status == "purged":
        return "deleted with the documents of this stay"
    if row.status == "dismissed":
        return "could not be downloaded; you marked it as dealt with"
    if row.status == "ignored":
        return "not downloaded: " + (row.error or "it is not a picture or a PDF")
    return row.status


def discard_junk(store: Store, vault: Vault) -> int:
    """Remove "documents" that are no documents, once.

    An earlier version filed whatever a link answered, also the web page or the error
    text of a link that had expired. Such a file is removed and the picture it stands
    for is asked for again. Returns how many were removed.
    """
    if store.get_meta(JUNK_CHECKED_KEY):
        return 0
    removed = 0
    complete = True
    for doc in store.documents():
        if doc.ext != "bin" or doc.backend == MANUAL:
            continue
        try:
            data = vault.read(doc.path)
        except RentalkitError:
            complete = False  # no key or no file: nothing can be said about this one
            continue
        if not_a_file(data):
            vault.delete(doc.path)
            store.delete_document(doc.id, requeue=True)
            removed += 1
    if complete:
        store.set_meta(JUNK_CHECKED_KEY, "1")
    if removed:
        store.audit("", "documents.discard", {"count": removed})
        log.info("removed %s stored file(s) that were not documents", removed)
    return removed


def _read_again(
    backend: RentalBackend, store: Store, keys: list[str],
    fresh: dict[tuple[str, int], Attachment],
    refused: dict[str, str] | None = None,
) -> dict[str, str]:
    """Read these conversations again, so that each waiting picture is asked for with a
    link (or content) the platform handed out just now, not one stored hours ago.
    Returns the conversations that could not be read, each with the reason. Those the
    platform refused by itself are noted in `refused`, with its answer."""
    unread: dict[str, str] = {}
    for key in keys:
        reservation = store.find_reservation(key, backend.name)
        if reservation is None or reservation.backend != backend.name:
            unread[key] = "its reservation is not among those synced from this backend"
            continue
        try:
            thread = backend.list_messages(reservation.backend_id)
        except (AuthError, RateLimitError, NotSupportedError):
            raise
        except BackendError as exc:
            log.warning("conversation of reservation %s not read again: %s",
                        reservation.backend_id, type(exc).__name__)
            unread[key] = _why_unread(exc)
            answer = refusal(backend, exc)
            if answer and refused is not None:
                refused[key] = answer
            continue
        store.upsert_messages(reservation, thread, attachments=True)
        for message in thread:
            for attachment in message.attachments:
                fresh[(attachment.message_id, attachment.index)] = attachment
    return unread


def _why_unread(exc: BackendError) -> str:
    """Why a conversation could not be read again, for the picture that waits for it."""
    if "HTTP 429" in str(exc):
        # Refused and not waited for: the limit of this one conversation (see the
        # adapter). Nothing is wrong with the picture, and the owner need not do anything.
        return READ_TOO_SOON
    return f"the conversation could not be read again ({type(exc).__name__})"


def _read_earlier(
    backend: RentalBackend, store: Store, limit: int,
    fresh: dict[tuple[str, int], Attachment], result: DocSync,
) -> dict[str, str]:
    """Read again, at most `limit` of them, the conversations that were never checked
    for attachments (see `Store.unchecked_threads`): an earlier version stored them as
    text, so nothing here knows of their pictures. Reading one stores the listing, which
    queues its pictures, and notes the links just handed out in `fresh`.

    One conversation that cannot be read does not stop the others. After some in a row
    that got no answer the platform is taken not to be answering, and the rest waits for
    the next run. A conversation the platform refuses by itself is its answer about that
    one: it does not count towards that, and after `MAX_REFUSALS` such answers the
    conversation is put aside (`result.earlier_refused`) instead of being announced as
    still to be read for ever.
    Returns the conversations that could not be read, each with the reason.
    """
    unread: dict[str, str] = {}
    in_a_row = 0
    for key in store.unchecked_threads(backend.name)[:limit]:
        refused: dict[str, str] = {}
        try:
            problem = _read_again(backend, store, [key], fresh, refused).get(key)
        except RentalkitError:
            raise
        except Exception as exc:  # noqa: BLE001 - one odd conversation must not stop the others
            log.error("conversation of %s could not be handled: %s", key, type(exc).__name__)
            problem = f"unexpected answer ({type(exc).__name__})"
        if problem is None:
            # Whatever key the reading was filed under, this conversation is dealt with:
            # it must not be offered again for ever.
            store.note_reading(backend.name, key)
            result.earlier_read += 1
            in_a_row = 0
            continue
        store.note_reading_failed(backend.name, key, refused=refused.get(key))
        unread[key] = problem
        if key in refused:
            in_a_row = 0  # the platform is there: this says nothing about the others
        elif problem != READ_TOO_SOON:
            in_a_row += 1
            if in_a_row >= MAX_UNREAD_IN_A_ROW:
                break
    aside = store.refused_threads(backend.name)
    result.earlier_refused = {key: aside[key] for key in unread if key in aside}
    result.earlier_failed = [key for key in unread if key not in aside]
    result.earlier_left = len(store.unchecked_threads(backend.name))
    return unread


def sync_documents(
    backend: RentalBackend,
    store: Store,
    vault: Vault,
    *,
    fresh: dict[tuple[str, int], Attachment] | None = None,
    retry_missed: bool = False,
    past: bool = False,
    res_key: str | None = None,
    relists: int = MAX_RELISTS,
) -> DocSync:
    """Download every attachment not stored yet (of one reservation, with `res_key`).

    `fresh` holds attachments from a reading of the conversations that just happened,
    including content the backend delivered inline. A waiting picture that is not among
    them has its conversation read again first (at most `relists` conversations in one
    run): a link handed out earlier may have stopped working, so a stored one is not
    relied on.
    `retry_missed` also takes what could not be had before, `past` what was left out
    because the stay was outside the sync window. With `past` and no `res_key` the
    conversations an earlier version stored as text are read again first, out of the
    same `relists`: only then are their pictures known at all. Whatever cannot be stored
    keeps the reason with it, so the pages can say why.
    """
    require(backend, "attachments", "downloading guest attachments")
    vault.require_key()  # before anything is downloaded that could then not be stored
    result = DocSync()
    result.discarded = discard_junk(store, vault)
    store.strand_attachments(backend.name)
    known = dict(fresh or {})
    readings = max(relists, 0)
    unread: dict[str, str] = {}
    if past and res_key is None:
        unread = _read_earlier(backend, store, readings, known, result)
        readings -= result.earlier_read + len(unread)
    again = [status for status, wanted in (("missed", retry_missed), ("skipped", past))
             if wanted]
    if again:
        keys = [res_key] if res_key else store.attachment_keys(backend.name, again)
        for key in keys:
            store.requeue_attachments(backend.name, key, again)
    waiting = store.attachments(backend.name, ["pending"], res_key=res_key)
    stale: list[str] = []
    for row in waiting:
        if ((row.message_id, row.idx) not in known and row.res_key not in stale
                and row.res_key not in unread):
            stale.append(row.res_key)
    left = stale[readings:]
    if stale:
        unread.update(_read_again(backend, store, stale[:readings], known))
        # Reading again can rename a message (see Store.upsert_messages): start over.
        waiting = store.attachments(backend.name, ["pending"], res_key=res_key)
    for row in waiting:
        attachment = known.get((row.message_id, row.idx))
        if attachment is None and row.res_key in left:
            result.later += 1  # its conversation is read again at the next run
            continue
        if attachment is None and row.res_key in unread:
            _failed(store, row, unread[row.res_key], result)
            continue
        if store.attachment_status(row) != "pending":
            continue  # another run dealt with it since the list was made
        attachment = attachment or row.to_attachment()
        unwanted = not_kept(attachment.mime_type)
        if unwanted:
            store.set_attachment_status(row, "ignored", error=unwanted)
            continue
        try:
            data = backend.fetch_attachment(attachment)
        except AttachmentTooLargeError as exc:
            # Final, like a video: a new link would only have that much read once more.
            store.set_attachment_status(row, "ignored", error=reason(exc), attempted=True)
            continue
        except AttachmentUnavailableError as exc:
            store.set_attachment_status(row, "missed", error=reason(exc), attempted=True)
            continue
        except (NotSupportedError, AuthError, RateLimitError):
            raise
        except BackendError as exc:
            log.warning("attachment download failed for message %s: %s", row.message_id,
                        type(exc).__name__)
            _failed(store, row, reason(exc), result)
            continue
        except Exception as exc:  # noqa: BLE001 - one odd answer must not stop the others
            log.error("attachment of message %s could not be handled: %s", row.message_id,
                      type(exc).__name__)
            _failed(store, row, f"unexpected answer ({type(exc).__name__})", result)
            continue
        problem = not_a_file(data)
        if problem:
            store.set_attachment_status(row, "missed", error=problem, attempted=True)
            continue
        digest = hashlib.sha256(data).hexdigest()
        existing = store.document_by_sha(digest)
        if existing is not None:
            _on_file(store, row, existing, result)
            continue
        ext, mime = detect_type(data)
        reservation = store.find_reservation(row.res_key, backend.name)
        relpath = build_relpath(reservation, row.res_key, row.message_id, row.idx, ext)
        _file(vault, relpath, data)
        try:
            doc_id = store.add_document(
                sha256=digest, size=len(data), ext=ext, mime_type=mime, path=str(relpath),
                attachment=row,
            )
        except sqlite3.IntegrityError:
            # Another run (a second command, the scheduled job) filed the same content
            # between the look-up above and here: the picture is on file, once.
            existing = store.document_by_sha(digest)
            if existing is None:
                raise
            if existing.path != str(relpath):
                vault.delete(relpath)
            _on_file(store, row, existing, result)
            continue
        store.set_attachment_status(row, "stored", document_id=doc_id, attempted=True)
        result.stored += 1
        log.info("stored document %s from message %s", doc_id, row.message_id)
    result.missed = [row.message_id
                     for row in store.attachments(backend.name, ["missed"], res_key=res_key)]
    result.skipped = len(store.attachments(backend.name, ["skipped"], res_key=res_key))
    return result


def _file(vault: Vault, relpath: Path, data: bytes) -> None:
    """Write a document into the folder, or say in one sentence that it cannot be done.
    The sentence names the folder, never the file: its path holds a guest's last name."""
    try:
        vault.write(relpath, data)
    except OSError as exc:
        raise RentalkitError(
            f"cannot write into the documents folder {vault.root}: "
            f"{exc.strerror or type(exc).__name__}") from exc


def _on_file(store: Store, row: AttachmentRow, existing: DocumentRow, result: DocSync) -> None:
    """What was downloaded is on file already. When the document on file was made from
    this very attachment (another run stored it a moment ago), the attachment is stored,
    not a second copy of something else."""
    own = (existing.backend, existing.message_id, existing.idx) == (
        row.backend, row.message_id, row.idx)
    store.set_attachment_status(row, "stored" if own else "duplicate",
                                document_id=existing.id, attempted=True)
    if not own:
        result.duplicates += 1


def _failed(store: Store, row: AttachmentRow, why: str, result: DocSync) -> None:
    """A try that may work next time: wait, until it has failed too often."""
    given_up = row.attempts + 1 >= MAX_ATTEMPTS
    store.set_attachment_status(row, "missed" if given_up else "pending", error=why,
                                attempted=True)
    if not given_up:
        result.failed.append(row.message_id)


def fetch_thread(
    backend: RentalBackend, store: Store, vault: Vault, reservation: Reservation
) -> DocSync:
    """Ask the platform for one conversation again and download every picture in it that
    is not stored yet: the way to get the pictures of a stay outside the sync window, and
    to try again what was missed, with the link the platform hands out now."""
    require(backend, "attachments", "downloading guest attachments")
    if reservation.backend != backend.name:
        raise RentalkitError(
            f"reservation {reservation.key} was last synced from {reservation.backend}; "
            f"run `rentalkit reservations sync` with {backend.name} first")
    try:
        thread = backend.list_messages(reservation.backend_id)
    except (AuthError, RateLimitError, NotSupportedError):
        raise
    except BackendError as exc:
        # On record, so that a conversation the platform refuses again and again is
        # named as that instead of being offered for ever (see Store.refused_threads).
        store.note_reading_failed(backend.name, reservation.key,
                                  refused=refusal(backend, exc))
        raise
    store.upsert_messages(reservation, thread, attachments=True)
    store.requeue_attachments(backend.name, reservation.key,
                              ("missed", "skipped", "dismissed"))
    fresh = {(a.message_id, a.index): a for m in thread for a in m.attachments}
    return sync_documents(backend, store, vault, fresh=fresh, res_key=reservation.key)


def never_read(store: Store, backend_name: str, today: date) -> list[Reservation]:
    """The stays of this backend that have ended and whose conversation was never read
    here: no message of theirs is stored and no reading is on record. Oldest first.

    A sync reads the conversations of the days it covers, so a stay that ended before
    them is in this state until its conversation is asked for. One that was read and
    holds nothing is not: the reading is on record. Nor is one the platform refused
    more than once (`Store.refused_threads`): it is put aside and named as that.
    """
    seen = (set(store.thread_keys()) | store.read_threads(backend_name)
            | set(store.refused_threads(backend_name)))
    ended = store.reservations(end=today - timedelta(days=1), by="departure",
                               statuses=THREAD_STATUSES, dedupe=False)
    found: dict[str, Reservation] = {}
    for reservation in ended:
        if reservation.backend == backend_name and reservation.key not in seen:
            found.setdefault(reservation.key, reservation)
    return list(found.values())


def add_document(
    store: Store, vault: Vault, reservation: Reservation, data: bytes
) -> tuple[DocumentRow, bool]:
    """Store a file the owner hands over, for a backend that does not deliver attachments
    or a document received some other way. Returns the document and whether it is new.

    A file that is on file already is not stored twice. When it was filed for another
    stay (a guest who comes back and shows the same document), it is recorded as
    belonging to this stay as well.
    """
    if not data:
        raise RentalkitError("the file is empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise RentalkitError("the file is larger than 25 MB")
    digest = hashlib.sha256(data).hexdigest()
    existing = store.document_by_sha(digest)
    if existing is not None:
        if not (vault.root / existing.path).is_file():
            # On record, but its file is gone (a folder restored without it, a file
            # removed by hand). The very same content is handed in: put it back.
            _file(vault, Path(existing.path), data)
        if reservation.key not in store.document_keys(existing.id):
            store.link_document(existing.id, reservation.key)
            store.audit("", "documents.add",
                        {"document_id": existing.id, "reservation": reservation.key})
        return existing, False
    ext, mime = detect_type(data)
    if ext == "bin":
        raise RentalkitError("this is not a picture or a PDF")
    message_id = f"upload-{digest[:12]}"
    relpath = build_relpath(reservation, reservation.key, message_id, 0, ext)
    _file(vault, relpath, data)
    origin = AttachmentRow(backend=MANUAL, message_id=message_id, idx=0,
                           res_key=reservation.key, name=None, mime_type=mime, url=None,
                           status="stored", document_id=None)
    doc_id = store.add_document(sha256=digest, size=len(data), ext=ext, mime_type=mime,
                                path=str(relpath), attachment=origin)
    store.audit("", "documents.add", {"document_id": doc_id, "reservation": reservation.key})
    log.info("stored document %s added by hand", doc_id)
    return get_document(store, doc_id), True


# ----------------------------------------------------------------- open and purge


def get_document(store: Store, doc_id: int) -> DocumentRow:
    doc = store.document(doc_id)
    if doc is None:
        raise RentalkitError(f"no document with id {doc_id}")
    return doc


@contextlib.contextmanager
def decrypted_copy(store: Store, vault: Vault, doc_id: int) -> Iterator[Path]:
    """Decrypt a document to a private temporary file and remove it afterwards."""
    doc = get_document(store, doc_id)
    data = vault.read(doc.path)
    directory = Path(tempfile.mkdtemp(prefix="rentalkit-"))
    os.chmod(directory, 0o700)
    target = directory / f"document-{doc.id}.{doc.ext}"
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        yield target
    finally:
        with contextlib.suppress(FileNotFoundError):
            target.unlink()
        with contextlib.suppress(OSError):
            directory.rmdir()


def purge(
    store: Store,
    vault: Vault,
    *,
    older_than_days: int,
    apply: bool,
    now: datetime | None = None,
) -> list[DocumentRow]:
    """Documents kept longer than `older_than_days`. Deletes them only with apply.

    The days count from the end of the stay, or from the day the document was stored when
    that is later or the reservation is unknown. A document sent weeks before arrival is
    therefore never deleted before the guest has left.
    """
    if older_than_days < 1:
        raise RentalkitError("--older-than must be at least 1 day")
    cutoff = (now or datetime.now(UTC)) - timedelta(days=older_than_days)
    old: list[DocumentRow] = []
    for doc in store.documents():
        reference = doc.downloaded_at
        # The same file can belong to several stays (a returning guest): it is kept until
        # the last of them is over.
        for key in store.document_keys(doc.id):
            reservation = store.find_reservation(key)
            if reservation is not None:
                ended = datetime.combine(reservation.departure, time.max, tzinfo=UTC)
                reference = max(reference, ended)
        if reference < cutoff:
            old.append(doc)
    if apply:
        for doc in old:
            vault.delete(doc.path)
            store.delete_document(doc.id)
        if old:
            store.audit("", "documents.purge",
                        {"older_than_days": older_than_days, "document_ids": [d.id for d in old]})
    return old
