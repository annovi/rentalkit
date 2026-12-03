"""API verification spikes S1..S5 (see README). Throwaway code, not part of the package.

    uv run python spikes/spike.py s1 --reservation <backend id or Airbnb code>
    uv run python spikes/spike.py s2 --reservation <...>
    uv run python spikes/spike.py s3 --reservation <...>
    uv run python spikes/spike.py s4                 # read-only calendar check
    uv run python spikes/spike.py s4 --write-test    # one-date round trip, asks first
    uv run python spikes/spike.py s5                 # rate-limit headers per call

It uses the active backend from the config and the credentials stored by
`rentalkit auth setup`. Raw responses go to spikes/<backend>/out/ (git-ignored, mode
0600). Long strings (base64 attachments) are cut so that no ID photo is written to disk
unencrypted. Everything is read-only except `s4 --write-test`.

The write test changes the price of one date by 1 and writes the old price back. On a
platform that applies a write in the background it reads the date again for as long as
`rentalkit prices push --apply` would, and says how long the write took to show.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from rentalkit.backends.factory import build_backend
from rentalkit.config import load_config
from rentalkit.models import Attachment, CalendarDay, PriceRange
from rentalkit.secrets import default_secrets
from rentalkit.services.prices import settle_pauses
from rentalkit.store import Store

HERE = Path(__file__).resolve().parent
ATTACHMENT_HINTS = ("attach", "image", "photo", "file", "url", "media", "document")
MAX_STRING = 400


def shorten(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: shorten(v) for k, v in value.items()}
    if isinstance(value, list):
        return [shorten(v) for v in value]
    if isinstance(value, str) and len(value) > MAX_STRING:
        return f"<{len(value)} characters, starts {value[:24]!r}>"
    return value


def dump(backend: str, name: str, data: Any) -> Path:
    folder = HERE / backend / "out"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / f"{name}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(shorten(data), handle, indent=2, ensure_ascii=False, default=str)
    return path


def find_keys(data: Any, hints: tuple[str, ...], path: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            here = f"{path}.{key}" if path else key
            if any(h in key.lower() for h in hints) and value not in (None, "", [], {}):
                kind = type(value).__name__
                size = f", {len(value)} long" if isinstance(value, str | list) else ""
                found.append(f"{here} ({kind}{size})")
            found += find_keys(value, hints, here)
    elif isinstance(data, list):
        for item in data[:50]:
            found += find_keys(item, hints, path + "[]")
    return sorted(set(found))


def raw(backend: Any, what: str, rid: str = "", **extra: Any) -> Any:
    """The raw platform JSON for one question, per backend."""
    name = backend.name
    if name == "beds24":
        every = ["confirmed", "request", "new", "cancelled", "black", "inquiry"]
        calls = {
            "booking": ("/bookings", {"id": rid, "status": every, "includeInvoiceItems": True,
                                      "includeInfoItems": True, "includeGuests": True}),
            "messages": ("/bookings/messages", {"bookingId": rid, "maxAge": 365}),
            "invoice": ("/bookings/invoices", {"bookingId": rid}),
            "calendar": ("/inventory/rooms/calendar", {
                "roomId": backend._room_id(), "startDate": extra.get("start"),
                "endDate": extra.get("end"), "includePrices": True, "includeMinStay": True,
                "includeNumAvail": True, "includeOverride": True}),
            "units": ("/properties", {"includeAllRooms": True}),
            "auth": ("/authentication/details", {}),
        }
        path, params = calls[what]
        return backend._call("GET", path, params=params)
    if name == "hospitable":
        calls = {
            "booking": (f"/reservations/{rid}", {"include": "guest,financials,properties"}),
            "messages": (f"/reservations/{rid}/messages", {}),
            "invoice": (f"/reservations/{rid}", {"include": "financials"}),
            "calendar": (f"/properties/{backend._property()}/calendar",
                         {"start_date": extra.get("start"), "end_date": extra.get("end")}),
            "units": ("/properties", {}),
            "auth": ("/properties", {"per_page": 1}),
        }
        path, params = calls[what]
        return backend.client.call("GET", path, params=params)
    if name == "hostex":
        if what == "calendar":
            # A reading that Hostex takes as POST; the body carries its filters.
            return backend.client.call("POST", "/listings/calendar", json={
                "start_date": extra.get("start"), "end_date": extra.get("end"),
                "listings": [{"channel_type": backend._cfg.channel,
                              "listing_id": backend._listing()}]})
        if what == "messages":
            conversation = backend._conversation(rid)
            if conversation is None:
                raise SystemExit(f"hostex names no conversation for {rid}")
            return backend.client.call("GET", f"/conversations/{conversation}")
        one = ("/reservations", {"reservation_code": rid})
        calls = {"booking": one, "invoice": one, "units": ("/properties", {}),
                 "auth": ("/properties", {"limit": 1})}
        path, params = calls[what]
        return backend.client.call("GET", path, params=params)
    if name == "smoobu":
        calls = {
            "booking": (f"/api/reservations/{rid}", []),
            "messages": (f"/api/reservations/{rid}/messages", [("page", 1)]),
            "invoice": (f"/api/reservations/{rid}/price-elements", []),
            "calendar": ("/api/rates", [("start_date", extra.get("start")),
                                        ("end_date", extra.get("end")),
                                        ("apartments[]", backend._apartment())]),
            "units": ("/api/apartments", []),
            "auth": ("/api/me", []),
        }
        path, query = calls[what]
        return backend._call("GET", path, query=query or None)
    raise SystemExit(f"no spike calls defined for {name}")


def limits(backend: Any) -> str:
    wanted = ("limit", "cost", "remaining", "retry", "reset")
    seen = {k: v for k, v in backend.client.last_headers.items()
            if any(w in k.lower() for w in wanted)}
    return json.dumps(seen) if seen else "(no rate-limit headers in the response)"


def resolve(ctx: dict[str, Any], ref: str | None) -> str:
    if not ref:
        raise SystemExit("this spike needs --reservation <backend id or Airbnb code>")
    found = ctx["store"].find_reservation(ref, ctx["backend"].name)
    return found.backend_id if found else ref


def s1(ctx: dict[str, Any], args: argparse.Namespace) -> None:
    backend = ctx["backend"]
    rid = resolve(ctx, args.reservation)
    data = raw(backend, "messages", rid)
    print("raw thread saved to", dump(backend.name, "s1_messages", data))
    print("attachment-like fields:", *(find_keys(data, ATTACHMENT_HINTS) or ["NONE FOUND"]),
          sep="\n  ")
    print("rate limit:", limits(backend))
    mapped = backend.list_messages(rid)
    attachments = [a for m in mapped for a in m.attachments]
    print(f"adapter sees {len(mapped)} message(s), {len(attachments)} attachment(s)")
    for a in attachments:
        where = "inline content" if a.inline_data else (a.url and "url") or "listed, no content"
        try:
            size = len(backend.fetch_attachment(Attachment(**a.model_dump(),
                                                           inline_data=a.inline_data)))
            print(f"  message {a.message_id}: {where}, download OK, {size} bytes")
        except Exception as exc:  # noqa: BLE001 - a spike reports whatever happens
            print(f"  message {a.message_id}: {where}, download FAILED: {type(exc).__name__}: "
                  f"{exc}")
    print("Still to check by hand: run again after more than an hour to see whether old "
          "attachments are still returned, and try a thread older than the connection.")


def s2(ctx: dict[str, Any], args: argparse.Namespace) -> None:
    backend = ctx["backend"]
    rid = resolve(ctx, args.reservation)
    data = raw(backend, "booking", rid)
    print("raw booking saved to", dump(backend.name, "s2_booking", data))
    hints = ("arriv", "depart", "check", "adult", "child", "infant", "status", "countr", "code",
             "reference", "price", "total", "guest")
    print("fields to map:", *find_keys(data, hints), sep="\n  ")
    print("rate limit:", limits(backend))


def s3(ctx: dict[str, Any], args: argparse.Namespace) -> None:
    backend = ctx["backend"]
    rid = resolve(ctx, args.reservation)
    data = raw(backend, "invoice", rid)
    print("raw financial data saved to", dump(backend.name, "s3_invoice", data))
    for line in backend.get_invoice(rid):
        print(f"  {line.kind.value:14} {line.amount:>10} {line.currency}  {line.description}")
    print("rate limit:", limits(backend))


def s4(ctx: dict[str, Any], args: argparse.Namespace) -> None:
    backend, config = ctx["backend"], ctx["config"]
    today = config.today()
    data = raw(backend, "calendar", start=today.isoformat(),
               end=(today + timedelta(days=30)).isoformat())
    print("raw calendar saved to", dump(backend.name, "s4_calendar", data))
    days = backend.get_calendar(today, today + timedelta(days=30))
    print(f"adapter sees {len(days)} day(s); first: {days[0] if days else None}")
    print("rate limit:", limits(backend))
    if not args.write_test:
        print("read-only run. Add --write-test for the one-date round trip (asks first).")
        return
    target = today + timedelta(days=345)
    (before,) = backend.get_calendar(target, target) or [None]
    if before is None or before.price is None:
        raise SystemExit(f"no price on {target}; set one in the platform first")
    test_price = before.price + Decimal("1")
    print(f"WRITE TEST on {backend.name}: {target} price {before.price} -> {test_price}, "
          "then back.")
    if input("Type 'write' to go ahead: ").strip() != "write":
        raise SystemExit("cancelled, nothing written")
    caps = backend.capabilities()
    min_stay = before.min_stay if caps.set_min_stay else None
    settle = caps.write_settle_seconds
    sleep = ctx.get("sleep", time.sleep)
    look = (f"look at the date again in a few minutes (`rentalkit prices show --from {target} "
            f"--to {target}`), and set {before.price} by hand only if it then shows "
            "something else.")
    if settle:
        print(f"{backend.name} applies a write in the background: the check after each of "
              f"the two writes can take up to {settle} s.")
    unseen = False  # the test price was written and never showed
    try:
        backend.set_prices([PriceRange(start=target, end=target, price=test_price,
                                       min_stay=min_stay)])
        after, waited = read_until(backend, target, test_price, sleep)
        unseen = bool(settle) and after.price != test_price
        if unseen:
            print(f"not visible yet after {waited:g} s: the calendar shows price "
                  f"{after.price}, the write asked for {test_price}. {backend.name} took "
                  "the write; it may still apply it.")
        else:
            print(f"read back{took(waited)}: price {after.price} (expected {test_price}), "
                  f"min stay {after.min_stay}")
    finally:
        backend.set_prices([PriceRange(start=target, end=target, price=before.price,
                                       min_stay=min_stay)])
        if unseen:
            # The date shows the original price whether or not it was written back.
            print(f"the original price was written back. The test price never showed, so "
                  f"a reading of {before.price} does not prove it: {look}")
        else:
            restored, waited = read_until(backend, target, before.price, sleep)
            say_restored(backend, restored, before.price, waited, look)


def say_restored(backend: Any, restored: CalendarDay, original: Decimal, waited: float,
                 look: str) -> None:
    if restored.price == original:
        print(f"restored{took(waited)}: price {restored.price} (original {original})")
    elif backend.capabilities().write_settle_seconds:
        print(f"the original price was written back, but it is not visible yet after "
              f"{waited:g} s (the calendar shows {restored.price}): {look}")
    else:
        print(f"restored: price {restored.price} (original {original})")
        print("!!! THE ORIGINAL PRICE WAS NOT RESTORED. Fix it by hand now.")


def read_until(backend: Any, day: date, price: Decimal,
               sleep: Callable[[float], None]) -> tuple[CalendarDay, float]:
    """Read one date until it shows `price`, or until the time the backend gives a write
    to show has passed: the way `rentalkit prices push --apply` checks what it wrote.
    Returns the last reading and the seconds waited."""
    pauses = settle_pauses(backend.capabilities().write_settle_seconds)
    waited = 0.0
    while True:
        (seen,) = backend.get_calendar(day, day)
        pause = None if seen.price == price else next(pauses, None)
        if pause is None:
            return seen, waited
        sleep(pause)
        waited += pause


def took(waited: float) -> str:
    return f" after {waited:g} s" if waited else ""


def s5(ctx: dict[str, Any], args: argparse.Namespace) -> None:
    backend, config = ctx["backend"], ctx["config"]
    today = config.today()
    for what, extra in (("auth", {}), ("units", {}),
                        ("calendar", {"start": today.isoformat(),
                                      "end": (today + timedelta(days=30)).isoformat()})):
        raw(backend, what, **extra)
        print(f"{what:10} {limits(backend)}")
    backend.list_reservations(today - timedelta(days=365), today + timedelta(days=365))
    print(f"{'bookings':10} {limits(backend)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("spike", choices=["s1", "s2", "s3", "s4", "s5"])
    parser.add_argument("--reservation")
    parser.add_argument("--write-test", action="store_true")
    args = parser.parse_args()
    config = load_config()
    secrets = default_secrets()
    ctx = {"config": config, "backend": build_backend(config, secrets),
           "store": Store(config.db_path)}
    print(f"backend: {ctx['backend'].name}")
    {"s1": s1, "s2": s2, "s3": s3, "s4": s4, "s5": s5}[args.spike](ctx, args)


if __name__ == "__main__":
    sys.exit(main())
