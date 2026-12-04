"""SQLite cache and audit log.

Every table carries a `backend` column. `res_key` is the Airbnb confirmation code when
there is one, so data survives a backend switch. Document *contents* are never stored
here; only their hash, size and encrypted path. Guest records are stored as an encrypted
blob: this file never holds a guest's identity data in clear text.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from .errors import RentalkitError
from .models import (
    MOVES,
    PENDING_PREFIX,
    Attachment,
    CleaningLine,
    CleaningStatement,
    InvoiceLine,
    Message,
    PricePeriod,
    PriceVersion,
    Reservation,
    ReservationStatus,
    SavedPeriod,
    Sender,
    name_key,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS reservations (
    backend TEXT NOT NULL,
    backend_id TEXT NOT NULL,
    airbnb_code TEXT,
    res_key TEXT NOT NULL,
    status TEXT NOT NULL,
    arrival TEXT NOT NULL,
    departure TEXT NOT NULL,
    adults INTEGER NOT NULL,
    children INTEGER NOT NULL,
    infants INTEGER,
    guest_name TEXT NOT NULL DEFAULT '',
    guest_first_name TEXT,
    guest_last_name TEXT,
    guest_country TEXT,
    channel TEXT NOT NULL DEFAULT '',
    total_price TEXT,
    currency TEXT NOT NULL,
    created_at TEXT,
    modified_at TEXT,
    raw TEXT NOT NULL,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (backend, backend_id)
);
CREATE INDEX IF NOT EXISTS reservations_key ON reservations (res_key);
CREATE INDEX IF NOT EXISTS reservations_arrival ON reservations (arrival);

CREATE TABLE IF NOT EXISTS messages (
    backend TEXT NOT NULL,
    id TEXT NOT NULL,
    reservation_id TEXT NOT NULL,
    res_key TEXT NOT NULL,
    sent_at TEXT,
    sender TEXT NOT NULL,
    body TEXT NOT NULL,
    remote_read INTEGER,
    local_read INTEGER NOT NULL DEFAULT 0,
    raw TEXT NOT NULL,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (backend, id)
);
CREATE INDEX IF NOT EXISTS messages_key ON messages (res_key);

CREATE TABLE IF NOT EXISTS thread_readings (
    backend TEXT NOT NULL,
    res_key TEXT NOT NULL,
    read_at TEXT,
    failed_at TEXT,
    refusals INTEGER NOT NULL DEFAULT 0,
    refused_with TEXT,
    PRIMARY KEY (backend, res_key)
);

CREATE TABLE IF NOT EXISTS attachments (
    backend TEXT NOT NULL,
    message_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    res_key TEXT NOT NULL,
    name TEXT,
    mime_type TEXT,
    url TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    document_id INTEGER,
    error TEXT,
    updated_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (backend, message_id, idx)
);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    ext TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    path TEXT NOT NULL,
    backend TEXT NOT NULL,
    message_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    res_key TEXT NOT NULL,
    downloaded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS guests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    res_key TEXT NOT NULL,
    position INTEGER NOT NULL,
    source TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0,
    person TEXT,
    document_sha TEXT,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS guests_key ON guests (res_key);

CREATE TABLE IF NOT EXISTS document_scans (
    sha256 TEXT NOT NULL,
    res_key TEXT NOT NULL,
    status TEXT NOT NULL,
    scanned_at TEXT NOT NULL,
    PRIMARY KEY (sha256, res_key)
);

CREATE TABLE IF NOT EXISTS knowledge_vectors (
    text_sha TEXT NOT NULL,
    model TEXT NOT NULL,
    vector BLOB NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (text_sha, model)
);

CREATE TABLE IF NOT EXISTS invoice_lines (
    backend TEXT NOT NULL,
    backend_id TEXT NOT NULL,
    res_key TEXT NOT NULL,
    idx INTEGER NOT NULL,
    kind TEXT NOT NULL,
    description TEXT NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (backend, backend_id, idx)
);

CREATE TABLE IF NOT EXISTS cleaning_statements (
    month TEXT PRIMARY KEY,          -- YYYY-MM
    currency TEXT NOT NULL,
    stated_total TEXT,               -- the total the statement itself gives, if any
    source TEXT NOT NULL,            -- csv, picture or typed
    imported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cleaning_lines (
    month TEXT NOT NULL,
    idx INTEGER NOT NULL,
    day TEXT NOT NULL,
    amount TEXT NOT NULL,
    guests INTEGER,
    note TEXT NOT NULL DEFAULT '',
    parts TEXT,                      -- an amount written as a sum, as written: 60+15
    PRIMARY KEY (month, idx)
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    backend TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    backend TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (backend, key)
);

CREATE TABLE IF NOT EXISTS price_periods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    price TEXT NOT NULL,
    weekend_price TEXT,
    min_stay INTEGER,
    moves TEXT NOT NULL DEFAULT 'date',
    origin TEXT NOT NULL,      -- push | file | calendar
    saved_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS price_periods_start ON price_periods (start_date);

CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    backend TEXT NOT NULL,
    night TEXT NOT NULL,
    price TEXT NOT NULL,
    min_stay INTEGER,
    seen_at TEXT NOT NULL,     -- when the night was first seen or written with these values
    source TEXT NOT NULL,      -- calendar | csv | periods.remove
    audit_id INTEGER
);
CREATE INDEX IF NOT EXISTS price_history_night ON price_history (backend, night, id);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat(timespec="seconds") if value else None


def _json(value: Any) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# What can have happened to a picture a message announces:
#   pending    queued; downloaded at the next sync
#   stored     saved as a document (document_id)
#   duplicate  the same content was already saved (document_id)
#   missed     the platform no longer hands it out, or what it handed out was not a file;
#              `error` says which. Tried again at later readings of its conversation,
#              MAX_LINK_RETRIES times in all.
#   skipped    seen, not asked for: the stay lies outside the window whose pictures are
#              downloaded. Becomes pending when the owner asks for that conversation.
#   purged     the document was deleted (retention); never downloaded again
#   dismissed  missed, and the owner said it is dealt with (uploaded by hand, not needed)
#   ignored    not kept: of a kind that is not (a video), or larger than what is
#              downloaded; `error` says which. Never asked for again.
ATTACHMENT_STATUSES = ("pending", "stored", "duplicate", "missed", "skipped", "purged",
                       "dismissed", "ignored")
# A missed picture is tried again by itself, at later readings of its conversation, until
# it has been tried this many times. A refusal is often a passing one (a picture asked
# for seconds after it was sent); one that lasts costs these few tries and no more.
MAX_LINK_RETRIES = 5
# A conversation the platform refuses by itself this many times (its answer about that one
# conversation, not a platform that is down) is put aside: it is named, and no longer
# asked for with the others. Reading it on request, or a sync that reaches it, lifts that.
MAX_REFUSALS = 2
VIDEO_REASON = ("it is a video; only pictures and PDF files are kept here (watch it on the "
                "booking platform)")
# Stands where a backend's name would, for a file the owner handed in: no channel manager
# delivered it.
MANUAL = "manual"
# A reply sent from here is kept as it was sent until a reading of the conversation
# brings the platform's own copy. One that a reading still does not show this long after
# it was sent is marked as not confirmed; the mark is shown for PENDING_KEPT, counted
# from the reading that set it, and then the reply is dropped.
PENDING_GRACE = timedelta(minutes=5)
PENDING_KEPT = timedelta(days=7)
# A reply whose conversation could not be read at all since it was sent is marked the
# same way once it is this old: nothing is known about it, and that must be said.
UNREAD_GRACE = timedelta(days=1)
# How far the platform's clock and this machine's may be apart.
CLOCK_SKEW = timedelta(minutes=2)
# How a saved price period got there: written with `prices push`, taken over from a file,
# or taken over from the calendar of the platform.
PERIOD_ORIGINS = ("push", "file", "calendar")
# How many reservation keys one query names when something is asked for a whole list of
# stays (`threads`, `document_counts`, `guest_counts`). An SQLite built before 3.32 takes
# 999 values in a statement; a list of stays is rarely this long, so it is one query.
KEYS_AT_ONCE = 900


def _batches(keys: list[str]) -> Iterable[list[str]]:
    for start in range(0, len(keys), KEYS_AT_ONCE):
        yield keys[start:start + KEYS_AT_ONCE]


def not_kept(mime_type: str | None) -> str | None:
    """Why an attachment announced as this kind is not downloaded, or None."""
    return VIDEO_REASON if (mime_type or "").strip().lower().startswith("video/") else None


@dataclass(frozen=True)
class AttachmentRow:
    backend: str
    message_id: str
    idx: int
    res_key: str
    name: str | None
    mime_type: str | None
    url: str | None
    status: str
    document_id: int | None
    error: str | None = None
    attempts: int = 0
    updated_at: datetime | None = None

    def to_attachment(self) -> Attachment:
        return Attachment(
            backend=self.backend,
            message_id=self.message_id,
            index=self.idx,
            name=self.name,
            mime_type=self.mime_type,
            url=self.url,
        )


@dataclass(frozen=True)
class DocumentRow:
    id: int
    sha256: str
    size: int
    ext: str
    mime_type: str
    path: str  # relative to docs_dir
    backend: str
    message_id: str
    idx: int
    res_key: str
    downloaded_at: datetime


@dataclass(frozen=True)
class GuestRow:
    id: int
    res_key: str
    position: int
    source: str  # "scan" (read from a document) or "manual"
    confirmed: bool
    person: str | None  # keyed fingerprint: the same person is added only once
    document_sha: str | None
    data: str  # encrypted JSON of a Guest
    updated_at: datetime


# How long a command waits for another process that is writing to the database (the
# scheduled sync and a command run by hand share one file) before it gives up. SQLite's
# own five seconds are less than one sync may hold it.
LOCK_WAIT_SECONDS = 30.0
IN_USE = "the database is in use by another process. Try again in a moment."


# A reason an earlier version kept with a picture, with the words of the platform's
# answer in it: "<backend> API error: HTTP 500 on GET /path (words" and "<backend> API
# error on GET /path: words", the texts of `ApiClient.decode` and of Beds24's own error.
# The first group is what this package wrote itself.
_QUOTED_REASON = re.compile(
    r"^(\w+ API error(?:: HTTP \d{3})? on [A-Z]+ /[^\s:(]*)(?: \(|: ).*$", re.DOTALL)


def database_in_use(exc: sqlite3.OperationalError) -> bool:
    """Whether SQLite gave up waiting for another process: nothing is wrong with the
    database, so one line says so. Any other error of SQLite stays loud."""
    return "locked" in str(exc)


@dataclass(frozen=True)
class CleaningLineRow:
    """A line of a cleaner's statement where it is stored."""

    month: str  # the statement it belongs to, YYYY-MM
    idx: int  # its place in that statement
    line: CleaningLine


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            parent = Path(self.path).parent
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not Path(self.path).exists():
                # Create with owner-only permissions before SQLite touches it.
                os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        self._db = sqlite3.connect(self.path, check_same_thread=False,
                                   timeout=LOCK_WAIT_SECONDS)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._migrate()
        self._db.commit()

    def _migrate(self) -> None:
        """What changed in a table after a database may already exist."""
        columns = {row["name"] for row in self._db.execute("PRAGMA table_info(cleaning_lines)")}
        if "parts" not in columns:
            self._db.execute("ALTER TABLE cleaning_lines ADD COLUMN parts TEXT")
        columns = {row["name"] for row in self._db.execute("PRAGMA table_info(attachments)")}
        if "attempts" not in columns:
            self._db.execute(
                "ALTER TABLE attachments ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        columns = {row["name"] for row in self._db.execute("PRAGMA table_info(thread_readings)")}
        if "refusals" not in columns:
            self._db.execute(
                "ALTER TABLE thread_readings ADD COLUMN refusals INTEGER NOT NULL DEFAULT 0")
            self._db.execute("ALTER TABLE thread_readings ADD COLUMN refused_with TEXT")
        key = [row["name"] for row in self._db.execute("PRAGMA table_info(document_scans)")
               if row["pk"]]
        if key == ["sha256"]:
            # One record for each document became one for each document and stay: the
            # same file can belong to two stays, and each is read for its own guests.
            # What is on record stands for the stay the document was filed under. In one
            # transaction, so that a run cut short leaves the table as it was.
            self._db.commit()
            self._db.execute("BEGIN")
            self._db.execute("ALTER TABLE document_scans RENAME TO document_scans_before")
            self._db.execute(
                "CREATE TABLE document_scans (sha256 TEXT NOT NULL, res_key TEXT NOT NULL, "
                "status TEXT NOT NULL, scanned_at TEXT NOT NULL, "
                "PRIMARY KEY (sha256, res_key))")
            self._db.execute(
                "INSERT INTO document_scans (sha256, res_key, status, scanned_at) "
                "SELECT sha256, res_key, status, scanned_at FROM document_scans_before")
            self._db.execute("DROP TABLE document_scans_before")
            self._db.commit()
        self._settle_copies()
        self._settle_reasons()

    def _settle_reasons(self) -> None:
        """An earlier version kept the reason of a failed download as the whole text of
        the error, with the words of the platform's answer that the text quoted. The
        reason is shown on the pages and printed by `docs check`, in a report that is
        passed on, and a picture that is missed is not tried again, so nothing else
        would rewrite it. The quote is cut, as `documents.reason` leaves it out today.

        Only the two shapes this package gave such an error. A reason that quotes
        nothing is left as it is, so this runs at every start. What was cut is written
        nowhere: the record of it holds a count.
        """
        rows = self._db.execute(
            "SELECT rowid, error FROM attachments WHERE error LIKE '% API error%'").fetchall()
        cut = 0
        for row in rows:
            clean = _QUOTED_REASON.sub(r"\1", row["error"])
            if clean != row["error"]:
                self._db.execute("UPDATE attachments SET error = ? WHERE rowid = ?",
                                 (clean, row["rowid"]))
                cut += 1
        if cut:
            self._db.execute(
                "INSERT INTO audit (ts, backend, action, detail) VALUES (?,?,?,?)",
                (_now(), "", "documents.reasons", _json({"count": cut})))

    def _settle_copies(self) -> None:
        """An earlier version could leave a document that no attachment held as its own,
        while every attachment that carried it was labelled a copy of it (after an update
        that looked at a picture again, see `_adopt`): the lists then showed copies of a
        file and no original. Such a document is given to an attachment of its own
        backend and stay that carried it: the one it is listed under when that is among
        them, else the first one noted.

        Rows and labels only: no file is read, written or downloaded. A database without
        such a document is left as it is, so this runs at every start. A file handed in
        by the owner is never given to a message (see `claim_document`).
        """
        rows = self._db.execute(
            """
            SELECT d.id AS doc_id, a.backend, a.message_id, a.idx
            FROM attachments a JOIN documents d ON d.id = a.document_id
            WHERE a.status = 'duplicate' AND d.backend != ?
              AND a.backend = d.backend AND a.res_key = d.res_key
              AND NOT EXISTS (SELECT 1 FROM attachments s
                              WHERE s.document_id = d.id AND s.status = 'stored')
            ORDER BY d.id, (a.message_id = d.message_id AND a.idx = d.idx) DESC, a.rowid
            """, (MANUAL,)).fetchall()
        settled: list[int] = []
        for row in rows:
            if row["doc_id"] in settled:
                continue  # the other attachments that carried it stay copies
            settled.append(row["doc_id"])
            key = (row["backend"], row["message_id"], row["idx"])
            self._db.execute(
                "UPDATE attachments SET status = 'stored' "
                "WHERE backend = ? AND message_id = ? AND idx = ?", key)
            self._db.execute(
                "UPDATE documents SET message_id = ?, idx = ? WHERE id = ?",
                (row["message_id"], row["idx"], row["doc_id"]))
        if settled:
            self._db.execute(
                "INSERT INTO audit (ts, backend, action, detail) VALUES (?,?,?,?)",
                (_now(), "", "documents.settle", _json({"documents": settled})))

    def close(self) -> None:
        self._db.close()

    # ---------------------------------------------------------------- reservations

    def upsert_reservations(self, items: Iterable[Reservation]) -> int:
        now = _now()
        count = 0
        for r in items:
            self._db.execute(
                """
                INSERT INTO reservations (backend, backend_id, airbnb_code, res_key, status,
                    arrival, departure, adults, children, infants, guest_name, guest_first_name,
                    guest_last_name, guest_country, channel, total_price, currency, created_at,
                    modified_at, raw, synced_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (backend, backend_id) DO UPDATE SET
                    airbnb_code=excluded.airbnb_code, res_key=excluded.res_key,
                    status=excluded.status, arrival=excluded.arrival,
                    departure=excluded.departure, adults=excluded.adults,
                    children=excluded.children, infants=excluded.infants,
                    guest_name=excluded.guest_name, guest_first_name=excluded.guest_first_name,
                    guest_last_name=excluded.guest_last_name,
                    guest_country=excluded.guest_country, channel=excluded.channel,
                    total_price=excluded.total_price, currency=excluded.currency,
                    created_at=excluded.created_at, modified_at=excluded.modified_at,
                    raw=excluded.raw, synced_at=excluded.synced_at
                """,
                (
                    r.backend,
                    r.backend_id,
                    r.airbnb_code,
                    r.key,
                    r.status.value,
                    r.arrival.isoformat(),
                    r.departure.isoformat(),
                    r.adults,
                    r.children,
                    r.infants,
                    r.guest_name,
                    r.guest_first_name,
                    r.guest_last_name,
                    r.guest_country,
                    r.channel,
                    str(r.total_price) if r.total_price is not None else None,
                    r.currency,
                    _iso(r.created_at),
                    _iso(r.modified_at),
                    _json(r.raw),
                    now,
                ),
            )
            count += 1
        self._db.commit()
        return count

    @staticmethod
    def _reservation(row: sqlite3.Row) -> Reservation:
        return Reservation(
            backend=row["backend"],
            backend_id=row["backend_id"],
            airbnb_code=row["airbnb_code"],
            status=row["status"],
            arrival=row["arrival"],
            departure=row["departure"],
            adults=row["adults"],
            children=row["children"],
            infants=row["infants"],
            guest_name=row["guest_name"],
            guest_first_name=row["guest_first_name"],
            guest_last_name=row["guest_last_name"],
            guest_country=row["guest_country"],
            channel=row["channel"],
            total_price=row["total_price"],
            currency=row["currency"],
            created_at=row["created_at"],
            modified_at=row["modified_at"],
            raw=json.loads(row["raw"]),
        )

    def reservations(
        self,
        *,
        start: date | None = None,
        end: date | None = None,
        by: str = "overlap",
        statuses: Iterable[ReservationStatus] | None = None,
        dedupe: bool = True,
    ) -> list[Reservation]:
        """Reservations filtered by date.

        by="arrival" / "departure": that date falls in [start, end].
        by="overlap": the stay touches [start, end].
        With dedupe, one row per `res_key` is kept (the most recently synced), so the same
        Airbnb booking seen through two backends counts once.
        """
        where: list[str] = []
        args: list[Any] = []
        if by == "overlap":
            if end is not None:
                where.append("arrival <= ?")
                args.append(end.isoformat())
            if start is not None:
                where.append("departure >= ?")
                args.append(start.isoformat())
        elif by in ("arrival", "departure"):
            if start is not None:
                where.append(f"{by} >= ?")
                args.append(start.isoformat())
            if end is not None:
                where.append(f"{by} <= ?")
                args.append(end.isoformat())
        else:
            raise ValueError(f"unknown date filter {by!r}")
        sql = "SELECT * FROM reservations"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY synced_at DESC, rowid DESC"
        rows = self._db.execute(sql, args).fetchall()
        seen: set[str] = set()
        result: list[Reservation] = []
        wanted = {ReservationStatus(s) for s in statuses} if statuses is not None else None
        for row in rows:
            if dedupe:
                if row["res_key"] in seen:
                    continue
                seen.add(row["res_key"])
            res = self._reservation(row)
            if wanted is not None and res.status not in wanted:
                continue
            result.append(res)
        result.sort(key=lambda r: (r.arrival, r.backend_id))
        return result

    def find_reservation(self, ref: str, prefer_backend: str | None = None) -> Reservation | None:
        """Look up by backend id or Airbnb confirmation code."""
        rows = self._db.execute(
            """
            SELECT * FROM reservations
            WHERE backend_id = ? OR airbnb_code = ? COLLATE NOCASE OR res_key = ?
            ORDER BY (backend = ?) DESC, synced_at DESC
            """,
            (ref, ref, ref, prefer_backend or ""),
        ).fetchall()
        return self._reservation(rows[0]) if rows else None

    # -------------------------------------------------------------------- messages

    def upsert_messages(
        self, reservation: Reservation, messages: Iterable[Message], *, attachments: bool = True
    ) -> int:
        """Store messages and register their attachments. Returns how many are new.

        With attachments=False the text is kept and each attachment is only noted as
        `skipped`: it is known to exist, and nothing is queued for download.

        `messages` is a conversation as the platform listed it just now, so the reading
        is put on record too (see `unchecked_threads`). A reply kept as it was sent is
        not a reading and goes through `add_sent`.
        """
        now = _now()
        new = 0
        messages = list(messages)
        for m in messages:
            for old_id in m.previous_ids:
                if old_id != m.id:
                    self._adopt(m.backend, old_id, m.id, recheck=m.previous_shared)
            exists = self._db.execute(
                "SELECT 1 FROM messages WHERE backend = ? AND id = ?", (m.backend, m.id)
            ).fetchone()
            new += 0 if exists else 1
            remote_read = None if m.read is None else int(m.read)
            self._db.execute(
                """
                INSERT INTO messages (backend, id, reservation_id, res_key, sent_at, sender, body,
                    remote_read, raw, synced_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (backend, id) DO UPDATE SET
                    reservation_id=excluded.reservation_id, res_key=excluded.res_key,
                    sent_at=excluded.sent_at, sender=excluded.sender, body=excluded.body,
                    remote_read=excluded.remote_read, raw=excluded.raw,
                    synced_at=excluded.synced_at
                """,
                (
                    m.backend,
                    m.id,
                    m.reservation_id,
                    reservation.key,
                    _iso(m.sent_at),
                    m.sender.value,
                    m.body,
                    remote_read,
                    _json(m.raw),
                    now,
                ),
            )
            for a in m.attachments:
                self._note_attachment(reservation.key, a, wanted=attachments, now=now)
        # Also for a conversation that holds nothing: it was read, and that is known.
        for backend in {reservation.backend, *(m.backend for m in messages)}:
            self._note_reading(backend, reservation.key, now)
        self._settle_sent(reservation.key, messages, now)
        self._db.commit()
        return new

    def add_sent(self, reservation: Reservation, message: Message) -> None:
        """Keep a reply as it was sent: the platform took it and delivers it in the
        background, so its conversation does not show it yet. A later reading of the
        conversation replaces it with the platform's own copy (see `_settle_sent`)."""
        self._db.execute(
            """
            INSERT OR IGNORE INTO messages (backend, id, reservation_id, res_key, sent_at,
                sender, body, remote_read, raw, synced_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (message.backend, message.id, message.reservation_id, reservation.key,
             _iso(message.sent_at) or _now(), message.sender.value, message.body, None,
             _json(message.raw), _now()),
        )
        self._db.commit()

    def _settle_sent(self, res_key: str, listed: list[Message], now: str) -> None:
        """What a reading of a conversation means for the replies sent from here that
        are still kept as they were sent.

        A copy that carries the reference of the reply has taken its place already (see
        `_adopt`). Otherwise a host message with the same words, not older than the reply,
        stands for it, whichever backend the reading came through. A reply that is in
        neither way in a reading made minutes after it was sent is marked as not
        confirmed, so the pages can say that it may not have reached the guest. The mark
        stays for some days and then the reply is dropped: never before it was marked,
        however late the first reading comes, or it would vanish without a word.
        """
        rows = self._db.execute(
            "SELECT backend, id, sent_at, body, raw FROM messages "
            "WHERE res_key = ? AND id LIKE ? ORDER BY sent_at, id",
            (res_key, PENDING_PREFIX + "%"),
        ).fetchall()
        if not rows:
            return
        copies = [
            m for m in listed
            if m.sender is Sender.host and not m.pending
            and not any(old.startswith(PENDING_PREFIX) for old in m.previous_ids)
        ]
        moment = datetime.fromisoformat(now)
        for row in rows:
            backend = row["backend"]
            sent = _aware(datetime.fromisoformat(row["sent_at"])) if row["sent_at"] else moment
            words = " ".join(row["body"].split())
            copy = next(
                (m for m in copies if " ".join(m.body.split()) == words
                 and (m.sent_at is None or _aware(m.sent_at) >= sent - CLOCK_SKEW)), None)
            raw = json.loads(row["raw"])
            if copy is not None:
                copies.remove(copy)
                over = True  # the platform's copy stands for it
            elif raw.get("unconfirmed"):
                # The mark has had its days, counted from the reading that set it.
                over = moment - self._marked_at(raw, sent) > PENDING_KEPT
                if not over and raw.get("unread"):
                    # Marked while the conversation could not be read (`settle_unread`).
                    # Now it was read and does not show the reply: the mark says that.
                    self._db.execute(
                        "UPDATE messages SET raw = ?, synced_at = ? "
                        "WHERE backend = ? AND id = ?",
                        (_json({k: v for k, v in raw.items() if k != "unread"}), now,
                         backend, row["id"]))
            else:
                over = False
                if moment - sent > PENDING_GRACE:
                    self._db.execute(
                        "UPDATE messages SET raw = ?, synced_at = ? "
                        "WHERE backend = ? AND id = ?",
                        (_json({**raw, "unconfirmed": True, "unconfirmed_at": now}), now,
                         backend, row["id"]))
                    self._db.execute(
                        "INSERT INTO audit (ts, backend, action, detail) VALUES (?,?,?,?)",
                        (now, backend, "message.unconfirmed",
                         _json({"reservation": res_key, "characters": len(row["body"])})))
            if over:
                self._db.execute(
                    "DELETE FROM messages WHERE backend = ? AND id = ?", (backend, row["id"]))

    @staticmethod
    def _marked_at(raw: dict[str, Any], sent: datetime) -> datetime:
        """When a kept reply was marked as not confirmed. A mark set before that time
        was written down has none: its days count from the sending, as they did then."""
        try:
            return _aware(datetime.fromisoformat(raw["unconfirmed_at"]))
        except (KeyError, TypeError, ValueError):
            return sent

    def settle_unread(self, res_key: str) -> None:
        """What a conversation that cannot be read means for the replies to it that are
        still kept as they were sent. (`_settle_sent` needs a reading that worked.)

        Nothing is known about such a reply. One that is still kept UNREAD_GRACE after
        it was sent is marked as not confirmed, so that the pages say it may not have
        reached the guest; the mark stays for PENDING_KEPT and then the reply is dropped,
        as after a reading. Without this, a reply to a conversation that the platform no
        longer hands out would stay "being delivered", and its conversation would be
        asked for at every run, for good. A reading that works later still puts the
        platform's copy in its place.
        """
        now = _now()
        moment = datetime.fromisoformat(now)
        rows = self._db.execute(
            "SELECT backend, id, sent_at, body, raw FROM messages "
            "WHERE res_key = ? AND id LIKE ? ORDER BY sent_at, id",
            (res_key, PENDING_PREFIX + "%"),
        ).fetchall()
        for row in rows:
            sent = _aware(datetime.fromisoformat(row["sent_at"])) if row["sent_at"] else moment
            raw = json.loads(row["raw"])
            if raw.get("unconfirmed"):
                if moment - self._marked_at(raw, sent) > PENDING_KEPT:
                    self._db.execute("DELETE FROM messages WHERE backend = ? AND id = ?",
                                     (row["backend"], row["id"]))
            elif moment - sent > UNREAD_GRACE:
                self._db.execute(
                    "UPDATE messages SET raw = ?, synced_at = ? WHERE backend = ? AND id = ?",
                    (_json({**raw, "unconfirmed": True, "unconfirmed_at": now, "unread": True}),
                     now, row["backend"], row["id"]))
                self._db.execute(
                    "INSERT INTO audit (ts, backend, action, detail) VALUES (?,?,?,?)",
                    (now, row["backend"], "message.unconfirmed",
                     _json({"reservation": res_key, "characters": len(row["body"]),
                            "conversation": "not read"})))
        self._db.commit()

    def kept_reply_keys(self) -> list[str]:
        """The reservations that still hold a reply kept as it was sent (see `add_sent`):
        only a reading of their conversation settles it."""
        rows = self._db.execute(
            "SELECT DISTINCT res_key FROM messages WHERE id LIKE ? ORDER BY res_key",
            (PENDING_PREFIX + "%",),
        ).fetchall()
        return [row["res_key"] for row in rows]

    def _adopt(self, backend: str, old_id: str, new_id: str, *, recheck: bool = False) -> None:
        """A message known under `old_id` is the one now called `new_id`: move what is
        stored for it, so that a changed id scheme does not show every message twice.

        With `recheck` the old id stood for several messages. A picture stored under it
        may be another message's, so its row waits for a new download, which finds the
        stored document again by its content.
        """
        old = self._db.execute(
            "SELECT local_read FROM messages WHERE backend = ? AND id = ?", (backend, old_id)
        ).fetchone()
        if old is not None:
            taken = self._db.execute(
                "SELECT 1 FROM messages WHERE backend = ? AND id = ?", (backend, new_id)
            ).fetchone()
            if taken:
                self._db.execute(
                    "UPDATE messages SET local_read = MAX(local_read, ?) "
                    "WHERE backend = ? AND id = ?", (old["local_read"], backend, new_id))
                self._db.execute(
                    "DELETE FROM messages WHERE backend = ? AND id = ?", (backend, old_id))
            else:
                self._db.execute(
                    "UPDATE messages SET id = ? WHERE backend = ? AND id = ?",
                    (new_id, backend, old_id))
        settled = ("stored", "duplicate", "purged", "dismissed")
        for row in self._db.execute(
            "SELECT idx, status FROM attachments WHERE backend = ? AND message_id = ?",
            (backend, old_id),
        ).fetchall():
            old_key = (backend, old_id, row["idx"])
            there = self._db.execute(
                "SELECT status FROM attachments WHERE backend = ? AND message_id = ? AND idx = ?",
                (backend, new_id, row["idx"]),
            ).fetchone()
            if there is not None and (there["status"] in settled or row["status"] not in settled):
                self._db.execute(
                    "DELETE FROM attachments WHERE backend = ? AND message_id = ? AND idx = ?",
                    old_key)
                continue
            if there is not None:
                self._db.execute(
                    "DELETE FROM attachments WHERE backend = ? AND message_id = ? AND idx = ?",
                    (backend, new_id, row["idx"]))
            if recheck and row["status"] in ("stored", "duplicate"):
                self._db.execute(
                    "UPDATE attachments SET status = 'pending', document_id = NULL, "
                    "attempts = 0, error = NULL "
                    "WHERE backend = ? AND message_id = ? AND idx = ?", old_key)
            self._db.execute(
                "UPDATE attachments SET message_id = ? "
                "WHERE backend = ? AND message_id = ? AND idx = ?", (new_id, *old_key))
        self._db.execute(
            "UPDATE documents SET message_id = ? WHERE backend = ? AND message_id = ?",
            (new_id, backend, old_id))

    def _note_attachment(self, res_key: str, a: Attachment, *, wanted: bool, now: str) -> None:
        key = (a.backend, a.message_id, a.index)
        row = self._db.execute(
            "SELECT status, url, attempts FROM attachments "
            "WHERE backend = ? AND message_id = ? AND idx = ?", key,
        ).fetchone()
        unwanted = not_kept(a.mime_type)
        if row is None:
            status = "ignored" if unwanted else "pending" if wanted else "skipped"
            self._db.execute(
                """
                INSERT INTO attachments (backend, message_id, idx, res_key, name, mime_type,
                    url, status, error, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                """,
                (*key, res_key, a.name, a.mime_type, a.url, status, unwanted, now),
            )
            return
        status = row["status"]
        if status not in ("pending", "missed", "skipped"):
            return  # stored, duplicate or purged: nothing left to fetch
        if unwanted:
            # Queued before it was known to be of a kind that is not kept.
            self._db.execute(
                """
                UPDATE attachments SET status = 'ignored', error = ?, mime_type = ?,
                    url = ?, res_key = ?, updated_at = ?
                WHERE backend = ? AND message_id = ? AND idx = ?
                """,
                (unwanted, a.mime_type, a.url or row["url"], res_key, now, *key),
            )
            return
        fresh_link = bool(a.url) and a.url != row["url"]
        if status == "skipped" and wanted:
            status = "pending"
        elif status == "missed" and wanted and row["attempts"] < MAX_LINK_RETRIES:
            # What could not be had before is tried again at this reading, whether or not
            # the platform issued a new link for it: a link that stays the same may have
            # been refused only once.
            status = "pending"
        if status != row["status"] or fresh_link:
            self._db.execute(
                """
                UPDATE attachments SET status = ?, url = ?, res_key = ?, updated_at = ?
                WHERE backend = ? AND message_id = ? AND idx = ?
                """,
                (status, a.url or row["url"], res_key, now, *key),
            )

    @staticmethod
    def _message(row: sqlite3.Row) -> Message:
        return Message(
            backend=row["backend"],
            id=row["id"],
            reservation_id=row["reservation_id"],
            sent_at=row["sent_at"],
            sender=row["sender"],
            body=row["body"],
            read=None if row["remote_read"] is None else bool(row["remote_read"]),
            local_read=bool(row["local_read"]),
            raw=json.loads(row["raw"]),
        )

    def thread(self, res_key: str, prefer_backend: str | None = None) -> list[Message]:
        """All messages of a reservation in time order.

        After a backend switch the same Airbnb message can exist twice; the copy from the
        preferred (active) backend wins.
        """
        rows = self._db.execute(
            "SELECT * FROM messages WHERE res_key = ? ORDER BY (backend = ?) DESC",
            (res_key, prefer_backend or ""),
        ).fetchall()
        return self._conversation(rows)

    def threads(
        self, res_keys: Iterable[str], prefer_backend: str | None = None
    ) -> dict[str, list[Message]]:
        """The conversations of several reservations, each as `thread` gives it, read
        together: one query for a list of stays, however long it is (one more for every
        further KEYS_AT_ONCE of them). Every key asked for is in the answer, with an
        empty list when nothing is stored for it."""
        keys = list(dict.fromkeys(res_keys))
        found: dict[str, list[sqlite3.Row]] = {key: [] for key in keys}
        for some in _batches(keys):
            marks = ",".join("?" for _ in some)
            for row in self._db.execute(
                f"SELECT * FROM messages WHERE res_key IN ({marks}) "
                "ORDER BY (backend = ?) DESC", (*some, prefer_backend or ""),
            ):
                found[row["res_key"]].append(row)
        return {key: self._conversation(rows) for key, rows in found.items()}

    def _conversation(self, rows: list[sqlite3.Row]) -> list[Message]:
        """The stored messages of one reservation as its conversation: without the
        second copy of a message that two backends hold, in time order. `rows` come with
        those of the preferred backend first."""
        seen: set[tuple[str, str, str]] = set()
        primary: str | None = None
        result: list[Message] = []
        for row in rows:
            m = self._message(row)
            primary = primary or m.backend
            day = m.sent_at.date().isoformat() if m.sent_at else ""
            fingerprint = (m.sender.value, " ".join(m.body.split()), day)
            if m.backend != primary and fingerprint in seen:
                continue
            seen.add(fingerprint)
            result.append(m)

        def order(m: Message) -> tuple[int, str, int, str]:
            numeric = int(m.id) if m.id.isdigit() else 0
            return (0 if m.sent_at else 1, m.sent_at.isoformat() if m.sent_at else "", numeric,
                    m.id)

        result.sort(key=order)
        return result

    def raw_messages(self, backend: str, *, res_key: str | None = None) -> list[sqlite3.Row]:
        """Stored messages of one backend as rows (res_key, id, sender, body, raw)."""
        query = "SELECT res_key, id, sender, body, raw FROM messages WHERE backend = ?"
        values: list[Any] = [backend]
        if res_key is not None:
            query += " AND res_key = ?"
            values.append(res_key)
        return self._db.execute(query, values).fetchall()

    def thread_keys(self) -> list[str]:
        rows = self._db.execute("SELECT DISTINCT res_key FROM messages").fetchall()
        return [row["res_key"] for row in rows]

    # ------------------------------------------------- readings of a conversation

    def _note_reading(self, backend: str, res_key: str, now: str) -> None:
        self._db.execute(
            "INSERT INTO thread_readings (backend, res_key, read_at) VALUES (?,?,?) "
            "ON CONFLICT (backend, res_key) DO UPDATE SET read_at = excluded.read_at, "
            "failed_at = NULL, refusals = 0, refused_with = NULL",
            (backend, res_key, now),
        )

    def note_reading(self, backend: str, res_key: str) -> None:
        """The conversation of this reservation was read from the platform by this
        version: whatever it announces is on record from now on."""
        self._note_reading(backend, res_key, _now())
        self._db.commit()

    def note_reading_failed(
        self, backend: str, res_key: str, *, refused: str | None = None
    ) -> None:
        """A conversation could not be read. One that waits to be read again stays among
        the unchecked ones, behind those that were not tried yet.

        `refused` is the platform's answer when it refused this one conversation by
        itself ("HTTP 404"): such tries are counted, and after MAX_REFUSALS of them the
        conversation is put aside (see `refused_threads`). A platform that does not
        answer says nothing about the conversation and is not counted; neither is an
        HTTP 403 as long as nothing shows that the platform gives other conversations to
        the same credentials (see `messages.FailedReadings`). Never a text of the
        platform's own: the answer is shown and logged.
        """
        self._db.execute(
            "INSERT INTO thread_readings (backend, res_key, failed_at, refusals, refused_with) "
            "VALUES (?,?,?,?,?) "
            "ON CONFLICT (backend, res_key) DO UPDATE SET failed_at = excluded.failed_at, "
            "refusals = refusals + excluded.refusals, "
            "refused_with = COALESCE(excluded.refused_with, refused_with)",
            (backend, res_key, _now(), int(refused is not None), refused),
        )
        self._db.commit()

    def read_threads(self, backend: str) -> set[str]:
        """The reservations whose conversation this version has read from this backend."""
        rows = self._db.execute(
            "SELECT res_key FROM thread_readings WHERE backend = ? AND read_at IS NOT NULL",
            (backend,),
        ).fetchall()
        return {row["res_key"] for row in rows}

    def refused_threads(self, backend: str) -> dict[str, str]:
        """The conversations put aside: never read by this version, and refused by the
        platform MAX_REFUSALS times or more. Each with the platform's last answer. Only
        those whose reservation is still known from this backend."""
        rows = self._db.execute(
            """
            SELECT t.res_key AS res_key, t.refused_with AS refused_with
            FROM thread_readings t
            WHERE t.backend = ? AND t.read_at IS NULL AND t.refusals >= ?
                AND EXISTS (SELECT 1 FROM reservations r
                            WHERE r.backend = t.backend AND r.res_key = t.res_key)
            ORDER BY t.res_key
            """,
            (backend, MAX_REFUSALS),
        ).fetchall()
        return {row["res_key"]: row["refused_with"] or "refused" for row in rows}

    def refusals(self, backend: str) -> dict[str, tuple[int, str]]:
        """Every conversation with a refusal counted against it since it was last read,
        whether or not it was ever read: how many there are, and the last answer."""
        rows = self._db.execute(
            "SELECT res_key, refusals, refused_with FROM thread_readings "
            "WHERE backend = ? AND refusals > 0 ORDER BY res_key", (backend,),
        ).fetchall()
        return {row["res_key"]: (row["refusals"], row["refused_with"] or "refused")
                for row in rows}

    def last_read_threads(self, backend: str) -> list[str]:
        """The conversations that were read from this backend and have not failed since,
        the one read last first: the ones a run can ask for to see whether the platform
        gives conversations at all. Only those whose reservation is still known from this
        backend."""
        rows = self._db.execute(
            """
            SELECT t.res_key AS res_key FROM thread_readings t
            WHERE t.backend = ? AND t.read_at IS NOT NULL AND t.failed_at IS NULL
                AND EXISTS (SELECT 1 FROM reservations r
                            WHERE r.backend = t.backend AND r.res_key = t.res_key)
            ORDER BY t.read_at DESC, t.res_key
            """,
            (backend,),
        ).fetchall()
        return [row["res_key"] for row in rows]

    def unchecked_threads(self, backend: str) -> list[str]:
        """Conversations of this backend that hold stored messages and that this version
        never read: never checked for attachments.

        An earlier version kept the conversations of older stays as text and recorded
        nothing for what they announce, so their pictures are unknown here until each is
        read once more. Only conversations whose reservation is known from this backend
        are returned: no other can be asked for. The stays that began last come first;
        conversations that could not be read at an earlier try come after all the others,
        the one tried longest ago first, so that they cannot hold the others up. One the
        platform refused MAX_REFUSALS times is left out: it is put aside
        (`refused_threads`).
        """
        rows = self._db.execute(
            """
            SELECT m.res_key AS res_key, MAX(r.arrival) AS arrival, t.failed_at AS failed_at
            FROM messages m
            JOIN reservations r ON r.backend = m.backend AND r.res_key = m.res_key
            LEFT JOIN thread_readings t ON t.backend = m.backend AND t.res_key = m.res_key
            WHERE m.backend = ? AND t.read_at IS NULL AND COALESCE(t.refusals, 0) < ?
            GROUP BY m.res_key
            ORDER BY t.failed_at IS NOT NULL, t.failed_at, arrival DESC, m.res_key
            """,
            (backend, MAX_REFUSALS),
        ).fetchall()
        return [row["res_key"] for row in rows]

    def mark_local_read(self, res_key: str) -> int:
        cur = self._db.execute(
            "UPDATE messages SET local_read = 1 WHERE res_key = ? AND local_read = 0", (res_key,)
        )
        self._db.commit()
        return cur.rowcount

    def messages_version(self) -> str:
        """Changes whenever a message is added or updated: a key for anything cached."""
        row = self._db.execute(
            "SELECT COUNT(*) AS n, COALESCE(MAX(synced_at), '') AS last FROM messages"
        ).fetchone()
        return f"{row['n']}:{row['last']}"

    # ------------------------------------------------------------ knowledge vectors

    def knowledge_vectors(self, model: str) -> dict[str, bytes]:
        """Stored text vectors of one embeddings model, by the hash of the text."""
        rows = self._db.execute(
            "SELECT text_sha, vector FROM knowledge_vectors WHERE model = ?", (model,)
        ).fetchall()
        return {row["text_sha"]: row["vector"] for row in rows}

    def knowledge_vector_count(self, model: str) -> int:
        row = self._db.execute(
            "SELECT COUNT(*) AS n FROM knowledge_vectors WHERE model = ?", (model,)
        ).fetchone()
        return int(row["n"])

    def save_knowledge_vectors(self, model: str, vectors: dict[str, bytes]) -> None:
        now = _now()
        self._db.executemany(
            "INSERT OR REPLACE INTO knowledge_vectors (text_sha, model, vector, created_at) "
            "VALUES (?,?,?,?)",
            [(sha, model, blob, now) for sha, blob in vectors.items()],
        )
        self._db.commit()

    def drop_knowledge_vectors(self, keep_model: str = "") -> int:
        """Forget vectors of every model but `keep_model` (all of them when it is empty)."""
        cur = self._db.execute("DELETE FROM knowledge_vectors WHERE model != ?", (keep_model,))
        self._db.commit()
        return cur.rowcount

    # ----------------------------------------------------- attachments and documents

    @staticmethod
    def _attachment(row: sqlite3.Row) -> AttachmentRow:
        return AttachmentRow(
            backend=row["backend"],
            message_id=row["message_id"],
            idx=row["idx"],
            res_key=row["res_key"],
            name=row["name"],
            mime_type=row["mime_type"],
            url=row["url"],
            status=row["status"],
            document_id=row["document_id"],
            error=row["error"],
            attempts=row["attempts"],
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def attachments(
        self, backend: str | None, statuses: Iterable[str], *, res_key: str | None = None
    ) -> list[AttachmentRow]:
        """Attachments in the given states, oldest change first: of one backend, or of
        every backend that was ever used when `backend` is None."""
        wanted = list(statuses)
        marks = ",".join("?" for _ in wanted)
        query = f"SELECT * FROM attachments WHERE status IN ({marks})"
        values: list[Any] = [*wanted]
        if backend is not None:
            query += " AND backend = ?"
            values.append(backend)
        if res_key is not None:
            query += " AND res_key = ?"
            values.append(res_key)
        rows = self._db.execute(query + " ORDER BY updated_at, message_id, idx", values)
        return [self._attachment(row) for row in rows.fetchall()]

    def thread_attachments(self, res_key: str) -> list[AttachmentRow]:
        """Everything the messages of one reservation announce, whatever became of it.
        A file the owner handed in is on record here too (see `link_document`), and no
        message announced it: it is left out."""
        rows = self._db.execute(
            "SELECT * FROM attachments WHERE res_key = ? AND backend != ? "
            "ORDER BY message_id, idx", (res_key, MANUAL)
        ).fetchall()
        return [self._attachment(row) for row in rows]

    def attachment_counts(self, backend: str) -> dict[str, int]:
        rows = self._db.execute(
            "SELECT status, COUNT(*) AS n FROM attachments WHERE backend = ? GROUP BY status",
            (backend,),
        ).fetchall()
        return {row["status"]: row["n"] for row in rows}

    def attachment_status(self, row: AttachmentRow) -> str | None:
        """What this attachment is recorded as right now; None when it is no longer on
        record. A run asks just before it downloads: another run may have dealt with the
        picture since the list was made."""
        found = self._db.execute(
            "SELECT status FROM attachments WHERE backend = ? AND message_id = ? AND idx = ?",
            (row.backend, row.message_id, row.idx),
        ).fetchone()
        return found["status"] if found else None

    def set_attachment_status(
        self,
        row: AttachmentRow,
        status: str,
        *,
        document_id: int | None = None,
        error: str | None = None,
        attempted: bool = False,
    ) -> None:
        """Record what became of an attachment. `attempted` counts a download try.

        A picture that is on file stays on file: when another run stored it in the
        meantime, the outcome of this run's own try (a failure, say) is not recorded.
        """
        filed = status in ("stored", "duplicate")
        self._db.execute(
            f"""
            UPDATE attachments SET status = ?, document_id = ?, error = ?, updated_at = ?,
                attempts = attempts + ?
            WHERE backend = ? AND message_id = ? AND idx = ?
                {"" if filed else "AND status NOT IN ('stored', 'duplicate')"}
            """,
            (status, document_id, error, _now(), int(attempted), row.backend, row.message_id,
             row.idx),
        )
        self._db.commit()

    def strand_attachments(self, active: str) -> int:
        """Pictures still waiting under a channel manager that is no longer the active
        one are never asked for again: record them as missed, with that reason, so that
        they are reported and can be marked as dealt with. Returns how many."""
        cur = self._db.execute(
            """
            UPDATE attachments SET status = 'missed', updated_at = ?,
                error = 'recorded while ' || backend || ' was the channel manager, '
                        || 'which is no longer asked'
            WHERE backend != ? AND status = 'pending'
            """,
            (_now(), active),
        )
        self._db.commit()
        return cur.rowcount

    def requeue_attachments(
        self, backend: str, res_key: str, statuses: Iterable[str] = ("missed", "skipped")
    ) -> int:
        """The owner asks for the pictures of one conversation: what is not stored yet is
        queued again, however often it failed before."""
        wanted = [status for status in statuses
                  if status in ("missed", "skipped", "dismissed")]
        if not wanted:
            return 0
        marks = ",".join("?" for _ in wanted)
        cur = self._db.execute(
            f"""
            UPDATE attachments SET status = 'pending', attempts = 0, updated_at = ?
            WHERE backend = ? AND res_key = ? AND status IN ({marks})
            """,
            (_now(), backend, res_key, *wanted),
        )
        self._db.commit()
        return cur.rowcount

    def attachment_keys(self, backend: str, statuses: Iterable[str]) -> list[str]:
        """The reservations that have an attachment in one of these states."""
        wanted = list(statuses)
        marks = ",".join("?" for _ in wanted)
        rows = self._db.execute(
            f"SELECT DISTINCT res_key FROM attachments WHERE backend = ? AND status IN ({marks}) "
            "ORDER BY res_key", [backend, *wanted],
        ).fetchall()
        return [row["res_key"] for row in rows]

    def dismiss_attachments(self, res_key: str, *, message_id: str | None = None) -> int:
        """The owner has dealt with what could not be downloaded (uploaded it by hand, or
        does not need it): stop reporting it. A sync does not ask for it again; asking for
        the pictures of that one conversation does."""
        query = ("UPDATE attachments SET status = 'dismissed', updated_at = ? "
                 "WHERE res_key = ? AND status = 'missed'")
        values: list[Any] = [_now(), res_key]
        if message_id is not None:
            query += " AND message_id = ?"
            values.append(message_id)
        cur = self._db.execute(query, values)
        self._db.commit()
        return cur.rowcount

    @staticmethod
    def _document(row: sqlite3.Row) -> DocumentRow:
        return DocumentRow(
            id=row["id"],
            sha256=row["sha256"],
            size=row["size"],
            ext=row["ext"],
            mime_type=row["mime_type"],
            path=row["path"],
            backend=row["backend"],
            message_id=row["message_id"],
            idx=row["idx"],
            res_key=row["res_key"],
            downloaded_at=datetime.fromisoformat(row["downloaded_at"]),
        )

    def add_document(
        self,
        *,
        sha256: str,
        size: int,
        ext: str,
        mime_type: str,
        path: str,
        attachment: AttachmentRow,
        downloaded_at: datetime | None = None,
    ) -> int:
        cur = self._db.execute(
            """
            INSERT INTO documents (sha256, size, ext, mime_type, path, backend, message_id, idx,
                res_key, downloaded_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (sha256, size, ext, mime_type, path, attachment.backend, attachment.message_id,
             attachment.idx, attachment.res_key, _iso(downloaded_at) or _now()),
        )
        self._db.commit()
        return int(cur.lastrowid or 0)

    def document_by_sha(self, sha256: str) -> DocumentRow | None:
        row = self._db.execute("SELECT * FROM documents WHERE sha256 = ?", (sha256,)).fetchone()
        return self._document(row) if row else None

    def document(self, doc_id: int) -> DocumentRow | None:
        row = self._db.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        return self._document(row) if row else None

    def document_listed_under(self, row: AttachmentRow) -> DocumentRow | None:
        """The document on file that is listed under this very attachment: same backend,
        stay, message and index. A picture that was stored and then set back to be
        looked at again (see `_adopt`) still has one."""
        found = self._db.execute(
            "SELECT * FROM documents WHERE backend = ? AND res_key = ? AND message_id = ? "
            "AND idx = ? ORDER BY id LIMIT 1",
            (row.backend, row.res_key, row.message_id, row.idx)).fetchone()
        return self._document(found) if found else None

    def claim_document(self, doc_id: int, row: AttachmentRow) -> bool:
        """A stored document that no attachment holds as its own turned out to be the
        content of this attachment: record it under this attachment's message. Returns
        whether that was done.

        After an update, a document filed under an id that stood for several messages
        is left without an attachment that claims it (see `_adopt`), and may be listed
        under another message than the one that carried it. A document that an
        attachment holds as stored is left as it is, and so is one of another backend or
        another stay. A copy of it (the same file sent for another stay, or handed in by
        the owner) is no claim: with copies only, the document would have no original
        (the state `_settle_copies` repairs).
        """
        claimed = self._db.execute(
            "SELECT 1 FROM attachments WHERE document_id = ? AND status = 'stored' LIMIT 1",
            (doc_id,)).fetchone()
        if claimed:
            return False
        cur = self._db.execute(
            "UPDATE documents SET message_id = ?, idx = ? "
            "WHERE id = ? AND backend = ? AND res_key = ?",
            (row.message_id, row.idx, doc_id, row.backend, row.res_key))
        self._db.commit()
        return cur.rowcount == 1

    def documents(self, res_key: str | None = None) -> list[DocumentRow]:
        """Every document, or those of one reservation: the ones filed under it and the
        ones one of its messages carried again (the same file sent for an earlier stay is
        stored once, under that stay)."""
        if res_key:
            rows = self._db.execute(
                """
                SELECT * FROM documents WHERE res_key = ? OR id IN (
                    SELECT document_id FROM attachments
                    WHERE res_key = ? AND document_id IS NOT NULL)
                ORDER BY downloaded_at, id
                """,
                (res_key, res_key),
            ).fetchall()
        else:
            rows = self._db.execute("SELECT * FROM documents ORDER BY downloaded_at").fetchall()
        return [self._document(row) for row in rows]

    def document_counts(self, res_keys: Iterable[str]) -> dict[str, int]:
        """How many documents each of these reservations has, counted as
        `documents(res_key)` lists them, in one query for the whole list (one more for
        every further KEYS_AT_ONCE keys). A reservation without any is in the answer
        with 0."""
        keys = list(dict.fromkeys(res_keys))
        counts = dict.fromkeys(keys, 0)
        for some in _batches(keys):
            marks = ",".join("?" for _ in some)
            for row in self._db.execute(
                f"""
                SELECT res_key, COUNT(*) AS n FROM (
                    SELECT res_key, id FROM documents WHERE res_key IN ({marks})
                    UNION
                    SELECT a.res_key, a.document_id FROM attachments a
                    JOIN documents d ON d.id = a.document_id
                    WHERE a.res_key IN ({marks})
                ) GROUP BY res_key
                """,
                (*some, *some),
            ):
                counts[row["res_key"]] = row["n"]
        return counts

    def document_keys(self, doc_id: int) -> list[str]:
        """Every reservation one of whose messages carried this document."""
        rows = self._db.execute(
            "SELECT res_key FROM documents WHERE id = ? UNION "
            "SELECT res_key FROM attachments WHERE document_id = ?", (doc_id, doc_id),
        ).fetchall()
        return [row["res_key"] for row in rows]

    def link_document(self, doc_id: int, res_key: str) -> None:
        """A file that is on file already was handed in by the owner for another stay:
        it belongs to that stay as well. Recorded the way a message that carries a stored
        file again is: as an attachment of that stay that is a duplicate of the document."""
        self._db.execute(
            """
            INSERT OR IGNORE INTO attachments (backend, message_id, idx, res_key, status,
                document_id, updated_at)
            VALUES (?,?,0,?,'duplicate',?,?)
            """,
            (MANUAL, f"upload-{doc_id}-{res_key}", res_key, doc_id, _now()),
        )
        self._db.commit()

    def delete_document(self, doc_id: int, *, requeue: bool = False) -> None:
        """Remove a document row. Its attachment rows stay as 'purged', so it is not
        fetched again; with `requeue` they wait for a new download instead (what was
        stored was not a document at all)."""
        if requeue:
            self._db.execute(
                "UPDATE attachments SET status = 'pending', document_id = NULL, attempts = 0, "
                "error = NULL, updated_at = ? WHERE document_id = ?",
                (_now(), doc_id),
            )
        else:
            self._db.execute(
                "UPDATE attachments SET status = 'purged', document_id = NULL, url = NULL, "
                "updated_at = ? WHERE document_id = ?",
                (_now(), doc_id),
            )
        self._db.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
        self._db.commit()

    # ---------------------------------------------------------------------- guests

    @staticmethod
    def _guest(row: sqlite3.Row) -> GuestRow:
        return GuestRow(
            id=row["id"],
            res_key=row["res_key"],
            position=row["position"],
            source=row["source"],
            confirmed=bool(row["confirmed"]),
            person=row["person"],
            document_sha=row["document_sha"],
            data=row["data"],
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def add_guest(
        self,
        res_key: str,
        *,
        data: str,
        source: str,
        confirmed: bool = False,
        person: str | None = None,
        document_sha: str | None = None,
    ) -> int:
        last = self._db.execute(
            "SELECT MAX(position) AS top FROM guests WHERE res_key = ?", (res_key,)
        ).fetchone()["top"]
        cur = self._db.execute(
            """
            INSERT INTO guests (res_key, position, source, confirmed, person, document_sha, data,
                updated_at)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (res_key, 0 if last is None else last + 1, source, int(confirmed), person,
             document_sha, data, _now()),
        )
        self._db.commit()
        return int(cur.lastrowid or 0)

    def update_guest(
        self, guest_id: int, *, data: str, confirmed: bool, clear_links: bool = False
    ) -> None:
        """Replace a guest's data. `clear_links` also forgets which document it came from."""
        self._db.execute(
            "UPDATE guests SET data = ?, confirmed = ?, updated_at = ? WHERE id = ?",
            (data, int(confirmed), _now(), guest_id),
        )
        if clear_links:
            self._db.execute(
                "UPDATE guests SET person = NULL, document_sha = NULL WHERE id = ?", (guest_id,)
            )
        self._db.commit()

    def guest(self, guest_id: int) -> GuestRow | None:
        row = self._db.execute("SELECT * FROM guests WHERE id = ?", (guest_id,)).fetchone()
        return self._guest(row) if row else None

    def guests(self, res_key: str | None = None) -> list[GuestRow]:
        """Guests in their order within each reservation; the first one is the lead guest."""
        if res_key:
            rows = self._db.execute(
                "SELECT * FROM guests WHERE res_key = ? ORDER BY position, id", (res_key,)
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT * FROM guests ORDER BY res_key, position, id"
            ).fetchall()
        return [self._guest(row) for row in rows]

    def guest_counts(self, res_keys: Iterable[str]) -> dict[str, int]:
        """How many guests are registered for each of these reservations, in one query
        for the whole list (one more for every further KEYS_AT_ONCE keys). A reservation
        without any is in the answer with 0."""
        keys = list(dict.fromkeys(res_keys))
        counts = dict.fromkeys(keys, 0)
        for some in _batches(keys):
            marks = ",".join("?" for _ in some)
            for row in self._db.execute(
                f"SELECT res_key, COUNT(*) AS n FROM guests WHERE res_key IN ({marks}) "
                "GROUP BY res_key", some,
            ):
                counts[row["res_key"]] = row["n"]
        return counts

    def delete_guest(self, guest_id: int) -> None:
        self._db.execute("DELETE FROM guests WHERE id = ?", (guest_id,))
        self._db.commit()

    def make_lead_guest(self, guest_id: int) -> None:
        row = self.guest(guest_id)
        if row is None:
            return
        first = self._db.execute(
            "SELECT MIN(position) AS low FROM guests WHERE res_key = ?", (row.res_key,)
        ).fetchone()["low"]
        self._db.execute("UPDATE guests SET position = ? WHERE id = ?", (first - 1, guest_id))
        self._db.commit()

    def confirm_guests(self, res_key: str) -> int:
        cur = self._db.execute(
            "UPDATE guests SET confirmed = 1, updated_at = ? WHERE res_key = ? AND confirmed = 0",
            (_now(), res_key),
        )
        self._db.commit()
        return cur.rowcount

    def document_scan(self, sha256: str, res_key: str) -> str | None:
        """How the last read of this document for the guests of this stay ended, or None
        when it was never read for it. The same file can belong to two stays (a guest
        who comes back sends it again): each has its own record."""
        row = self._db.execute(
            "SELECT status FROM document_scans WHERE sha256 = ? AND res_key = ?",
            (sha256, res_key),
        ).fetchone()
        return row["status"] if row else None

    def set_document_scan(self, sha256: str, res_key: str, status: str) -> None:
        self._db.execute(
            "INSERT INTO document_scans (sha256, res_key, status, scanned_at) VALUES (?,?,?,?) "
            "ON CONFLICT (sha256, res_key) DO UPDATE SET status = excluded.status, "
            "scanned_at = excluded.scanned_at",
            (sha256, res_key, status, _now()),
        )
        self._db.commit()

    # -------------------------------------------------------------------- invoices

    def save_invoice(self, reservation: Reservation, lines: Iterable[InvoiceLine]) -> None:
        now = _now()
        self._db.execute(
            "DELETE FROM invoice_lines WHERE backend = ? AND backend_id = ?",
            (reservation.backend, reservation.backend_id),
        )
        for idx, line in enumerate(lines):
            self._db.execute(
                "INSERT INTO invoice_lines VALUES (?,?,?,?,?,?,?,?,?)",
                (reservation.backend, reservation.backend_id, reservation.key, idx,
                 line.kind.value, line.description, str(line.amount), line.currency, now),
            )
        self._db.commit()

    def invoice(self, reservation: Reservation) -> list[InvoiceLine]:
        rows = self._db.execute(
            "SELECT * FROM invoice_lines WHERE backend = ? AND backend_id = ? ORDER BY idx",
            (reservation.backend, reservation.backend_id),
        ).fetchall()
        return [
            InvoiceLine(kind=row["kind"], description=row["description"],
                        amount=Decimal(row["amount"]), currency=row["currency"])
            for row in rows
        ]

    # ---------------------------------------------------------- cleaning statements

    def save_cleaning_statement(
        self, statement: CleaningStatement, *, replace: bool = False
    ) -> bool:
        """Store the lines of a month. True when they took the place of lines that were
        stored for it before.

        Without `replace` a month that is stored already is refused and nothing is
        written. The old lines go and the new ones come in one transaction: whatever
        fails in between, the month is left as it was.
        """
        month = statement.month
        try:
            with self._db:
                replaced = False
                if replace:
                    replaced = self._db.execute(
                        "DELETE FROM cleaning_statements WHERE month = ?", (month,)
                    ).rowcount > 0
                    self._db.execute("DELETE FROM cleaning_lines WHERE month = ?", (month,))
                self._db.execute(
                    "INSERT INTO cleaning_statements (month, currency, stated_total, source, "
                    "imported_at) VALUES (?,?,?,?,?)",
                    (month, statement.currency,
                     None if statement.stated_total is None else str(statement.stated_total),
                     statement.source, _now()),
                )
                for idx, line in enumerate(statement.lines):
                    self._db.execute(
                        "INSERT INTO cleaning_lines (month, idx, day, amount, guests, note, "
                        "parts) VALUES (?,?,?,?,?,?,?)",
                        (month, idx, line.day.isoformat(), str(line.amount), line.guests,
                         line.note, line.parts),
                    )
        except sqlite3.IntegrityError:
            raise RentalkitError(
                f"a cleaning statement of {month} is stored already") from None
        return replaced

    @staticmethod
    def _cleaning_line(row: sqlite3.Row) -> CleaningLine:
        return CleaningLine(day=row["day"], amount=Decimal(row["amount"]),
                            guests=row["guests"], note=row["note"], parts=row["parts"])

    def cleaning_statements(self) -> list[CleaningStatement]:
        """Every stored statement with its lines, the earliest month first."""
        lines: dict[str, list[CleaningLine]] = {}
        for row in self._db.execute("SELECT * FROM cleaning_lines ORDER BY month, idx"):
            lines.setdefault(row["month"], []).append(self._cleaning_line(row))
        return [
            CleaningStatement(
                month=row["month"], currency=row["currency"],
                lines=lines.get(row["month"], []),
                stated_total=None if row["stated_total"] is None
                else Decimal(row["stated_total"]),
                source=row["source"], imported_at=row["imported_at"])
            for row in self._db.execute("SELECT * FROM cleaning_statements ORDER BY month")
        ]

    def cleaning_statement(self, month: str) -> CleaningStatement | None:
        return next((found for found in self.cleaning_statements() if found.month == month),
                    None)

    def cleaning_lines(
        self, start: date | None = None, end: date | None = None
    ) -> list[CleaningLineRow]:
        """The lines of every statement whose day lies in [start, end], in day order;
        lines of one day in the order of their statements and of their place in them."""
        where: list[str] = []
        args: list[str] = []
        if start is not None:
            where.append("day >= ?")
            args.append(start.isoformat())
        if end is not None:
            where.append("day <= ?")
            args.append(end.isoformat())
        sql = "SELECT * FROM cleaning_lines"
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = self._db.execute(sql + " ORDER BY day, month, idx", args).fetchall()
        return [CleaningLineRow(month=row["month"], idx=row["idx"],
                                line=self._cleaning_line(row)) for row in rows]

    def delete_cleaning_statement(self, month: str) -> bool:
        """Remove the statement of a month with its lines. False when none was stored."""
        with self._db:
            found = self._db.execute(
                "DELETE FROM cleaning_statements WHERE month = ?", (month,)).rowcount > 0
            self._db.execute("DELETE FROM cleaning_lines WHERE month = ?", (month,))
        return found

    # --------------------------------------------------------------- price periods

    @staticmethod
    def _period(row: sqlite3.Row) -> SavedPeriod:
        return SavedPeriod(
            id=row["id"],
            name=row["name"],
            start=row["start_date"],
            end=row["end_date"],
            price=Decimal(row["price"]),
            weekend_price=Decimal(row["weekend_price"]) if row["weekend_price"] else None,
            min_stay=row["min_stay"],
            moves=row["moves"],
            origin=row["origin"],
            saved_at=datetime.fromisoformat(row["saved_at"]),
        )

    def save_periods(
        self, periods: Iterable[PricePeriod], *, origin: str, keep: Iterable[str] = ()
    ) -> list[SavedPeriod]:
        """Keep these periods, all of them or (on an error) none.

        The saved periods never share a night: they say what was last written or taken
        over for each night. So every saved period that shares nights with a new one is
        cut first: it keeps its nights outside the new one, as no piece, one or two, and
        each piece keeps its name, prices, minimum stay, `moves`, origin and time. The
        same holds among the new ones: a later one of the list cuts an earlier one.

        `keep` names what the source of the new periods does not say, `name` or `moves`
        (a file without such a column): a new period that takes the place of a saved
        one with exactly its nights keeps that one's value. So what was set on the list
        by hand is not undone by a source that is silent about it.

        Returns the new periods as they were saved (a later one may have cut them).
        """
        if origin not in PERIOD_ORIGINS:
            raise ValueError(f"origin must be one of {', '.join(PERIOD_ORIGINS)}")
        keep = set(keep)
        if not keep <= {"name", "moves"}:
            raise ValueError("keep takes name and moves")
        now = _now()
        ids: list[int] = []
        with self._db:
            for period in periods:
                name, moves = period.name, period.moves
                was = self._db.execute(
                    "SELECT name, moves FROM price_periods WHERE start_date = ? "
                    "AND end_date = ?",
                    (period.start.isoformat(), period.end.isoformat())).fetchone()
                if was is not None and "name" in keep:
                    name = was["name"]
                if was is not None and "moves" in keep:
                    moves = was["moves"]
                self._cut_periods(period.start, period.end)
                cur = self._db.execute(
                    "INSERT INTO price_periods (name, start_date, end_date, price, "
                    "weekend_price, min_stay, moves, origin, saved_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (name, period.start.isoformat(), period.end.isoformat(),
                     str(period.price),
                     str(period.weekend_price) if period.weekend_price is not None else None,
                     period.min_stay, moves, origin, now),
                )
                ids.append(int(cur.lastrowid or 0))
        return self.periods(ids=ids)

    def _cut_periods(self, first: date, last: date) -> None:
        """Take the nights first..last out of every saved period. Not committed here."""
        rows = self._db.execute(
            "SELECT * FROM price_periods WHERE start_date <= ? AND end_date >= ?",
            (last.isoformat(), first.isoformat()),
        ).fetchall()
        for row in rows:
            start, end = date.fromisoformat(row["start_date"]), date.fromisoformat(row["end_date"])
            pieces = []
            if start < first:
                pieces.append((start, first - timedelta(days=1)))
            if end > last:
                pieces.append((last + timedelta(days=1), end))
            if not pieces:
                self._db.execute("DELETE FROM price_periods WHERE id = ?", (row["id"],))
                continue
            # The row itself becomes the first piece that is left, so that one keeps the id.
            self._db.execute(
                "UPDATE price_periods SET start_date = ?, end_date = ? WHERE id = ?",
                (pieces[0][0].isoformat(), pieces[0][1].isoformat(), row["id"]))
            for piece in pieces[1:]:
                self._db.execute(
                    "INSERT INTO price_periods (name, start_date, end_date, price, "
                    "weekend_price, min_stay, moves, origin, saved_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (row["name"], piece[0].isoformat(), piece[1].isoformat(), row["price"],
                     row["weekend_price"], row["min_stay"], row["moves"], row["origin"],
                     row["saved_at"]))

    def periods(
        self,
        *,
        first: date | None = None,
        last: date | None = None,
        name: str | None = None,
        year: int | None = None,
        ids: Iterable[int] | None = None,
    ) -> list[SavedPeriod]:
        """The saved periods, by first night. All of them, or only those that have a
        night in `first`..`last` (either end may be left open), that carry `name`
        (compared without regard to case and surrounding blanks; "" = the ones without
        a name), whose first night lies in `year`, or that have one of `ids`. What is
        given holds together."""
        sql = "SELECT * FROM price_periods WHERE 1 = 1"
        params: list[Any] = []
        if first is not None:
            sql += " AND end_date >= ?"
            params.append(first.isoformat())
        if last is not None:
            sql += " AND start_date <= ?"
            params.append(last.isoformat())
        rows = self._db.execute(sql + " ORDER BY start_date, id", params).fetchall()
        found = [self._period(row) for row in rows]
        if name is not None:
            found = [p for p in found if name_key(p.name) == name_key(name)]
        if year is not None:
            found = [p for p in found if p.year == year]
        if ids is not None:
            wanted = set(ids)
            found = [p for p in found if p.id in wanted]
        return found

    def set_periods(
        self, ids: Iterable[int], *, name: str | None = None, moves: str | None = None
    ) -> int:
        """Give the periods with these ids another name (stored without the blanks around
        it), another way to move to the next year, or both. Returns how many there
        were."""
        if moves is not None and moves not in MOVES:
            raise ValueError(f"moves must be one of {', '.join(MOVES)}")
        changed = 0
        with self._db:
            for period_id in set(ids):
                found = self._db.execute(
                    "UPDATE price_periods SET name = COALESCE(?, name), "
                    "moves = COALESCE(?, moves) WHERE id = ?",
                    (name.strip() if name is not None else None, moves, period_id))
                changed += found.rowcount
        return changed

    def delete_periods(self, ids: Iterable[int]) -> int:
        """Take the periods with these ids off the list. Returns how many there were.
        Nothing but the list changes: no platform is touched from here."""
        deleted = 0
        with self._db:
            for period_id in set(ids):
                deleted += self._db.execute(
                    "DELETE FROM price_periods WHERE id = ?", (period_id,)).rowcount
        return deleted

    # --------------------------------------------------------------- price history

    def record_prices(
        self,
        backend: str,
        nights: Iterable[tuple[date, Decimal | None, int | None]],
        *,
        source: str,
        audit_id: int | None = None,
        at: str | None = None,
    ) -> int:
        """Keep what these nights cost, where it is not what the history last says.

        `nights`: a night, its price and its minimum stay. A night without a price is
        left out. A row is added for a night the history does not know, and for one
        whose price differs from its newest row, or whose minimum stay does; a minimum
        stay of None says nothing, so it alone adds no row. Nothing is ever changed or
        taken away: the earlier rows are the earlier versions. Returns how many rows
        were added. `at` is the moment the rows are dated (now when left out).
        """
        given = {day: (price, min_stay) for day, price, min_stay in nights
                 if price is not None}
        if not given:
            return 0
        known: dict[str, tuple[Decimal, int | None]] = {}
        for row in self._db.execute(
            "SELECT night, price, min_stay FROM price_history "
            "WHERE backend = ? AND night BETWEEN ? AND ? ORDER BY id",
            (backend, min(given).isoformat(), max(given).isoformat()),
        ):
            known[row["night"]] = (Decimal(row["price"]), row["min_stay"])
        stamp = at or _now()
        rows = []
        for day in sorted(given):
            price, min_stay = given[day]
            last = known.get(day.isoformat())
            if last is not None and last[0] == price and min_stay in (None, last[1]):
                continue
            rows.append((backend, day.isoformat(), str(price), min_stay, stamp, source,
                         audit_id))
        self._db.executemany(
            "INSERT INTO price_history (backend, night, price, min_stay, seen_at, source, "
            "audit_id) VALUES (?,?,?,?,?,?,?)", rows)
        self._db.commit()
        return len(rows)

    def price_history(
        self, backend: str, *, first: date | None = None, last: date | None = None
    ) -> list[PriceVersion]:
        """Every version of the prices of a backend, by night and then oldest first. All
        nights, or only those in `first`..`last` (either end may be left open)."""
        sql = "SELECT * FROM price_history WHERE backend = ?"
        params: list[Any] = [backend]
        if first is not None:
            sql += " AND night >= ?"
            params.append(first.isoformat())
        if last is not None:
            sql += " AND night <= ?"
            params.append(last.isoformat())
        return [
            PriceVersion(
                id=row["id"], backend=row["backend"], night=row["night"],
                price=Decimal(row["price"]), min_stay=row["min_stay"],
                seen_at=_aware(datetime.fromisoformat(row["seen_at"])),
                source=row["source"], audit_id=row["audit_id"])
            for row in self._db.execute(sql + " ORDER BY night, id", params)
        ]

    # ------------------------------------------------------------------ audit, meta

    def audit(self, backend: str, action: str, detail: dict[str, Any]) -> int:
        cur = self._db.execute(
            "INSERT INTO audit (ts, backend, action, detail) VALUES (?,?,?,?)",
            (_now(), backend, action, _json(detail)),
        )
        self._db.commit()
        return int(cur.lastrowid or 0)

    def audit_actions(self, action: str, limit: int | None = 1000) -> list[dict[str, Any]]:
        """The newest records of one action, newest first. `limit=None` gives all of them."""
        rows = self._db.execute(
            "SELECT * FROM audit WHERE action = ? ORDER BY id DESC LIMIT ?",
            (action, -1 if limit is None else limit),  # SQLite: below zero is "no limit"
        ).fetchall()
        return [
            {"id": row["id"], "ts": row["ts"], "backend": row["backend"],
             "action": row["action"], "detail": json.loads(row["detail"])}
            for row in rows
        ]

    def audit_log(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [
            {"id": row["id"], "ts": row["ts"], "backend": row["backend"],
             "action": row["action"], "detail": json.loads(row["detail"])}
            for row in rows
        ]

    def set_meta(self, key: str, value: str, backend: str = "") -> None:
        self._db.execute(
            "INSERT INTO meta (backend, key, value) VALUES (?,?,?) "
            "ON CONFLICT (backend, key) DO UPDATE SET value = excluded.value",
            (backend, key, value),
        )
        self._db.commit()

    def get_meta(self, key: str, backend: str = "") -> str | None:
        row = self._db.execute(
            "SELECT value FROM meta WHERE backend = ? AND key = ?", (backend, key)
        ).fetchone()
        return row["value"] if row else None
