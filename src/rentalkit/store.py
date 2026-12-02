"""SQLite cache and audit log.

Every table carries a `backend` column. `res_key` is the Airbnb confirmation code when
there is one, so data survives a backend switch. Document *contents* are never stored
here; only their hash, size and encrypted path.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .models import Attachment, InvoiceLine, Message, Reservation, ReservationStatus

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
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat(timespec="seconds") if value else None


def _json(value: Any) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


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


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            parent = Path(self.path).parent
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not Path(self.path).exists():
                # Create with owner-only permissions before SQLite touches it.
                os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._db.commit()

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

    def upsert_messages(self, reservation: Reservation, messages: Iterable[Message]) -> int:
        """Store messages and register their attachments. Returns how many are new."""
        now = _now()
        new = 0
        for m in messages:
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
                self._db.execute(
                    """
                    INSERT OR IGNORE INTO attachments
                        (backend, message_id, idx, res_key, name, mime_type, url, updated_at)
                    VALUES (?,?,?,?,?,?,?,?)
                    """,
                    (a.backend, a.message_id, a.index, reservation.key, a.name, a.mime_type,
                     a.url, now),
                )
                if a.url:
                    # A fresh link may replace an expired one for items not yet stored.
                    self._db.execute(
                        """
                        UPDATE attachments SET url = ?, updated_at = ?
                        WHERE backend = ? AND message_id = ? AND idx = ?
                          AND status IN ('pending', 'missed')
                        """,
                        (a.url, now, a.backend, a.message_id, a.index),
                    )
        self._db.commit()
        return new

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

    def thread_keys(self) -> list[str]:
        rows = self._db.execute("SELECT DISTINCT res_key FROM messages").fetchall()
        return [row["res_key"] for row in rows]

    def mark_local_read(self, res_key: str) -> int:
        cur = self._db.execute(
            "UPDATE messages SET local_read = 1 WHERE res_key = ? AND local_read = 0", (res_key,)
        )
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
        )

    def attachments(self, backend: str, statuses: Iterable[str]) -> list[AttachmentRow]:
        wanted = list(statuses)
        marks = ",".join("?" for _ in wanted)
        rows = self._db.execute(
            f"SELECT * FROM attachments WHERE backend = ? AND status IN ({marks}) "
            "ORDER BY updated_at, message_id, idx",
            [backend, *wanted],
        ).fetchall()
        return [self._attachment(row) for row in rows]

    def set_attachment_status(
        self,
        row: AttachmentRow,
        status: str,
        *,
        document_id: int | None = None,
        error: str | None = None,
    ) -> None:
        self._db.execute(
            """
            UPDATE attachments SET status = ?, document_id = ?, error = ?, updated_at = ?
            WHERE backend = ? AND message_id = ? AND idx = ?
            """,
            (status, document_id, error, _now(), row.backend, row.message_id, row.idx),
        )
        self._db.commit()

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

    def documents(self, res_key: str | None = None) -> list[DocumentRow]:
        if res_key:
            rows = self._db.execute(
                "SELECT * FROM documents WHERE res_key = ? ORDER BY downloaded_at", (res_key,)
            ).fetchall()
        else:
            rows = self._db.execute("SELECT * FROM documents ORDER BY downloaded_at").fetchall()
        return [self._document(row) for row in rows]

    def delete_document(self, doc_id: int) -> None:
        """Remove a document row; its attachment rows stay as 'purged' so it is not re-fetched."""
        self._db.execute(
            "UPDATE attachments SET status = 'purged', document_id = NULL, url = NULL, "
            "updated_at = ? WHERE document_id = ?",
            (_now(), doc_id),
        )
        self._db.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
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

    # ------------------------------------------------------------------ audit, meta

    def audit(self, backend: str, action: str, detail: dict[str, Any]) -> int:
        cur = self._db.execute(
            "INSERT INTO audit (ts, backend, action, detail) VALUES (?,?,?,?)",
            (_now(), backend, action, _json(detail)),
        )
        self._db.commit()
        return int(cur.lastrowid or 0)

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
