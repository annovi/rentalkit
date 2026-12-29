"""The stays as a calendar that another program reads: a thermostat that warms the house
before guests arrive and lets it cool while it stands empty, say.

The calendar (iCalendar, RFC 5545) holds the confirmed stays from a week back to a year
ahead. Each runs from the check-in hour of its arrival day to the check-out hour of its
departure day, at the property (`[feed]` in the config), and says of the stay only how
many guests it has: no name, no booking code, no price. A request, a cancelled stay and
a blocked night are not in it.

It is read at an address with a key of its own (`rentalkit web feed`), without the login
of the web interface, so that a program can fetch it. Whoever has the address can read
when the house is let and to how many: keep it like a password. Without a key the
calendar is off.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets as pysecrets
from datetime import UTC, date, datetime, time, timedelta

from ..config import Config
from ..models import Reservation, ReservationStatus
from ..secrets import SecretStore
from ..store import Store

FEED_KEY = "web.feed_key"
PATH = "/feed/stays.ics"
DAYS_BACK = 7
DAYS_AHEAD = 400
LINE_OCTETS = 75  # RFC 5545: longer lines are folded


def key(secrets: SecretStore) -> str | None:
    """The key of the address, or None while the calendar is off."""
    return secrets.get(FEED_KEY) or None


def new_key(secrets: SecretStore) -> str:
    """A new key: the address with the old one stops working."""
    value = pysecrets.token_urlsafe(32)
    secrets.set(FEED_KEY, value)
    return value


def turn_off(secrets: SecretStore) -> None:
    secrets.delete(FEED_KEY)


def opens(secrets: SecretStore, given: str) -> bool:
    """Whether `given` is the key of the address. Off, nothing opens it."""
    expected = key(secrets)
    if not expected or not given:
        return False
    return hmac.compare_digest(given.encode(), expected.encode())


def address(value: str) -> str:
    """The path of the calendar with its key, to put after the address of the web
    interface."""
    return f"{PATH}?key={value}"


def stays(store: Store, today: date) -> list[Reservation]:
    """The confirmed stays the calendar holds, the earliest first."""
    found = store.reservations(start=today - timedelta(days=DAYS_BACK),
                               end=today + timedelta(days=DAYS_AHEAD), by="overlap",
                               statuses=(ReservationStatus.confirmed,))
    return sorted((stay for stay in found if stay.departure > stay.arrival),
                  key=lambda stay: (stay.arrival, stay.key))


def summary(stay: Reservation) -> str:
    """What an event says of its stay: only the number of guests (infants not counted)."""
    if stay.guests <= 0:
        return "Booked"
    return f"Booked · {stay.guests} guest" + ("" if stay.guests == 1 else "s")


def calendar(store: Store, config: Config, now: datetime) -> str:
    """The calendar as the text of an .ics file."""
    today = now.astimezone(config.tz).date()
    stamp = _utc(now)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//rentalkit//stays//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Stays",
        f"X-WR-TIMEZONE:{config.property_timezone}",
    ]
    for stay in stays(store, today):
        lines += [
            "BEGIN:VEVENT",
            f"UID:{_uid(stay)}",
            f"DTSTAMP:{stamp}",
            f"DTSTART:{_utc(_at(stay.arrival, config.feed.check_in, config))}",
            f"DTEND:{_utc(_at(stay.departure, config.feed.check_out, config))}",
            f"SUMMARY:{_text(summary(stay))}",
            "TRANSP:OPAQUE",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "".join(_fold(line) + "\r\n" for line in lines)


def _at(day: date, hour: time, config: Config) -> datetime:
    return datetime.combine(day, hour, tzinfo=config.tz)


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _uid(stay: Reservation) -> str:
    """The same for a stay from one reading to the next, and nothing of its code."""
    return hashlib.sha256(f"rentalkit-stay:{stay.key}".encode()).hexdigest()[:24] + "@rentalkit"


def _text(value: str) -> str:
    return (value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\n", "\\n"))


def _fold(line: str) -> str:
    """A line of more than 75 octets as RFC 5545 folds it: the rest on lines that begin
    with a space, never inside a character."""
    if len(line.encode()) <= LINE_OCTETS:
        return line
    parts: list[str] = []
    current = ""
    for char in line:
        room = LINE_OCTETS - (1 if parts else 0)
        if len((current + char).encode()) > room:
            parts.append(current)
            current = char
        else:
            current += char
    parts.append(current)
    return "\r\n ".join(parts)
