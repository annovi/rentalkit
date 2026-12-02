"""F6: download guest attachments into an encrypted local folder.

Guest identity documents are sensitive personal data. Contents are encrypted at rest,
never logged, and never sent anywhere. Logs carry message ids only.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
import os
import re
import tempfile
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from ..backends.base import RentalBackend, require
from ..errors import AttachmentUnavailableError, BackendError, RentalkitError
from ..models import Attachment, Reservation
from ..secrets import DOCUMENTS_KEY, SecretStore
from ..store import AttachmentRow, DocumentRow, Store

log = logging.getLogger("rentalkit.documents")

ENCRYPTED_SUFFIX = ".enc"
MAX_UPLOAD_BYTES = 25_000_000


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
        if brand in (b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1", b"msf1"):
            return "heic", "image/heic"
        if brand in (b"avif", b"avis"):
            return "avif", "image/avif"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "tif", "image/tiff"
    if data.startswith(b"BM"):
        return "bmp", "image/bmp"
    return "bin", "application/octet-stream"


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
            key = Fernet.generate_key().decode()
            self._secrets.set(DOCUMENTS_KEY, key)
        return Fernet(key.encode())

    def _mkdirs(self, directory: Path) -> None:
        missing: list[Path] = []
        current = directory
        while not current.exists():
            missing.append(current)
            current = current.parent
        for path in reversed(missing):
            path.mkdir(mode=0o700)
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
            raise RentalkitError(f"document file is missing: {relpath}") from exc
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


def sync_documents(
    backend: RentalBackend,
    store: Store,
    vault: Vault,
    *,
    fresh: dict[tuple[str, int], Attachment] | None = None,
    retry_missed: bool = False,
) -> DocSync:
    """Download every attachment not stored yet.

    `fresh` holds attachments from the message sync that just ran, including content the
    backend delivered inline. An expired link is recorded as `missed`.
    """
    require(backend, "attachments", "downloading guest attachments")
    result = DocSync()
    statuses = ["pending", "missed"] if retry_missed else ["pending"]
    for row in store.attachments(backend.name, statuses):
        attachment = (fresh or {}).get((row.message_id, row.idx)) or row.to_attachment()
        try:
            data = backend.fetch_attachment(attachment)
        except AttachmentUnavailableError:
            store.set_attachment_status(row, "missed", error="link expired or content gone")
            continue
        except BackendError as exc:
            log.warning("attachment download failed for message %s: %s", row.message_id,
                        type(exc).__name__)
            result.failed.append(row.message_id)
            continue
        if not data:
            store.set_attachment_status(row, "missed", error="empty content")
            continue
        digest = hashlib.sha256(data).hexdigest()
        existing = store.document_by_sha(digest)
        if existing is not None:
            store.set_attachment_status(row, "duplicate", document_id=existing.id)
            result.duplicates += 1
            continue
        ext, mime = detect_type(data)
        reservation = store.find_reservation(row.res_key, backend.name)
        relpath = build_relpath(reservation, row.res_key, row.message_id, row.idx, ext)
        vault.write(relpath, data)
        doc_id = store.add_document(
            sha256=digest, size=len(data), ext=ext, mime_type=mime, path=str(relpath),
            attachment=row,
        )
        store.set_attachment_status(row, "stored", document_id=doc_id)
        result.stored += 1
        log.info("stored document %s from message %s", doc_id, row.message_id)
    result.missed = [row.message_id for row in store.attachments(backend.name, ["missed"])]
    return result


def add_document(
    store: Store, vault: Vault, reservation: Reservation, data: bytes
) -> tuple[DocumentRow, bool]:
    """Store a file the owner hands over, for a backend that does not deliver attachments
    or a document received some other way. Returns the document and whether it is new."""
    if not data:
        raise RentalkitError("the file is empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise RentalkitError("the file is larger than 25 MB")
    digest = hashlib.sha256(data).hexdigest()
    existing = store.document_by_sha(digest)
    if existing is not None:
        return existing, False
    ext, mime = detect_type(data)
    if ext == "bin":
        raise RentalkitError("this is not a picture or a PDF")
    message_id = f"upload-{digest[:12]}"
    relpath = build_relpath(reservation, reservation.key, message_id, 0, ext)
    vault.write(relpath, data)
    origin = AttachmentRow(backend="manual", message_id=message_id, idx=0,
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
        reservation = store.find_reservation(doc.res_key)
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
