"""F2: sync threads, inbox, templates, send, mark read."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from jinja2 import FileSystemLoader, StrictUndefined, TemplateError, TemplateNotFound
from jinja2.sandbox import SandboxedEnvironment

from ..backends.base import RentalBackend, require
from ..errors import AuthError, BackendError, RateLimitError, RentalkitError
from ..models import Attachment, Message, Reservation, ReservationStatus, Sender
from ..store import Store

log = logging.getLogger("rentalkit.messages")

PACKAGE_TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
TEMPLATE_SUFFIX = ".txt.j2"
THREAD_STATUSES = (
    ReservationStatus.confirmed,
    ReservationStatus.request,
    ReservationStatus.cancelled,
)
# How a suggested reply marks what the owner still has to fill in. A message that
# contains it is never sent.
DRAFT_MARK = "[TO CHECK"


@dataclass
class MessageSync:
    threads: int = 0
    new_messages: int = 0
    failed: list[str] = field(default_factory=list)  # reservation ids, never names
    # Attachments seen in this run, with any inline content still in memory.
    fresh_attachments: dict[tuple[str, int], Attachment] = field(default_factory=dict)


def sync_thread(backend: RentalBackend, store: Store, reservation: Reservation) -> list[Message]:
    messages = backend.list_messages(reservation.backend_id)
    store.upsert_messages(reservation, messages)
    return messages


def sync_messages(
    backend: RentalBackend, store: Store, *, today: date, days: int = 60,
    back_days: int | None = None,
) -> MessageSync:
    """Pull the threads of bookings whose arrival is within `days` of today, either way.

    `back_days` reaches further into the past than `days` (a year of history, say)
    without also reaching that far ahead. Of the stays reached only that way the text is
    kept and nothing else: their attachments are not queued for download.
    """
    require(backend, "read_messages", "reading messages")
    start = today - timedelta(days=back_days if back_days is not None else days)
    end = today + timedelta(days=days)
    store.upsert_reservations(backend.list_reservations(start, end))
    targets = [
        r
        for r in store.reservations(start=start, end=end, by="arrival", statuses=THREAD_STATUSES,
                                    dedupe=False)
        if r.backend == backend.name
    ]
    result = MessageSync()
    for reservation in targets:
        try:
            messages = backend.list_messages(reservation.backend_id)
        except (AuthError, RateLimitError):
            raise
        except BackendError as exc:
            log.warning("message sync failed for reservation %s: %s", reservation.backend_id,
                        type(exc).__name__)
            result.failed.append(reservation.backend_id)
            continue
        result.threads += 1
        recent = reservation.arrival >= today - timedelta(days=days)
        result.new_messages += store.upsert_messages(reservation, messages, attachments=recent)
        for message in messages if recent else []:
            for attachment in message.attachments:
                result.fresh_attachments[(attachment.message_id, attachment.index)] = attachment
    return result


# -------------------------------------------------------------------------- inbox


def unread_count(thread: list[Message]) -> int:
    """Guest messages not read yet.

    Where the platform exposes a read flag it is used. Where it does not, a guest message
    counts as unread when it is newer than the last host message and has not been marked
    read locally.
    """
    host_times = [m.sent_at for m in thread if m.sender is Sender.host and m.sent_at]
    last_host = max(host_times) if host_times else None
    count = 0
    for m in thread:
        if m.sender is not Sender.guest or m.local_read or m.read is True:
            continue
        if m.read is None and last_host and m.sent_at and m.sent_at <= last_host:
            continue
        count += 1
    return count


@dataclass
class ThreadSummary:
    res_key: str
    reservation: Reservation | None
    last: Message
    count: int
    unread: int

    @property
    def preview(self) -> str:
        text = " ".join(self.last.body.split())
        return text if len(text) <= 70 else text[:67] + "..."


def inbox(store: Store, backend_name: str, *, unread_only: bool = False) -> list[ThreadSummary]:
    summaries: list[ThreadSummary] = []
    for key in store.thread_keys():
        thread = store.thread(key, backend_name)
        if not thread:
            continue
        unread = unread_count(thread)
        if unread_only and not unread:
            continue
        summaries.append(
            ThreadSummary(
                res_key=key,
                reservation=store.find_reservation(key, backend_name),
                last=thread[-1],
                count=len(thread),
                unread=unread,
            )
        )
    summaries.sort(key=lambda s: (s.last.sent_at is not None, s.last.sent_at), reverse=True)
    return summaries


# ---------------------------------------------------------------------- templates


def template_dirs(user_dir: Path | None) -> list[Path]:
    """User templates first, so they override the ones shipped with the package."""
    dirs = [user_dir] if user_dir and user_dir.is_dir() else []
    return [*dirs, PACKAGE_TEMPLATES]


def list_templates(dirs: list[Path]) -> list[str]:
    names = {
        path.name[: -len(TEMPLATE_SUFFIX)]
        for directory in dirs
        for path in directory.glob(f"*{TEMPLATE_SUFFIX}")
    }
    return sorted(names)


def template_context(reservation: Reservation) -> dict[str, Any]:
    return {
        "guest_first_name": reservation.first_name,
        "guest_name": reservation.guest_name,
        "arrival": reservation.arrival,
        "departure": reservation.departure,
        "nights": reservation.nights,
        "guests": reservation.guests,
        "adults": reservation.adults,
        "children": reservation.children,
        "code": reservation.airbnb_code or reservation.backend_id,
    }


def render_template(
    name: str, reservation: Reservation, dirs: list[Path], extra: dict[str, Any] | None = None
) -> str:
    """Render a plain-text message. Unknown variables are an error, not an empty string."""
    env = SandboxedEnvironment(
        loader=FileSystemLoader([str(d) for d in dirs]),
        undefined=StrictUndefined,
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["datefmt"] = lambda value, fmt="%d/%m/%Y": value.strftime(fmt)
    try:
        template = env.get_template(name + TEMPLATE_SUFFIX)
    except TemplateNotFound as exc:
        available = ", ".join(list_templates(dirs)) or "none"
        raise RentalkitError(f"no template named {name!r} (available: {available})") from exc
    try:
        return template.render(**template_context(reservation), **(extra or {})).strip()
    except TemplateError as exc:
        raise RentalkitError(f"template {name!r} failed: {exc}") from exc


# ------------------------------------------------------------------ send and read


def send_message(
    backend: RentalBackend, store: Store, reservation: Reservation, body: str, *, deliver: bool
) -> bool:
    """Deliver only when `deliver` is set. Returns whether the message was sent."""
    require(backend, "send_messages", "sending messages")
    body = body.strip()
    if not body:
        raise RentalkitError("the message is empty")
    if DRAFT_MARK in body:
        raise RentalkitError(
            f"the message still holds a {DRAFT_MARK}: ...] note from a suggested reply: "
            "replace it before sending"
        )
    if not deliver:
        return False
    if reservation.backend != backend.name:
        raise RentalkitError(
            f"reservation {reservation.key} was last synced from {reservation.backend}; "
            f"run `rentalkit reservations sync` with {backend.name} before sending"
        )
    backend.send_message(reservation.backend_id, body)
    store.audit(backend.name, "message.send",
                {"reservation": reservation.key, "characters": len(body)})
    try:
        sync_thread(backend, store, reservation)
    except BackendError:
        log.warning("thread refresh after send failed for reservation %s", reservation.backend_id)
    return True


def mark_read(backend: RentalBackend, store: Store, reservation: Reservation) -> str:
    """Mark a thread read. Returns 'remote' or 'local' to say where the state lives."""
    where = "local"
    if backend.capabilities().mark_read and reservation.backend == backend.name:
        thread = store.thread(reservation.key, backend.name)
        ids = [
            m.id for m in thread
            if m.backend == backend.name and m.sender is Sender.guest and m.read is False
        ]
        if ids:
            backend.mark_read(ids)
        where = "remote"
    store.mark_local_read(reservation.key)
    return where
