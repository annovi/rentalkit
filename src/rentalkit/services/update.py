"""Updating a container from the web interface.

A container cannot replace itself. Next to it runs an updater (Watchtower) that can
pull the newest image and start the container again from it. This module only asks it
to: one request with a token, to an address inside the container network. rentalkit
itself has no access to Docker.

Three environment variables, set in the compose file:

- `RENTALKIT_UPDATE_URL`: where the updater takes the request.
- `RENTALKIT_UPDATE_TOKEN_FILE` (or `RENTALKIT_UPDATE_TOKEN`): the token it wants.
- `RENTALKIT_REVISION`: the commit the image was built from, written into the image.

What was asked and what became of it is kept in the database, so that the container
that starts after an update can say that it is the new one.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from ..errors import ConfigError, RentalkitError
from ..store import Store

REVISION_ENV = "RENTALKIT_REVISION"
URL_ENV = "RENTALKIT_UPDATE_URL"
TOKEN_ENV = "RENTALKIT_UPDATE_TOKEN"
TOKEN_FILE_ENV = "RENTALKIT_UPDATE_TOKEN_FILE"
META_KEY = "update.last"
# The updater holds its answer until it is done, and gives up after ten minutes.
TIMEOUT_SECONDS = 660.0
# How long after the request the page still says that the update is on its way.
PATIENCE = timedelta(minutes=15)
# One for each start of the program: a request made by an earlier start is over.
BOOT = uuid.uuid4().hex
NOT_SET_UP = ("Updating from here is not set up: it needs the updater next to this "
              "container (see the README, \"Update button\").")

ASKED, NEWEST, FAILED = "asked", "newest", "failed"


def revision() -> str:
    """The commit this image was built from; "" for a build that was not told."""
    return os.environ.get(REVISION_ENV, "").strip()


def short(value: str) -> str:
    return value[:7] if value else "unknown"


@dataclass(frozen=True)
class Updater:
    url: str
    token: str


def updater() -> Updater | None:
    """Where to ask for an update, or None when that is not set up."""
    url = os.environ.get(URL_ENV, "").strip()
    if not url:
        return None
    token = os.environ.get(TOKEN_ENV, "").strip()
    path = os.environ.get(TOKEN_FILE_ENV, "").strip()
    if not token and path:
        try:
            token = Path(path).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError(f"cannot read the update token file {path}") from exc
    if not token:
        raise ConfigError(f"{URL_ENV} is set but no token was given "
                          f"({TOKEN_FILE_ENV} or {TOKEN_ENV})")
    return Updater(url, token)


def ask(target: Updater, *,
        post: Callable[..., httpx.Response] | None = None) -> tuple[str, str]:
    """Ask the updater to pull the image and start what changed. Returns the state
    (NEWEST or FAILED) and a few words about it. When this container is the one that is
    replaced, the call does not come back: the program is stopped while it waits.

    Of an answer only the status code is used, never its text."""
    try:
        response = (post or httpx.post)(
            target.url, headers={"Authorization": f"Bearer {target.token}"},
            timeout=TIMEOUT_SECONDS)
    except httpx.ConnectError:
        return FAILED, "the updater could not be reached"
    except httpx.TimeoutException:
        return FAILED, "the updater did not answer in time"
    except httpx.HTTPError as exc:
        return FAILED, f"the request to the updater failed ({type(exc).__name__})"
    if response.status_code == 200:
        return NEWEST, ""
    if response.status_code == 401:
        return FAILED, "the updater refused the token (HTTP 401)"
    if response.status_code == 429:
        return FAILED, "the updater is busy with an update already (HTTP 429)"
    return FAILED, f"the updater answered HTTP {response.status_code}"


def _now() -> datetime:
    return datetime.now(UTC)


def _save(store: Store, state: str, detail: str, at: datetime) -> None:
    store.set_meta(META_KEY, json.dumps({
        "at": at.isoformat(timespec="seconds"), "from": revision(), "boot": BOOT,
        "state": state, "detail": detail}))


def last(store: Store) -> dict[str, Any] | None:
    raw = store.get_meta(META_KEY)
    try:
        found = json.loads(raw) if raw else None
    except ValueError:
        return None
    return found if isinstance(found, dict) and found.get("at") else None


def start(store: Store, open_store: Callable[[], Store], *,
          post: Callable[..., httpx.Response] | None = None,
          background: bool = True, now: Callable[[], datetime] = _now) -> None:
    """Record the request and ask the updater, in the background: the answer comes when
    the update is over, and not at all when this container is replaced."""
    target = updater()
    if target is None:
        raise RentalkitError(NOT_SET_UP)
    found = last(store)
    if (found and found.get("state") == ASKED and found.get("boot") == BOOT
            and now() - datetime.fromisoformat(found["at"]) < PATIENCE):
        raise RentalkitError("an update was asked a moment ago and is still on its way")
    asked_at = now()
    _save(store, ASKED, "", asked_at)

    def work() -> None:
        state, detail = ask(target, post=post)
        own = open_store()  # a connection of this thread's own
        try:
            _save(own, state, detail, asked_at)
        finally:
            own.close()

    if background:
        threading.Thread(target=work, name="rentalkit-update", daemon=True).start()
    else:
        work()


@dataclass(frozen=True)
class Status:
    revision: str  # short, or "unknown"
    can_update: bool
    line: str  # what became of the last request, "" when there was none
    kind: str  # "ok", "warn" or "" for the line
    problem: str = ""  # why the button is not there


def _when(at: datetime, tz: Any) -> str:
    return at.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def status(store: Store, *, tz: Any = UTC, now: Callable[[], datetime] = _now) -> Status:
    """The running version and what became of the last request, for the Overview."""
    current = revision()
    try:
        target, problem = updater(), ""
    except ConfigError as exc:
        target, problem = None, str(exc)
    found = last(store)
    line = kind = ""
    if found:
        at = datetime.fromisoformat(found["at"])
        when = _when(at, tz)
        before, state = str(found.get("from") or ""), found.get("state")
        restarted = found.get("boot") != BOOT
        if current and before and current != before:
            if state != NEWEST:  # after a check that found nothing, it was not this request
                line, kind = (f"Updated on {when}: from {short(before)} to "
                              f"{short(current)}."), "ok"
        elif state == ASKED and restarted and current:
            line, kind = (f"The program was started again after the update asked on {when}, "
                          f"with the same version ({short(current)})."), "ok"
        elif state == ASKED and restarted:
            line, kind = (f"The program was started again after the update asked on {when}. "
                          "The image has no version stamp, so it cannot be said whether "
                          "it is newer."), "warn"
        elif state == ASKED and now() - at < PATIENCE:
            line, kind = (f"An update was asked on {when}. If there is a newer image, this "
                          "page is away for a minute while the new version starts: load it "
                          "again then."), "ok"
        elif state == ASKED:
            line, kind = (f"The update asked on {when} has not finished. The log of the "
                          "updater says why (`docker logs rentalkit-updater`)."), "warn"
        elif state == NEWEST:
            line, kind = f"Checked on {when}: this is the newest image.", "ok"
        elif state == FAILED:
            line, kind = (f"The update asked on {when} did not work: "
                          f"{found.get('detail') or 'no reason was kept'}."), "warn"
    return Status(revision=short(current), can_update=target is not None, line=line,
                  kind=kind, problem=problem or ("" if target else NOT_SET_UP))
