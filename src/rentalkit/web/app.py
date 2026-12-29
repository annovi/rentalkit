"""FastAPI application. No business logic: every route calls a service.

Rules that mirror the CLI: nothing remote is written without an explicit second step
(message preview then send, price diff then a typed confirmation), and a feature the
backend lacks gives a clear "not supported by <backend>" page.

Security: one password, signed session cookie, CSRF token on every POST, strict CSP and
no external assets. Guest text is untrusted input and is always HTML-escaped by Jinja2.
"""

import hashlib
import hmac
import io
import json
import logging
import re
import secrets as pysecrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from ..backends.base import RentalBackend
from ..backends.factory import build_backend
from ..backends.util import daterange
from ..config import Config, load_config
from ..countries import COUNTRIES, country_name
from ..errors import (
    AuthError,
    BackendError,
    NotSupportedError,
    RateLimitError,
    RentalkitError,
    own_words,
)
from ..models import MOVES, DocumentType, Guest, ReservationStatus, SavedPeriod
from ..secrets import SecretStore, default_secrets
from ..services import (
    assistant,
    availability,
    cleaning,
    documents,
    exports,
    feed,
    idscan,
    invoices,
    knowledge,
    ledger,
    messages,
    months,
    periods,
    price_history,
    prices,
    reports,
    reservations,
    saved_periods,
)
from ..services import guests as guest_service
from ..services import money as money_service
from ..services import sync as sync_service
from ..services import update as update_service
from ..services.documents import Vault
from ..store import IN_USE, MAX_REFUSALS, Store, database_in_use, not_kept
from .auth import WEB_PASSWORD, LoginThrottle, session_secret, verify_password

log = logging.getLogger("rentalkit.web")

HERE = Path(__file__).resolve().parent
PENDING_TTL_SECONDS = 900
MAX_CSV_BYTES = 200_000
# Of the pieces of text a reading of a picture did not understand, and of the rows of a
# file that cannot be read yet, this many are shown.
MAX_PIECES_SHOWN = 20
# How many nights from today on the saved periods are compared with the calendar, unless
# the form says otherwise, and the longest span the calendar is read for at one press.
CHECK_DAYS = 365
# How many of the newest changes the page of the price history lists.
HISTORY_CHANGES = 200
MAX_SPAN_DAYS = 1100
MAX_UPLOAD_FILES = 10
EMBEDDINGS_RETRY_SECONDS = 120
GUEST_FIELDS = ("surname", "given_names", "sex", "birth_date", "birth_country", "birth_place",
                "nationality", "residence_region", "document_type", "document_number",
                "document_country", "document_place")
EXPORT_MEDIA = {"json": "application/json", "csv": "text/csv", "fixed": "text/plain"}
# The notices of a page travel in the session cookie, and a browser drops a cookie beyond
# 4096 bytes without a word: the owner would then see no notice at all. This is what the
# notices together may take of it, in bytes as the cookie holds them before it is encoded.
FLASH_ROOM = 2700
NO_ROOM = "More notices than fit on this page: the command line prints them all."
CUT_SHORT = " ... (cut short)"
CSP = ("default-src 'none'; style-src 'self'; img-src 'self'; object-src 'self'; "
       "frame-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'self'")


@dataclass(frozen=True)
class PendingRemoval:
    """Periods to take out of the calendar, as they were previewed: the request waits
    for the typed word."""

    at: float
    ids: tuple[int, ...]
    options: dict[str, Any]  # what the form gave: price, weekend price, minimum stay
    periods: tuple[SavedPeriod, ...]  # as they were saved when the preview was made
    written: str  # the ranges the preview showed, as text


# How a session begins and ends: these two take a request that changes something
# without a login.
OPEN_PATHS = ("/login", "/logout")
READING_METHODS = ("GET", "HEAD", "OPTIONS")
# What a form takes besides its files: the boundaries, the names and the small fields.
FORM_SLACK = 100_000
# The body of a request that carries no file: a few fields of text.
MAX_FORM_BYTES = 1_000_000
MAX_LOGIN_BYTES = 10_000
# The two forms of the Cleaning page: a picture of a statement, and the text box.
CLEANING_FORMS = ("/cleaning/read", "/cleaning/save")
MAX_CLEANING_FORM_BYTES = documents.MAX_UPLOAD_BYTES + cleaning.MAX_TEXT_BYTES + FORM_SLACK


def body_cap(path: str) -> int:
    """How many bytes the body of a request to this path may have: what the route takes
    at most, and a little for the form around it."""
    if path == "/login":
        return MAX_LOGIN_BYTES
    if path in CLEANING_FORMS:
        return MAX_CLEANING_FORM_BYTES
    if path == "/exports/install":
        return exports.MAX_BUNDLE_BYTES + FORM_SLACK
    if path in ("/prices/preview", "/prices/periods/import"):
        return MAX_CSV_BYTES + FORM_SLACK
    if path.startswith("/guests/") and path.endswith("/upload"):
        return MAX_UPLOAD_FILES * documents.MAX_UPLOAD_BYTES + FORM_SLACK
    return MAX_FORM_BYTES


class BodyGate:
    """Decides about a request that changes something before any of its body is read.

    A route reads its form before it checks the login: without this, anybody who reaches
    the port could make the server write as much as they send into a temporary file. So
    the question is asked here, of the headers alone. `refuse` gets the scope and gives
    the answer to send in place of the route's, or None to let the request through.
    """

    def __init__(self, app: ASGIApp, refuse: Callable[[Scope], Response | None]) -> None:
        self.app = app
        self.refuse = refuse

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in READING_METHODS:
            response = self.refuse(scope)
            if response is not None:
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class _InMemoryParser(MultiPartParser):
    """Reads the files of a form into memory, whatever their size: the usual reader
    moves a file of more than 1 MB into a temporary file on disk. The gate has bounded
    the body before, so no file can be larger than this."""

    spool_max_size = MAX_CLEANING_FORM_BYTES


class _InMemoryRequest(Request):
    async def _get_form(self, **limits: Any) -> FormData:
        if self._form is None and self.headers.get("content-type", "").lower().startswith(
                "multipart/form-data"):
            try:
                self._form = await _InMemoryParser(self.headers, self.stream(), **limits).parse()
            except MultiPartException as exc:
                raise HTTPException(status_code=400, detail=exc.message) from None
        return await super()._get_form(**limits)


class InMemoryUploads(APIRoute):
    """A route whose uploaded files never touch the disk: for a picture of a cleaning
    statement, which is handled in memory only. tests/unit/test_cleaning_web.py holds it
    to that, so that a change of the libraries underneath does not undo it unseen."""

    def get_route_handler(self) -> Callable[[Request], Any]:
        handler = super().get_route_handler()

        async def in_memory(request: Request) -> Response:
            return await handler(_InMemoryRequest(request.scope, request.receive))

        return in_memory


class WebState:
    """What the routes share: configuration, secret store, one backend instance."""

    def __init__(self, config: Config, secrets: SecretStore, backend: RentalBackend) -> None:
        self.config = config
        self.secrets = secrets
        self.backend = backend
        self.sync_lock = threading.Lock()
        # Which conversations a full sync reads: those of the stays that touch the days
        # from `sync_days` ago to `sync_ahead` days from now (None: two years ahead).
        self.sync_days = 30
        self.sync_ahead: int | None = None
        self.login_throttle = LoginThrottle()
        self.pending_prices: dict[str, tuple[float, bytes]] = {}
        self.pending_removals: dict[str, PendingRemoval] = {}
        # Reads guest data from a document. None = the local reader, when one is installed.
        self.reader: guest_service.Reader | None = None
        self._knowledge: tuple[str, knowledge.KnowledgeBase, dict[str, list[float]]] | None = None
        self._embeddings_down_until = 0.0

    def open_store(self) -> Store:
        return Store(self.config.db_path)

    @property
    def vault(self) -> Vault:
        return Vault(self.config.docs_dir, self.secrets)

    def run_sync(self) -> sync_service.SyncReport | None:
        """Full sync, or None when one is already running."""
        if not self.sync_lock.acquire(blocking=False):
            return None
        store = self.open_store()
        try:
            return sync_service.sync_all(self.backend, store, self.vault, self.config,
                                         days=self.sync_days, ahead_days=self.sync_ahead,
                                         reader=self.reader)
        finally:
            store.close()
            self.sync_lock.release()

    def document_reader(self) -> guest_service.Reader:
        """The reader for guest documents, or an error saying what is missing here."""
        if self.reader is not None:
            return self.reader
        missing = idscan.availability()
        if missing:
            raise RentalkitError(f"documents cannot be read here: {missing}")
        return guest_service.default_reader(self.config)

    def knowledge_base(
        self, store: Store
    ) -> tuple[knowledge.KnowledgeBase, dict[str, list[float]]]:
        """The answered questions and their vectors, rebuilt only when messages changed."""
        model = self.config.assistant.embeddings_model
        version = f"{store.messages_version()}|{model}|{store.knowledge_vector_count(model)}"
        if self._knowledge is None or self._knowledge[0] != version:
            kb = knowledge.load(store, self.backend.name)
            self._knowledge = (version, kb, knowledge.entry_vectors(store, kb, model))
        return self._knowledge[1], self._knowledge[2]

    def similar(self, store: Store, query: str, *, limit: int,
                exclude_res_key: str | None = None) -> list[knowledge.Match]:
        """Past questions like `query`. Falls back to keywords when the embeddings server
        does not answer, and leaves it alone for a while."""
        kb, vectors = self.knowledge_base(store)
        vector = None
        embed = assistant.embedder(self.config, timeout=4)
        if (embed is not None and vectors and query.strip()
                and time.monotonic() >= self._embeddings_down_until):
            try:
                vector = knowledge.query_vector(embed, query)
            except RentalkitError:
                self._embeddings_down_until = time.monotonic() + EMBEDDINGS_RETRY_SECONDS
                log.warning("the embeddings server does not answer: searching by keywords")
        return kb.search(query, limit=limit, exclude_res_key=exclude_res_key,
                         query_vector=vector, vectors=vectors)


def _parse_day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise RentalkitError(f"{value!r} is not a YYYY-MM-DD date") from None


def _notice_size(text: str) -> int:
    """What a notice takes of the session cookie: its text as JSON writes it, and the
    few bytes around it."""
    return len(json.dumps(text)) + 30


def create_app(state: WebState) -> FastAPI:
    app = FastAPI(title="rentalkit", docs_url=None, redoc_url=None, openapi_url=None)

    def refuse_body(scope: Scope) -> Response | None:
        """What to answer to a request that changes something, from its headers alone:
        without a login the way to the login, and for a body that is larger than its
        route takes a sentence. Nothing of the body has been read then."""
        request = Request(scope)
        path = scope["path"]
        if path not in OPEN_PATHS and not request.session.get("user"):
            return RedirectResponse("/login", status_code=303)
        # A body sent in pieces has no length to judge it by, also when a length is
        # given beside it: the pieces are what a server reads then.
        if "transfer-encoding" in request.headers:
            return render(request, "error.html", status_code=411,
                          message="the request does not say how long it is, so it was not "
                                  "read. A browser always says so: send the form again")
        declared = request.headers.get("content-length")
        if declared is None:
            return None  # a request without a body
        cap = body_cap(path)
        if not declared.isascii() or not declared.isdecimal():
            return PlainTextResponse("Content-Length is not a number", status_code=400)
        if int(declared) > cap:
            size = (f"{cap // 1_000_000} MB" if cap >= 1_000_000 else f"{cap // 1000} kB")
            return render(request, "error.html", status_code=413,
                          message=f"what was sent is larger than this page takes ({size} "
                                  "at most), so nothing of it was read. Choose a smaller "
                                  "file")
        return None

    # Added first, so that it runs inside the session: it asks whether there is a login.
    app.add_middleware(BodyGate, refuse=refuse_body)
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret(state.secrets),
        session_cookie="rentalkit_session",
        max_age=12 * 3600,
        same_site="strict",
        https_only=False,  # served on the LAN / Tailscale over plain HTTP
    )
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["money"] = prices.money
    templates.env.filters["stamp"] = lambda v: (
        v.astimezone(state.config.tz).strftime("%Y-%m-%d %H:%M") if v else "?"
    )
    templates.env.filters["attachment_state"] = documents.describe
    # Kinds of picture the pages can show: what a browser draws, plus what this machine
    # can turn into a JPEG for it.
    shown = documents.BROWSER_PICTURES + (
        documents.CONVERTED_PICTURES if documents.can_convert() else ())
    templates.env.globals["shown_pictures"] = shown

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "no-referrer"
        if not request.url.path.startswith("/static"):
            response.headers["Cache-Control"] = "no-store"
        return response

    # ------------------------------------------------------------------ helpers

    def csrf_token(request: Request) -> str:
        token = request.session.get("csrf")
        if not token:
            token = pysecrets.token_urlsafe(32)
            request.session["csrf"] = token
        return token

    def flash(request: Request, text: str, kind: str = "ok") -> None:
        """Show this notice on the next page. One that does not fit any more (see
        FLASH_ROOM) is cut short, and once there is no room left a last notice says that
        there were more: a few notices that arrive beat a cookie the browser drops."""
        waiting = list(request.session.get("flash", []))
        if waiting and waiting[-1]["text"] == NO_ROOM:
            return
        room = FLASH_ROOM - _notice_size(NO_ROOM) - sum(
            _notice_size(item["text"]) for item in waiting)
        if _notice_size(text) > room:
            if room < 300:
                text, kind = NO_ROOM, "warn"
            else:
                while _notice_size(text + CUT_SHORT) > room:
                    text = text[:len(text) * 9 // 10]
                text += CUT_SHORT
        # Reassign instead of appending in place: the session only saves tracked changes.
        request.session["flash"] = [*waiting, {"text": text, "kind": kind}]

    def render(request: Request, name: str, status_code: int = 200, **context: Any) -> Response:
        context.update(
            user=request.session.get("user"),
            csrf=csrf_token(request),
            flashes=request.session.pop("flash", []),
            backend_name=state.backend.name,
            caps=state.backend.capabilities(),
            path=request.url.path,
            assistant_on=assistant.enabled(state.config),
        )
        return templates.TemplateResponse(request, name, context, status_code=status_code)

    def logged_in(request: Request) -> None:
        if not request.session.get("user"):
            raise HTTPException(status_code=303, headers={"Location": "/login"})

    def csrf_ok(request: Request, csrf: str = Form("")) -> None:
        expected = request.session.get("csrf") or ""
        if not expected or not hmac.compare_digest(csrf, expected):
            raise HTTPException(status_code=403, detail="CSRF token missing or wrong")

    def get_store() -> Iterator[Store]:
        store = state.open_store()
        try:
            yield store
        finally:
            store.close()

    def back(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    @app.exception_handler(RentalkitError)
    def on_error(request: Request, exc: RentalkitError) -> Response:
        if isinstance(exc, NotSupportedError):
            status = 501
        elif isinstance(exc, BackendError):
            status = 502
        else:
            status = 400
        return render(request, "error.html", status_code=status, message=str(exc))

    def unquoted(exc: AuthError) -> AuthError:
        """What ends a reading of conversations, for the error page of a picture button:
        the status, the request and the advice, as a sync says it, never the platform's
        words (nobody knows what a platform writes into an answer about a conversation)."""
        return AuthError(own_words(exc))

    @app.exception_handler(sqlite3.OperationalError)
    def on_database_error(request: Request, exc: sqlite3.OperationalError) -> Response:
        """Another process held the database for longer than a page waits (a sync run by
        hand, say): one sentence instead of a server error. Anything else stays one."""
        if not database_in_use(exc):
            raise exc
        return render(request, "error.html", status_code=503,
                      message=IN_USE[0].upper() + IN_USE[1:])

    # -------------------------------------------------------------------- login

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> PlainTextResponse:
        return PlainTextResponse("ok")

    @app.get(feed.PATH, include_in_schema=False)
    def stays_feed(key: str = "") -> Response:
        """The stays as a calendar for another program (see services.feed), read with
        the key of its address and without a login. A wrong key and a calendar that is
        off get the same answer, and the database is opened only for the right key."""
        if not feed.opens(state.secrets, key):
            return PlainTextResponse("not found", status_code=404)
        store = state.open_store()
        try:
            text = feed.calendar(store, state.config, datetime.now(UTC))
        finally:
            store.close()
        return Response(text, media_type="text/calendar; charset=utf-8")

    @app.get("/login")
    def login_form(request: Request) -> Response:
        if request.session.get("user"):
            return back("/")
        return render(request, "login.html",
                      password_set=bool(state.secrets.get(WEB_PASSWORD)))

    @app.post("/login", dependencies=[Depends(csrf_ok)])
    def login(request: Request, password: str = Form("")) -> Response:
        client = request.client.host if request.client else "?"
        if state.login_throttle.blocked(client):
            return render(request, "login.html", status_code=429, password_set=True,
                          error="Too many wrong passwords. Wait five minutes.")
        if not verify_password(password, state.secrets.get(WEB_PASSWORD)):
            state.login_throttle.failed(client)
            log.warning("failed web login")
            return render(request, "login.html", status_code=401,
                          password_set=bool(state.secrets.get(WEB_PASSWORD)),
                          error="Wrong password.")
        state.login_throttle.succeeded(client)
        request.session.clear()
        request.session["user"] = "owner"
        return back("/")

    @app.post("/logout", dependencies=[Depends(csrf_ok)])
    def logout(request: Request) -> Response:
        request.session.clear()
        return back("/login")

    auth = [Depends(logged_in)]
    write = [Depends(logged_in), Depends(csrf_ok)]

    # ---------------------------------------------------------------- dashboard

    @app.get("/", dependencies=auth)
    def dashboard(request: Request, store: Store = Depends(get_store)) -> Response:
        today = state.config.today()
        # Why the last run failed, for the owner who was not there when it ran: the
        # scheduled job has nobody to tell. Right after "Sync now" the notices of that
        # run say it already.
        last_error = store.get_meta(sync_service.LAST_ERROR_KEY, state.backend.name)
        if any(item["text"] == last_error for item in request.session.get("flash", [])):
            last_error = None
        upcoming = reservations.upcoming(store, today, 5)
        return render(
            request,
            "dashboard.html",
            today=today,
            in_house=reservations.in_house(store, today),
            upcoming=upcoming,
            # What is on file for each of them: the numbers on the buttons of a row.
            counts=reservations.stay_counts(store, upcoming, state.backend.name),
            # The weeks ahead as a small calendar, from what the store holds.
            weeks=reservations.occupancy(store, today),
            unread=messages.inbox(store, state.backend.name, unread_only=True),
            missed=store.attachments(state.backend.name, ["missed"]),
            waiting=len(store.attachments(state.backend.name, ["pending"])),
            documents=len(store.documents()),
            last_sync=store.get_meta(sync_service.LAST_SYNC_KEY, state.backend.name),
            last_error=last_error,
            warnings=state.config.docs_dir_warnings(),
            version=update_service.status(store, tz=state.config.tz),
        )

    @app.post("/update", dependencies=write)
    def update_now(request: Request, store: Store = Depends(get_store)) -> Response:
        """Ask the updater next to this container for the newest image. Nothing here
        touches Docker: the request goes to the updater, with its token."""
        update_service.start(store, state.open_store)
        flash(request, "The updater was asked for the newest image. If there is one, this "
                       "page is away for a minute while the new version starts: load it "
                       "again then.")
        return back("/")

    @app.post("/sync", dependencies=write)
    def sync_now(request: Request) -> Response:
        report = state.run_sync()
        if report is None:
            flash(request, "A sync is already running.", "warn")
        else:
            flash(request, ("Sync finished: " if report.ok else "Sync had errors: ")
                  + report.summary(), "ok" if report.ok else "error")
            for note in report.notes:
                flash(request, note, "warn")
            for error in report.errors:
                flash(request, error, "error")
        return back("/")

    # ------------------------------------------------------------- reservations

    @app.get("/reservations", dependencies=auth)
    def reservations_page(
        request: Request,
        start: str = "",
        end: str = "",
        show_all: bool = False,
        store: Store = Depends(get_store),
    ) -> Response:
        today = state.config.today()
        first = _parse_day(start) or today - timedelta(days=30)
        # As far ahead as the reservations are synced: a booking for next year is there.
        last = _parse_day(end) or today + timedelta(days=reservations.DEFAULT_AHEAD_DAYS)
        statuses = None if show_all else reservations.ACTIVE
        rows = reservations.list_reservations(store, first, last, statuses=statuses)
        return render(request, "reservations.html", rows=rows, start=first, end=last,
                      show_all=show_all, today=today,
                      counts=reservations.stay_counts(store, rows, state.backend.name))

    # ----------------------------------------------------------------- messages

    @app.get("/messages", dependencies=auth)
    def inbox(request: Request, unread: bool = False,
              store: Store = Depends(get_store)) -> Response:
        return render(request, "inbox.html", unread_only=unread,
                      threads=messages.inbox(store, state.backend.name, unread_only=unread))

    def thread_context(store: Store, key: str) -> dict[str, Any]:
        reservation = reservations.resolve(store, key, state.backend.name)
        thread = store.thread(reservation.key, state.backend.name)
        # Help with a reply is offered while the guest is waiting for one.
        question = knowledge.last_question(thread) if knowledge.awaiting_reply(thread) else ""
        pictures: dict[str, list[Any]] = {}
        for row in store.thread_attachments(reservation.key):
            pictures.setdefault(row.message_id, []).append(row)
        return dict(
            reservation=reservation,
            thread=thread,
            # The numbers on the two tabs of the stay, as its row in a list has them.
            counts=reservations.stay_counts(store, [reservation],
                                            state.backend.name)[reservation.key],
            unread=messages.unread_count(thread),
            # What each message announces and what became of it, by message id.
            pictures=pictures,
            # What the button can still fetch: only the active backend is ever asked.
            open_pictures=sum(row.status in ("pending", "missed", "skipped")
                              and row.backend == state.backend.name
                              for rows in pictures.values() for row in rows),
            documents=store.documents(reservation.key),
            # Stored as text by an earlier version and not read since: whatever pictures
            # it holds are not known here, so the page says so next to the button.
            unchecked=(state.backend.capabilities().attachments
                       and reservation.key in store.unchecked_threads(state.backend.name)),
            registered=len(store.guests(reservation.key)),
            question=question,
            # One search serves both the page (three shown) and the model's examples.
            matches=state.similar(store, question,
                                  limit=max(3, state.config.assistant.examples),
                                  exclude_res_key=reservation.key),
            assistant_model=assistant.model_name(state.config),
            assistant_provider=state.config.assistant.provider,
            assistant_destination=assistant.destination(state.config),
            draft_mark=messages.DRAFT_MARK,
            template_names=messages.list_templates(
                messages.template_dirs(state.config.templates_dir)),
        )

    @app.get("/messages/{key}", dependencies=auth)
    def thread_page(request: Request, key: str, use: str = "",
                    store: Store = Depends(get_store)) -> Response:
        context = thread_context(store, key)
        box = ""
        if use:
            entry = state.knowledge_base(store)[0].by_id(use)
            box = entry.answer if entry else ""
        return render(request, "thread.html", box=box, reused=bool(box), **context)

    @app.post("/messages/{key}/suggest", dependencies=write)
    def message_suggest(request: Request, key: str,
                        store: Store = Depends(get_store)) -> Response:
        """Ask the model for a draft. It lands in the reply box and nowhere else."""
        context = thread_context(store, key)
        generate, model = assistant.generator(state.config, state.secrets)
        draft = assistant.draft_reply(state.config, context["reservation"], context["thread"],
                                      examples=context["matches"], generate=generate,
                                      model=model)
        assistant.record_draft(store, context["reservation"], draft)
        return render(request, "thread.html", draft=draft, box=draft.text, **context)

    @app.post("/messages/{key}/preview", dependencies=write)
    def message_preview(
        request: Request,
        key: str,
        text: str = Form(""),
        template: str = Form(""),
        store: Store = Depends(get_store),
    ) -> Response:
        context = thread_context(store, key)
        if template:
            body = messages.render_template(
                template, context["reservation"],
                messages.template_dirs(state.config.templates_dir))
        else:
            body = text.strip()
        if not body:
            raise RentalkitError("write a message or choose a template")
        if messages.DRAFT_MARK in body:
            return render(request, "thread.html", box=body, unfinished=True, **context)
        # Capability check now, so the preview never offers a send that cannot work.
        messages.send_message(state.backend, store, context["reservation"], body, deliver=False)
        return render(request, "thread.html", preview=body, box=body, **context)

    @app.post("/messages/{key}/send", dependencies=write)
    def message_send(
        request: Request, key: str, body: str = Form(...), store: Store = Depends(get_store)
    ) -> Response:
        reservation = reservations.resolve(store, key, state.backend.name)
        messages.send_message(state.backend, store, reservation, body, deliver=True)
        if messages.in_delivery(store.thread(reservation.key, state.backend.name)):
            # Only a reading of the conversation can tell, and the pages do not read by
            # themselves: no moment is promised that only a sync brings.
            flash(request, f"Message handed to {state.backend.name}, which delivers it in the "
                           "background. It is shown below as it was sent. If the conversation "
                           "does not show it by then, this page says so after the next sync "
                           "that runs five minutes or more from now.")
        else:
            flash(request, f"Message sent through {state.backend.name}.")
        return back(f"/messages/{reservation.key}")

    @app.post("/messages/{key}/attachments", dependencies=write)
    def message_attachments(request: Request, key: str,
                            store: Store = Depends(get_store)) -> Response:
        """Fetch one conversation again and store every picture in it not stored yet."""
        reservation = reservations.resolve(store, key, state.backend.name)
        try:
            result = documents.fetch_thread(state.backend, store, state.vault, reservation)
        except (RateLimitError, NotSupportedError):
            raise
        except AuthError as exc:
            raise unquoted(exc) from None
        except BackendError as exc:
            # One conversation that cannot be read is no reason for an error page: say
            # what the platform answered (its status, never its words) and stay here.
            name = state.backend.name
            answer = messages.failure_reason(exc)
            if answer.startswith("HTTP 429"):
                text = (f"{name} allows two readings of a conversation a minute, and this "
                        "one was read just before: press the button again in a minute.")
            else:
                text = (f"The conversation could not be read from {name} ({answer}). "
                        "Nothing was changed. Press the button again later; if the booking "
                        "platform shows pictures there, save them from it and add them on "
                        "the guest page.")
            flash(request, text, "warn")
            return back(f"/messages/{reservation.key}")
        known = len(store.thread_attachments(reservation.key))
        if not known:
            flash(request, f"{state.backend.name} reports no attachment in this conversation. "
                           "If the booking platform shows pictures there, save them from it "
                           "and add them on the guest page.", "warn")
        else:
            flash(request, *fetched(result))
        # The pictures were asked for here, not the guests: for a stay whose guests the
        # retention has erased they are not read by the way, as the sync does not read
        # them (see guests._to_read). The guest page of the stay reads them when asked.
        if (result.stored and reader_problem() is None
                and not guest_service.past_retention(state.config, reservation)):
            read = guest_service.scan_documents(store, state.vault, state.document_reader(),
                                                res_key=reservation.key)
            flash(request, f"Read {read.documents} document(s): {read.guests_added} guest(s) "
                           "proposed on the guest page.")
        return back(f"/messages/{reservation.key}")

    @app.post("/messages/{key}/read", dependencies=write)
    def message_read(request: Request, key: str, store: Store = Depends(get_store)) -> Response:
        reservation = reservations.resolve(store, key, state.backend.name)
        where = messages.mark_read(state.backend, store, reservation)
        flash(request, "Thread marked read"
              + (f" on {state.backend.name}." if where == "remote" else " locally."))
        return back("/messages")

    # ------------------------------------------------------------------- report

    @app.get("/report", dependencies=auth)
    def report_page(request: Request, year: int = 0, by_country: bool = False,
                    store: Store = Depends(get_store)) -> Response:
        year = year or state.config.today().year
        start, end = reports.report_window(year)
        report = reports.monthly_report(
            store.reservations(start=start, end=end, by="overlap"), year)
        return render(request, "report.html", report=report, year=year, by_country=by_country)

    # ------------------------------------------------------------------- prices

    def prices_context(store: Store, **shown: Any) -> dict[str, Any]:
        """What the page Prices always shows, and on top what one of its readings adds."""
        year = state.config.today().year + 1
        context: dict[str, Any] = dict(
            calendar=None, start=None, end=None, guards=state.config.prices,
            groups=periods.by_name_and_year(store.periods()), moves=MOVES,
            check=dict(days=CHECK_DAYS, base="", weekend_base=""),
            reuse=dict(first=date(year, 1, 1), last=date(year, 12, 31), years=1,
                       raise_pct="0", round_to="1"),
        )
        context.update(shown)
        return context

    @app.get("/prices", dependencies=auth)
    def prices_page(request: Request, start: str = "", end: str = "",
                    store: Store = Depends(get_store)) -> Response:
        calendar = None
        first, last = _parse_day(start), _parse_day(end)
        if first and last:
            if (last - first).days > 400:
                raise RentalkitError("choose a span of at most 400 days")
            calendar = state.backend.get_calendar(first, last)
            price_history.note_calendar(store, state.backend.name, calendar)
        return render(request, "prices.html",
                      **prices_context(store, calendar=calendar, start=first, end=last))

    def uploaded(csv_file: UploadFile) -> bytes:
        raw = csv_file.file.read(MAX_CSV_BYTES + 1)
        if len(raw) > MAX_CSV_BYTES:
            raise RentalkitError("the CSV file is too large")
        return raw

    def read_file(raw: bytes, *, past: bool = False) -> prices.PriceFile:
        """The periods of an uploaded price file. With `past`, first nights that are over
        are allowed: the file is only taken over, not written."""
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise RentalkitError("the file is not UTF-8") from None
        return prices.read_price_file(
            text, today=None if past else state.config.today(),
            min_price=state.config.prices.min_price, max_price=state.config.prices.max_price,
            columns=state.config.prices.columns)

    def read_plan(raw: bytes, store: Store) -> tuple[prices.PriceFile, prices.PricePlan]:
        found = read_file(raw)
        return found, prices.make_plan(state.backend, store, prices.expand(found.periods),
                                       today=state.config.today())

    def save_file(store: Store, found: prices.PriceFile) -> str:
        """Put the periods of a file that the calendar holds on the list. Returns what
        to say about it."""
        saved = saved_periods.save_file(store, found, origin="push")
        count = len(saved.periods)
        return " ".join([
            f"{count} period{'' if count == 1 else 's'} of the file "
            f"{'is' if count == 1 else 'are'} saved: see Saved periods below.",
            *saved.notes])

    @app.post("/prices/preview", dependencies=write)
    def prices_preview(request: Request, csv_file: UploadFile = File(...),
                       store: Store = Depends(get_store)) -> Response:
        raw = uploaded(csv_file)
        found, plan = read_plan(raw, store)
        now = time.monotonic()
        for token in [t for t, (at, _) in state.pending_prices.items()
                      if now - at > PENDING_TTL_SECONDS]:
            del state.pending_prices[token]
        token = pysecrets.token_urlsafe(16)
        state.pending_prices[token] = (now, raw)
        return render(request, "prices_preview.html", plan=plan, token=token,
                      reading=prices.describe_reading(found))

    @app.post("/prices/apply", dependencies=write)
    def prices_apply(request: Request, token: str = Form(...), confirm: str = Form(""),
                     store: Store = Depends(get_store)) -> Response:
        if confirm.strip() != "apply":
            flash(request, "Nothing was changed: type the word apply to confirm.", "warn")
            return back("/prices")
        pending = state.pending_prices.pop(token, None)
        if pending is None or time.monotonic() - pending[0] > PENDING_TTL_SECONDS:
            raise RentalkitError("this preview has expired; upload the CSV again")
        raw = pending[1]
        found, plan = read_plan(raw, store)  # re-read the live calendar just before writing
        if plan.dates_changed == 0:
            # The calendar holds what the file says, so the list may say it too.
            flash(request, f"Nothing to change: {state.backend.name} already shows these "
                           f"prices. {save_file(store, found)}", "warn")
            return back("/prices")
        done = prices.apply_plan(state.backend, store, plan,
                                 csv_sha256=hashlib.sha256(raw).hexdigest())
        saved = save_file(store, found)
        if done.verified:
            flash(request, f"{plan.dates_changed} date(s) written and verified. "
                           f"Audit record {done.audit_id}. {saved}")
        else:
            flash(request,
                  f"{state.backend.name} took the {plan.dates_changed} date(s) and applies "
                  f"them in the background: after {done.waited_seconds} s {len(done.unseen)} "
                  "did not show the new values yet. Nothing was refused. Look at the calendar "
                  "again in a few minutes before you write a second time. "
                  f"Audit record {done.audit_id}. {saved}", "warn")
        return back("/prices")

    # ------------------------------------------------------------ price periods

    def counted(number: int, what: str = "period") -> str:
        return f"{number} {what}{'' if number == 1 else 's'}"

    def amount(value: str, what: str) -> Decimal | None:
        """A price typed into a form, or None for a field left empty."""
        if not value.strip():
            return None
        number = periods.number(value.strip(), what)
        if number <= 0:
            raise RentalkitError(f"{what} must be greater than 0.")
        return number

    def whole(value: str, what: str, default: int | None = None) -> int | None:
        """A whole number typed into a form, or `default` for a field left empty."""
        if not value.strip():
            return default
        try:
            return int(value.strip())
        except ValueError:
            raise RentalkitError(f"{what} {value.strip()!r} is not a whole number.") from None

    def period_ids(text: str) -> list[int]:
        """The ids a form of the page Prices carries for the periods it is about."""
        try:
            return [int(part) for part in text.replace(",", " ").split()]
        except ValueError:
            raise RentalkitError("the ids of the periods must be numbers") from None

    def check_days(value: str) -> int:
        days = whole(value, "The number of nights", CHECK_DAYS)
        if days is None or not 1 <= days <= MAX_SPAN_DAYS:
            raise RentalkitError(f"choose between 1 and {MAX_SPAN_DAYS} nights")
        return days

    def run_check(store: Store, days: str, base: str, weekend_base: str) -> saved_periods.Check:
        today = state.config.today()
        return saved_periods.check(
            state.backend, store, first=today,
            last=today + timedelta(days=check_days(days) - 1),
            nightly=amount(base, "The ordinary price"),
            weekend=amount(weekend_base, "The ordinary price of Friday and Saturday"))

    @app.get("/prices/check", dependencies=auth)
    def prices_check(request: Request, days: str = "", base: str = "", weekend_base: str = "",
                     store: Store = Depends(get_store)) -> Response:
        """What the calendar holds: the saved periods against it, and its other prices.
        A reading of the platform; nothing is changed."""
        found = run_check(store, days, base, weekend_base)
        asked = dict(days=check_days(days), base=base.strip(),
                     weekend_base=weekend_base.strip())
        return render(request, "prices.html", **prices_context(
            store, found=found, check=asked,
            rules=state.backend.capabilities().notes.get("price_rules")))

    @app.post("/prices/periods/adopt", dependencies=write)
    def periods_adopt(
        request: Request, first: str = Form(""), last: str = Form(""), name: str = Form(""),
        days: str = Form(""), base: str = Form(""), weekend_base: str = Form(""),
        store: Store = Depends(get_store),
    ) -> Response:
        """Save the prices the calendar shows for one span as periods."""
        start, end = _parse_day(first), _parse_day(last)
        if not start or not end:
            raise RentalkitError("give the first and the last night of the span")
        if (end - start).days >= MAX_SPAN_DAYS:
            raise RentalkitError(f"choose a span of at most {MAX_SPAN_DAYS} nights")
        saved = saved_periods.adopt(state.backend, store, start, end, name=name)
        if saved:
            flash(request, f"{counted(len(saved))} taken over from the calendar of "
                           f"{state.backend.name} ({start} to {end}). Nothing was written.")
        else:
            flash(request, f"{state.backend.name} shows no price between {start} and {end}: "
                           "nothing was saved.", "warn")
        if days.strip():
            # Back to the reading the form was on, for the next run of nights.
            return back("/prices/check?" + urlencode(dict(
                days=check_days(days), base=base.strip(), weekend_base=weekend_base.strip())))
        return back("/prices")

    @app.post("/prices/periods/adopt-other", dependencies=write)
    def periods_adopt_other(
        request: Request, days: str = Form(""), base: str = Form(""),
        weekend_base: str = Form(""), name: str = Form(""), store: Store = Depends(get_store),
    ) -> Response:
        """Save every run of "other prices" as periods. The calendar is read again: the
        list may have changed since the page was made."""
        found = run_check(store, days, base, weekend_base)
        saved = saved_periods.save_other(store, found, name=name)
        if saved:
            flash(request, f"{counted(len(saved))} taken over from the calendar of "
                           f"{state.backend.name} ({found.first} to {found.last}). Nothing was "
                           "written.")
        else:
            flash(request, f"{state.backend.name} shows no other price between {found.first} "
                           f"and {found.last}: nothing was saved.", "warn")
        return back("/prices")

    @app.post("/prices/periods/import", dependencies=write)
    def periods_import(request: Request, csv_file: UploadFile = File(...),
                       store: Store = Depends(get_store)) -> Response:
        """Take the periods of a price file onto the list. Nothing is written to the
        platform."""
        found = read_file(uploaded(csv_file), past=True)
        saved = saved_periods.save_file(store, found, origin="file")
        flash(request, " ".join([
            f"{counted(len(saved.periods))} taken over from the file: see Saved periods below.",
            *saved.notes, f"Nothing was written to {state.backend.name}."]))
        reading = prices.describe_reading(found, limit=6)
        if reading:
            flash(request, " ".join(reading))
        return back("/prices")

    @app.post("/prices/periods/set", dependencies=write)
    def periods_set(request: Request, ids: str = Form(""), name: str = Form(""),
                    moves: str = Form(""), store: Store = Depends(get_store)) -> Response:
        chosen = saved_periods.select(store, ids=period_ids(ids))
        # The form always sends the name: one that is the same as before is no change.
        new_name = None if all(period.name == name.strip() for period in chosen) else name
        if new_name is None and not moves:
            flash(request, "Nothing was changed: write another name, or choose how the "
                           "periods move to another year.", "warn")
            return back("/prices")
        count = saved_periods.change(store, chosen, name=new_name, moves=moves or None)
        flash(request, f"{counted(count)} changed. Only the list changed: the calendar was "
                       "not touched.")
        return back("/prices")

    @app.post("/prices/periods/forget", dependencies=write)
    def periods_forget(request: Request, ids: str = Form(""),
                       store: Store = Depends(get_store)) -> Response:
        chosen = saved_periods.select(store, ids=period_ids(ids))
        count = saved_periods.forget(store, chosen)
        flash(request, f"{counted(count)} taken off the list. The calendar of "
                       f"{state.backend.name} was not touched: the prices on these nights "
                       "stay as they are there.")
        return back("/prices")

    def removal_plan(store: Store, chosen: list[SavedPeriod],
                     options: dict[str, Any]) -> prices.PricePlan:
        return saved_periods.removal(
            state.backend, store, chosen, today=state.config.today(),
            min_price=state.config.prices.min_price, max_price=state.config.prices.max_price,
            **options)

    @app.post("/prices/periods/remove", dependencies=write)
    def periods_remove(
        request: Request, ids: str = Form(""), price: str = Form(""),
        weekend_price: str = Form(""), min_stay: str = Form(""),
        keep_min_stay: bool = Form(False), store: Store = Depends(get_store),
    ) -> Response:
        """Show what taking these periods out of the calendar would write. Nothing is
        written: the request waits under a token for the typed word."""
        chosen = saved_periods.select(store, ids=period_ids(ids))
        options: dict[str, Any] = {}
        plan = token = problem = None
        try:
            options = dict(
                price=price.strip() or None, weekend_price=weekend_price.strip() or None,
                min_stay=whole(min_stay, "The minimum stay"), keep_min_stay=keep_min_stay)
            plan = removal_plan(store, chosen, options)
        except BackendError:
            raise
        except RentalkitError as exc:
            # Something the fields of this page can put right (a price the platform does
            # not say, say): shown with them, not on a page of its own.
            problem = str(exc)
        now = time.monotonic()
        for old in [t for t, waiting in state.pending_removals.items()
                    if now - waiting.at > PENDING_TTL_SECONDS]:
            del state.pending_removals[old]
        if plan is not None and plan.dates_changed:
            token = pysecrets.token_urlsafe(16)
            state.pending_removals[token] = PendingRemoval(
                at=now, ids=tuple(period.id for period in chosen), options=options,
                periods=tuple(chosen), written=saved_periods.ranges_text(plan.ranges))
        return render(
            request, "prices_remove.html", status_code=400 if problem else 200, chosen=chosen,
            ids=",".join(str(period.id) for period in chosen), plan=plan, token=token,
            problem=problem, given=dict(price=price.strip(), weekend_price=weekend_price.strip(),
                                        min_stay=min_stay.strip(), keep_min_stay=keep_min_stay))

    @app.post("/prices/periods/remove/apply", dependencies=write)
    def periods_remove_apply(request: Request, token: str = Form(...), confirm: str = Form(""),
                             store: Store = Depends(get_store)) -> Response:
        if confirm.strip() != "apply":
            flash(request, "Nothing was changed: type the word apply to confirm.", "warn")
            return back("/prices")
        pending = state.pending_removals.pop(token, None)
        if pending is None or time.monotonic() - pending.at > PENDING_TTL_SECONDS:
            raise RentalkitError("this preview has expired; choose the periods again on the "
                                 "page Prices")
        chosen = store.periods(ids=pending.ids)
        if tuple(chosen) != pending.periods:
            raise RentalkitError("The saved periods have changed since this preview, so "
                                 "nothing was written. Choose them again on the page Prices.")
        # The live calendar is read again just before writing. What is written must be
        # what the preview showed.
        plan = removal_plan(store, chosen, pending.options)
        if saved_periods.ranges_text(plan.ranges) != pending.written:
            raise RentalkitError(
                "What would be written is no longer what this preview showed (the ordinary "
                f"price of {state.backend.name} has changed, or the day), so nothing was "
                "written. Choose the periods again on the page Prices.")
        done = saved_periods.apply_removal(state.backend, store, plan, chosen)
        gone = f"{counted(len(chosen))} taken off the list."
        if done is None:
            flash(request, f"Nothing to change: {state.backend.name} already shows the "
                           f"ordinary price on every night, so nothing was written. {gone}",
                  "warn")
        elif done.verified:
            flash(request, f"{plan.dates_changed} date(s) written and verified. "
                           f"Audit record {done.audit_id}. {gone}")
        else:
            flash(request,
                  f"{state.backend.name} took the {plan.dates_changed} date(s) and applies "
                  f"them in the background: after {done.waited_seconds} s {len(done.unseen)} "
                  "did not show the new values yet. Nothing was refused. Look at the calendar "
                  "again in a few minutes before you write a second time. "
                  f"Audit record {done.audit_id}. {gone}", "warn")
        return back("/prices")

    @app.get("/prices/periods/reuse", dependencies=auth)
    def periods_reuse(
        request: Request, first: str = "", last: str = "", years: str = "",
        raise_pct: str = "", round_to: str = "", show: bool = False,
        store: Store = Depends(get_store),
    ) -> Response:
        """The saved periods as a price file for another span: a download, or with `show`
        the periods and the notes about them on the page. Nothing is changed."""
        start, end = _parse_day(first), _parse_day(last)
        if not start or not end:
            raise RentalkitError("give the first and the last night of the span")
        asked = dict(first=start, last=end, years=whole(years, "The number of years", 1),
                     raise_pct=raise_pct.strip() or "0", round_to=round_to.strip() or "1")
        saved = store.periods()
        result = periods.reuse(
            saved, start, end, years=asked["years"], raise_pct=asked["raise_pct"],
            round_to=asked["round_to"], today=state.config.today(),
            min_price=state.config.prices.min_price, max_price=state.config.prices.max_price)
        nothing = (None if result.periods
                   else periods.nothing_to_reuse(saved, start, end, asked["years"]))
        if show:
            return render(request, "prices.html", **prices_context(
                store, reuse=asked, reused=result, nothing=nothing,
                reuse_query=urlencode(asked)))
        if nothing:
            raise RentalkitError(nothing)
        return Response(
            periods.write_csv(result.periods), media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="prices_{start}_{end}.csv"'})

    # ------------------------------------------------------------ closed nights

    def closed_span(start: str, end: str) -> tuple[date, date]:
        """The nights of a form: a first night, and a last one that may be left out."""
        first = _parse_day(start)
        if first is None:
            raise RentalkitError("give the first night as YYYY-MM-DD")
        last = _parse_day(end) or first
        if end.strip() and _parse_day(end) is None:
            raise RentalkitError("give the last night as YYYY-MM-DD")
        return first, last

    def wanted_change(action: str) -> bool:
        """Whether a form opens nights (True) or blocks them."""
        if action not in ("open", "block"):
            raise RentalkitError("choose open or block")
        return action == "open"

    def pick_links(view: months.View, start: date | None = None, end: date | None = None,
                   **keep: str) -> dict[date, str]:
        """Where each day that can be chosen leads on the page Open & block dates: a
        first click chooses the first night, a second one on that night or a later one
        the last; any other click begins again. Only open and blocked nights from today
        on can be chosen."""
        if not availability.supported(state.backend):
            return {}
        links = {}
        for shown in view.months:
            for week in shown.weeks:
                for day in week:
                    if not day.in_month or day.state not in (months.OPEN, months.BLOCKED):
                        continue
                    if start is not None and end is None and day.day >= start:
                        chosen = {"start": start.isoformat(), "end": day.day.isoformat()}
                    else:
                        chosen = {"start": day.day.isoformat()}
                    query = {**chosen, "month": shown.first.strftime("%Y-%m"), **keep}
                    links[day.day] = f"/calendar/closed?{urlencode(query)}#choose"
        return links

    @app.get("/calendar", dependencies=auth)
    def calendar_page(request: Request, month: str = "", count: str = "",
                      store: Store = Depends(get_store)) -> Response:
        """The calendar month by month: the reserved, blocked and open nights, and the
        stays of each month. The platform is read; nothing is written."""
        today = state.config.today()
        first = months.month_start(month, today)
        try:
            shown = int(count) if count.strip() else months.DEFAULT_MONTHS
        except ValueError:
            raise RentalkitError("count: a number of months") from None
        view = months.month_view(state.backend, store, first, today, shown)
        stays = [stay for month_shown in view.months for stay in month_shown.stays]
        return render(request, "calendar.html", view=view, today=today, count=shown,
                      first=first, earlier=months.add_months(first, -1),
                      later=months.add_months(first, 1), this_month=today.replace(day=1),
                      links=pick_links(view),
                      counts=reservations.stay_counts(store, stays, state.backend.name))

    @app.get("/prices/closed", dependencies=auth)
    def prices_closed_moved(request: Request) -> Response:
        """The page's earlier address, for a bookmark."""
        query = request.url.query
        return back("/calendar/closed" + (f"?{query}" if query else ""))

    @app.get("/calendar/closed", dependencies=auth)
    def prices_closed(request: Request, days: str = "", month: str = "", start: str = "",
                      end: str = "", store: Store = Depends(get_store)) -> Response:
        """Open & block dates: a month to choose the nights on, and the nights that
        cannot be booked, as the calendar shows them now. Nothing is written."""
        today = state.config.today()
        span = check_days(days) if days.strip() else CHECK_DAYS
        found = availability.read(state.backend, store, today,
                                  today + timedelta(days=span - 1))
        first, last = _parse_day(start), _parse_day(end)
        if first is None or (last is not None and last < first):
            last = None
        shown = (months.month_start(month, today) if month.strip()
                 else (first or today).replace(day=1))
        can_change = availability.supported(state.backend)
        picker = months.month_view(state.backend, store, shown, today, 1) if can_change else None
        keep = {"days": str(span)} if days.strip() else {}
        blocked = {night for run in found if run.reason != availability.RESERVED
                   for night in daterange(run.start, run.end)}
        return render(request, "prices_closed.html", runs=found, days=span, today=today,
                      can_change=can_change, plan=None, reserved=availability.RESERVED,
                      openable=sum(run.nights for run in found
                                   if run.reason != availability.RESERVED),
                      picker=picker, start=first, end=last, keep=keep,
                      chosen=set(daterange(first, last or first)) if first else set(),
                      suggested="open" if first in blocked else "block",
                      earlier=months.add_months(shown, -1), later=months.add_months(shown, 1),
                      links=pick_links(picker, first, last, **keep) if picker else {})

    @app.post("/calendar/closed/preview", dependencies=write)
    def prices_closed_preview(request: Request, start: str = Form(""), end: str = Form(""),
                              action: str = Form("open"),
                              store: Store = Depends(get_store)) -> Response:
        """What opening or blocking a span would do. Nothing is changed."""
        first, last = closed_span(start, end)
        plan = availability.make_plan(state.backend, store, first, last,
                                      today=state.config.today(),
                                      available=wanted_change(action))
        return render(request, "prices_closed.html", runs=[], days=CHECK_DAYS,
                      today=state.config.today(), can_change=True, plan=plan, openable=0,
                      reserved=availability.RESERVED)

    @app.post("/calendar/closed/apply", dependencies=write)
    def prices_closed_apply(request: Request, start: str = Form(""), end: str = Form(""),
                            action: str = Form(""), confirm: str = Form(""),
                            store: Store = Depends(get_store)) -> Response:
        available = wanted_change(action)
        if confirm.strip() != action:
            flash(request, f"Nothing was changed: type the word {action} to confirm.", "warn")
            return back("/calendar/closed")
        first, last = closed_span(start, end)
        # The calendar is read again just before the write.
        plan = availability.make_plan(state.backend, store, first, last,
                                      today=state.config.today(), available=available)
        if not plan.nights:
            flash(request, f"Nothing was changed: no night of this span is left to "
                           f"{action}.", "warn")
            return back("/calendar/closed")
        done = availability.apply_plan(state.backend, store, plan)
        flash(request, availability.outcome(state.backend.name, plan, done),
              "ok" if done.verified else "warn")
        return back("/calendar/closed")

    # ------------------------------------------------------------ price history

    def history_span(start: str, end: str) -> tuple[date | None, date | None]:
        first, last = _parse_day(start), _parse_day(end)
        if first and last and last < first:
            raise RentalkitError("the last night is before the first")
        return first, last

    @app.get("/prices/history", dependencies=auth)
    def prices_history(request: Request, start: str = "", end: str = "",
                       store: Store = Depends(get_store)) -> Response:
        """What every night cost and what it cost before, as it is stored. The platform
        is not asked."""
        first, last = history_span(start, end)
        found = price_history.versions(store, state.backend.name, first=first, last=last)
        saved = store.periods(first=first, last=last)
        rows = price_history.changes(found)
        return render(
            request, "prices_history.html", start=first, end=last,
            months=price_history.by_month(found),
            by_period=price_history.by_period(found, saved),
            changes=rows[:HISTORY_CHANGES], changes_total=len(rows),
            versions=len(found), days=CHECK_DAYS, empty=price_history.EMPTY,
            query=urlencode({key: value.isoformat()
                             for key, value in (("start", first), ("end", last)) if value}))

    @app.post("/prices/history/record", dependencies=write)
    def prices_history_record(request: Request, days: str = Form(""),
                              store: Store = Depends(get_store)) -> Response:
        """Read the calendar and keep what it shows. The platform is only read."""
        today = state.config.today()
        done = price_history.record(state.backend, store, today,
                                    today + timedelta(days=check_days(days) - 1))
        flash(request, f"{done.nights} night(s) read from {state.backend.name}: "
                       f"{done.added} new or changed, kept in the price history.")
        return back("/prices/history")

    @app.get("/prices/history/versions.csv", dependencies=auth)
    def prices_history_csv(start: str = "", end: str = "",
                           store: Store = Depends(get_store)) -> Response:
        """Every version of every night, for a spreadsheet."""
        first, last = history_span(start, end)
        found = price_history.versions(store, state.backend.name, first=first, last=last)
        if not found:
            raise RentalkitError("the price history has no night in this span")
        return Response(
            price_history.write_csv(found, store.periods(first=first, last=last)),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="price_history.csv"'})

    @app.get("/prices/history/file", dependencies=auth)
    def prices_history_file(as_of: str = "", start: str = "", end: str = "",
                            store: Store = Depends(get_store)) -> Response:
        """The prices as they were at the end of a day (or as they are, without one), as
        a price file. Nothing is written or changed."""
        first, last = history_span(start, end)
        day = _parse_day(as_of)
        if as_of.strip() and day is None:
            raise RentalkitError("give the day as YYYY-MM-DD")
        when = price_history.moment(day.isoformat() if day else "9999-12-31",
                                    state.config.tz)
        found = price_history.versions(store, state.backend.name, first=first, last=last)
        made = price_history.periods_as_of(found, store.periods(first=first, last=last), when)
        if not made:
            raise RentalkitError("the price history knows no night of this span "
                                 + (f"as of {day}" if day else "yet"))
        name = f"prices_as_of_{day}.csv" if day else "prices_now.csv"
        return Response(
            periods.write_csv(made), media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{name}"'})

    # ---------------------------------------------------------------- documents

    @app.get("/documents", dependencies=auth)
    def documents_page(request: Request, store: Store = Depends(get_store)) -> Response:
        # What could not be had is listed for every backend ever used: after a change of
        # channel manager the earlier misses are still pictures that are not here.
        name = state.backend.name
        # Only where the channel manager passes pictures on is there anything to read
        # again: stored conversations without a reading on record (an earlier version
        # kept no record of what older ones announce), and ended stays never read.
        pictures = state.backend.capabilities().attachments
        return render(request, "documents.html", docs=store.documents(),
                      missed=store.attachments(None, ["missed"]),
                      waiting=len(store.attachments(name, ["pending"])),
                      skipped=len(store.attachments(name, ["skipped"])),
                      unchecked=len(store.unchecked_threads(name)) if pictures else 0,
                      never_read=(documents.never_read(store, name, state.config.today())
                                  if pictures else []),
                      refused=store.refused_threads(name) if pictures else {},
                      refusals=MAX_REFUSALS,
                      # Left out for its size, not for its kind (a video): a document
                      # may be among them, and only the owner can save it.
                      too_large=[row for row in store.attachments(name, ["ignored"])
                                 if not not_kept(row.mime_type)],
                      batch=documents.MAX_RELISTS,
                      docs_dir=state.config.docs_dir, retention=state.config.retention_days)

    def fetched(result: documents.DocSync) -> tuple[str, str]:
        """What a download run did, as one sentence and the kind of notice it is."""
        text = (f"{result.stored} attachment(s) stored, {result.duplicates} already there, "
                f"{len(result.missed)} could not be downloaded")
        if result.failed:
            text += f", {len(result.failed)} failed and will be tried again"
        if result.later:
            text += f", {result.later} wait for the next run"
        if result.discarded:
            text += (f". {result.discarded} file(s) stored earlier were not documents and "
                     "were removed")
        return text + ".", "warn" if result.missed or result.failed else "ok"

    def caught_up(result: documents.DocSync) -> tuple[str, str]:
        """What a run did about the conversations an earlier version stored as text."""
        failed = len(result.earlier_failed)
        waiting = result.earlier_left - failed
        parts = []
        if result.earlier_read:
            parts.append(f"Read {result.earlier_read} earlier conversation(s) again to find "
                         "their attachments.")
        if waiting > 0:
            parts.append(f"{waiting} {'more ' if result.earlier_read else ''}earlier "
                         "conversation(s) are still to be read: press the button again.")
        if failed:
            # Not "at the next press": they come after all the others.
            parts.append(f"{failed} could not be read this time "
                         f"({', '.join(result.earlier_failed)}): they are tried again after "
                         "the others have been read.")
        aside = result.earlier_refused
        if aside:
            parts.append(f"{len(aside)} conversation(s) are put aside, because "
                         f"{state.backend.name} refused them again ({', '.join(aside)}): "
                         "this page names them.")
        return " ".join(parts), "warn" if failed or aside else "ok"

    @app.post("/documents/retry", dependencies=write)
    def documents_retry(request: Request, store: Store = Depends(get_store)) -> Response:
        """Read again the conversations with a picture that could not be had, and try."""
        if not state.sync_lock.acquire(blocking=False):
            flash(request, "A sync is running: try again when it has finished.", "warn")
            return back("/documents")
        try:
            result = documents.sync_documents(state.backend, store, state.vault,
                                              retry_missed=True)
        except AuthError as exc:
            raise unquoted(exc) from None
        finally:
            state.sync_lock.release()
        flash(request, *fetched(result))
        return back("/documents")

    @app.post("/documents/past", dependencies=write)
    def documents_past(request: Request, store: Store = Depends(get_store)) -> Response:
        """What `rentalkit docs sync --past` does, a limited number of conversations at
        a press: read again the ones an earlier version stored as text, then download
        the pictures of earlier stays that are known and not stored."""
        if not state.sync_lock.acquire(blocking=False):
            flash(request, "A sync is running: try again when it has finished.", "warn")
            return back("/documents")
        try:
            result = documents.sync_documents(state.backend, store, state.vault, past=True,
                                              relists=documents.MAX_RELISTS)
        except AuthError as exc:
            raise unquoted(exc) from None
        finally:
            state.sync_lock.release()
        if result.earlier_read or result.earlier_left or result.earlier_refused:
            flash(request, *caught_up(result))
        flash(request, *fetched(result))
        return back("/documents")

    @app.post("/documents/dismiss", dependencies=write)
    def documents_dismiss(request: Request, key: str = Form(...), message: str = Form(""),
                          store: Store = Depends(get_store)) -> Response:
        """The owner has dealt with a picture that could not be downloaded."""
        count = store.dismiss_attachments(key, message_id=message or None)
        flash(request, f"{count} attachment(s) marked as dealt with: no longer reported.")
        return back("/documents")

    @app.get("/documents/{doc_id}/view", dependencies=auth)
    def document_view(doc_id: int, original: bool = False,
                      store: Store = Depends(get_store)) -> Response:
        doc = documents.get_document(store, doc_id)
        data = state.vault.read(doc.path)  # decrypted in memory only, never written out
        ext, mime = doc.ext, doc.mime_type
        if ext in documents.CONVERTED_PICTURES and not original:
            # A browser does not draw this kind: show it as a JPEG made here, in memory.
            converted = documents.as_jpeg(data, ext)
            if converted is not None:
                data, ext, mime = converted, "jpg", "image/jpeg"
        inline = ext in documents.BROWSER_PICTURES or mime == "application/pdf"
        disposition = "inline" if inline else "attachment"
        return Response(
            content=data,
            media_type=mime if inline else "application/octet-stream",
            headers={"Content-Disposition": f'{disposition}; filename="document-{doc.id}.'
                                            f'{ext}"'},
        )

    # ------------------------------------------------------------------- guests

    def guest_from_form(form: Any, base: Guest | None = None) -> Guest:
        values = {name: str(form.get(name) or "").strip() for name in GUEST_FIELDS}
        try:
            return Guest.model_validate({**(base.model_dump() if base else {}), **values})
        except ValueError as exc:
            problems = "; ".join(f"{err['loc'][0]}: {err['msg']}"
                                 for err in getattr(exc, "errors", lambda: [])())
            raise RentalkitError(f"invalid guest data: {problems or exc}") from None

    def reader_problem() -> str | None:
        return None if state.reader is not None else idscan.availability()

    def home_country() -> str:
        """The property's country: the config's, otherwise the one the installed export
        profiles are written for. The guest pages then ask for what an export will need."""
        return state.config.home_country or exports.home_country(state.config.exports_dir)

    @app.get("/guests", dependencies=auth)
    def guests_page(request: Request, month: str = "",
                    store: Store = Depends(get_store)) -> Response:
        month = month or f"{state.config.today():%Y-%m}"
        start, end = exports.month_window(month)
        home = home_country()
        stays = guest_service.stays(store, state.vault, start, end, home)
        # Counted like the sync counts them: without the documents of stays whose
        # guests the retention has erased, which the button does not read either.
        kept_from = guest_service.retention_cutoff(state.config)
        return render(request, "guests.html", month=month, stays=stays,
                      unread=guest_service.unread(store, kept_from),
                      reader_problem=reader_problem(), home_country=home)

    @app.post("/guests/scan", dependencies=write)
    def guests_scan(request: Request, store: Store = Depends(get_store)) -> Response:
        # The page waits for the answer, and reading takes seconds for each document:
        # this press gets the time a sync gets, and the next one goes on.
        result = guest_service.scan_documents(
            store, state.vault, state.document_reader(),
            budget=guest_service.READ_BUDGET_SECONDS,
            kept_from=guest_service.retention_cutoff(state.config))
        flash(request, f"Read {result.documents} document(s): {result.guests_added} guest(s) "
                       f"added, {result.guests_completed} completed, {result.nothing_found} "
                       f"with nothing readable, {result.failed} failed.")
        if result.left:
            flash(request, f"{result.left} more document(s) are still to be read: press the "
                           "button again, or leave them to the next sync.")
        for note in result.notes:
            flash(request, note, "warn")
        return back("/guests")

    def guest_context(store: Store, key: str) -> dict[str, Any]:
        reservation = reservations.resolve(store, key, state.backend.name)
        home = home_country()
        stay = guest_service.stay(store, state.vault, reservation, home)
        docs = store.documents(reservation.key)
        return dict(
            reservation=reservation,
            stay=stay,
            counts=reservations.stay_counts(store, [reservation],
                                            state.backend.name)[reservation.key],
            # How the reading of each document for the guests of this stay ended.
            documents=[(doc, store.document_scan(doc.sha256, reservation.key))
                       for doc in docs],
            reader_problem=reader_problem(),
            countries=sorted((code, name) for code, (_, name) in COUNTRIES.items()),
            country_name=country_name,
            document_types=[kind.value for kind in DocumentType],
            home_country=home,
        )

    @app.get("/guests/{key}", dependencies=auth)
    def guest_page(request: Request, key: str, store: Store = Depends(get_store)) -> Response:
        return render(request, "guest.html", **guest_context(store, key))

    @app.get("/money/{key}", dependencies=auth)
    def money_page(request: Request, key: str, store: Store = Depends(get_store)) -> Response:
        """The money of one stay, from what is stored: no platform is asked."""
        reservation = reservations.resolve(store, key, state.backend.name)
        return render(
            request, "money.html", reservation=reservation,
            counts=reservations.stay_counts(store, [reservation],
                                            state.backend.name)[reservation.key],
            money=money_service.stay_money(store, state.backend, reservation))

    @app.post("/guests/{key}/scan", dependencies=write)
    def guest_scan(request: Request, key: str, store: Store = Depends(get_store)) -> Response:
        reservation = reservations.resolve(store, key, state.backend.name)
        result = guest_service.scan_documents(store, state.vault, state.document_reader(),
                                              res_key=reservation.key, rescan=True)
        flash(request, f"Read {result.documents} document(s) again: {result.guests_added} "
                       f"guest(s) added, {result.guests_completed} completed, "
                       f"{result.nothing_found} with nothing readable, {result.failed} failed.")
        for note in result.notes:
            flash(request, note, "warn")
        return back(f"/guests/{reservation.key}")

    @app.post("/guests/{key}/upload", dependencies=write)
    def guest_upload(request: Request, key: str, files: list[UploadFile] = File(...),
                     store: Store = Depends(get_store)) -> Response:
        reservation = reservations.resolve(store, key, state.backend.name)
        if len(files) > MAX_UPLOAD_FILES:
            raise RentalkitError(f"upload at most {MAX_UPLOAD_FILES} files at a time")
        stored = 0
        for upload in files:
            data = upload.file.read(documents.MAX_UPLOAD_BYTES + 1)
            _, new = documents.add_document(store, state.vault, reservation, data)
            stored += int(new)
        flash(request, f"{stored} document(s) stored encrypted"
                       + (f", {len(files) - stored} already there." if stored < len(files)
                          else "."))
        if reader_problem() is None:
            result = guest_service.scan_documents(store, state.vault, state.document_reader(),
                                                  res_key=reservation.key)
            flash(request, f"Read {result.documents} document(s): {result.guests_added} "
                           f"guest(s) proposed. Check them below.")
        return back(f"/guests/{reservation.key}")

    @app.post("/guests/{key}/add", dependencies=write)
    async def guest_add(request: Request, key: str,
                        store: Store = Depends(get_store)) -> Response:
        form = await request.form()
        reservation = reservations.resolve(store, key, state.backend.name)
        guest = guest_from_form(form)
        try:
            count = min(max(int(str(form.get("count") or "1")), 1), 99)
        except ValueError:
            raise RentalkitError("the number of guests must be a number") from None
        for _ in range(count):
            guest_service.save_guest(store, state.vault, reservation.key, guest)
        flash(request, f"{count} guest(s) added.")
        return back(f"/guests/{reservation.key}")

    @app.post("/guests/{key}/confirm", dependencies=write)
    def guest_confirm(request: Request, key: str, store: Store = Depends(get_store)) -> Response:
        reservation = reservations.resolve(store, key, state.backend.name)
        count = guest_service.confirm_all(store, reservation.key)
        flash(request, f"{count} guest(s) marked as checked.")
        return back(f"/guests/{reservation.key}")

    @app.post("/guests/{key}/{guest_id}/save", dependencies=write)
    async def guest_save(request: Request, key: str, guest_id: int,
                         store: Store = Depends(get_store)) -> Response:
        form = await request.form()
        reservation = reservations.resolve(store, key, state.backend.name)
        current = next((entry for entry in guest_service.entries(store, state.vault,
                                                                 reservation.key)
                        if entry.id == guest_id), None)
        if current is None:
            raise RentalkitError(f"reservation {reservation.key} has no guest with id {guest_id}")
        guest_service.save_guest(store, state.vault, reservation.key,
                                 guest_from_form(form, current.guest), guest_id=guest_id)
        flash(request, "Guest saved and marked as checked.")
        return back(f"/guests/{reservation.key}")

    @app.post("/guests/{key}/{guest_id}/delete", dependencies=write)
    def guest_delete(request: Request, key: str, guest_id: int,
                     store: Store = Depends(get_store)) -> Response:
        reservation = reservations.resolve(store, key, state.backend.name)
        guest_service.remove_guest(store, reservation.key, guest_id)
        flash(request, "Guest removed.")
        return back(f"/guests/{reservation.key}")

    @app.post("/guests/{key}/{guest_id}/lead", dependencies=write)
    def guest_lead(request: Request, key: str, guest_id: int,
                   store: Store = Depends(get_store)) -> Response:
        reservation = reservations.resolve(store, key, state.backend.name)
        guest_service.make_lead(store, reservation.key, guest_id)
        flash(request, "Lead guest changed.")
        return back(f"/guests/{reservation.key}")

    # ------------------------------------------------------------------ exports

    def run_export(store: Store, profile_name: str, month: str, day: str, replace: bool,
                   group: bool) -> exports.ExportResult:
        profile = exports.get_profile(state.config.exports_dir, profile_name)
        missing = exports.empty_values(profile)
        if missing:
            raise RentalkitError(
                f"profile {profile.name} still needs your own {', '.join(missing)}: fill it "
                "in on the Exports page first")
        exports.require_tables(profile)
        if day:
            start = end = _parse_day(day)
        elif month:
            start, end = exports.month_window(month)
        else:
            raise RentalkitError("choose a month or a day")
        assert start and end
        # The country the Guests pages asked the data for, so that a profile which names
        # none writes what those pages show.
        return exports.run_export(
            profile, store, state.vault, start=start, end=end,
            home_country=home_country(), party="group" if group else "family",
            replace=replace)

    @app.get("/exports", dependencies=auth)
    def exports_page(request: Request, store: Store = Depends(get_store)) -> Response:
        profiles, broken = exports.find_profiles(state.config.exports_dir)
        today = state.config.today()
        return render(request, "exports.html", profiles=profiles, broken=broken,
                      todo={p.name: exports.empty_values(p) for p in profiles},
                      missing={p.name: exports.table_problems(p) for p in profiles},
                      written=exports.last_written(store, state.config.tz),
                      exports_dir=state.config.exports_dir,
                      last_month=exports.last_complete_month(today), today=today)

    def some(names: list[str], room: int = 600) -> str:
        """These names in a row, or as many of the first as fit and how many more there
        are. `room` is what the names may take of the session cookie, in bytes; the first
        name is always given."""
        shown: list[str] = []
        for name in names:
            room -= len(json.dumps(name))
            if room < 0 and shown:
                break
            shown.append(name)
        if len(shown) == len(names):
            return ", ".join(names)
        return f"{', '.join(shown)} and {len(names) - len(shown)} more"

    def flash_all(request: Request, notices: list[tuple[str, str]], room: int = 2400) -> None:
        """Show these notices (text, kind), or as many of the first as fit and one that
        counts the rest.

        The notices travel in the session cookie, and a browser drops a cookie beyond 4096
        bytes without a word: the owner would see no notice at all, not even what was
        installed. `room` is what the notices may take of it, in bytes as the cookie
        holds them before it is encoded. Each notice cuts its own lists of names short
        (see `some`), so the first one, which says what was done, always fits.
        """
        for index, (text, kind) in enumerate(notices):
            room -= len(json.dumps(text)) + 30
            if room < 0:
                flash(request, f"{len(notices) - index} more notice(s) about this install do "
                               "not fit on the page. For a bundle this large, `rentalkit "
                               "export install` on the command line prints every notice.",
                      "warn")
                return
            flash(request, text, kind)

    @app.post("/exports/install", dependencies=write)
    def exports_install(request: Request, files: list[UploadFile] = File(...),
                        replace: bool = Form(False)) -> Response:
        """Profiles and code tables handed over in the browser: a zip, or the files."""
        if len(files) > exports.MAX_BUNDLE_FILES:
            raise RentalkitError(f"upload at most {exports.MAX_BUNDLE_FILES} files at a time")
        uploads = []
        total = 0
        for upload in files:
            data = upload.file.read(exports.MAX_BUNDLE_BYTES + 1)
            total += len(data)
            if total > exports.MAX_BUNDLE_BYTES:
                raise RentalkitError("the upload is too large for a profile bundle")
            uploads.append((upload.filename or "", data))
        report = exports.install_files(exports.uploaded_files(uploads),
                                       state.config.exports_dir, replace=replace)
        done = [f"{len(names)} profile(s) {label} ({some(names)})"
                for label, names in (("installed", report.installed),
                                     ("replaced", report.replaced),
                                     ("already there", report.unchanged)) if names]
        done.append(f"{len(report.tables)} code table(s) written")
        notices = [("; ".join(done) + ".", "ok")]
        # Tables that the same profiles read are named together: the tables of a whole
        # bundle under one profile of the owner are one notice, not one for each table.
        readers: dict[tuple[str, ...], list[str]] = {}
        for table, names in report.shared.items():
            readers.setdefault(tuple(names), []).append(table)
        for names, tables in readers.items():
            many = len(tables) > 1
            notices.append((
                f"Code table{'s' if many else ''} {some(tables)} "
                f"{'are' if many else 'is'} also read outside the upload, by "
                f"{some(list(names))}: the new table{'s are' if many else ' is'} now used "
                "there too. If that is not meant, give one of the two tables another file "
                "name and change the `file` line that names it.", "warn"))
        for name, values in report.lost.items():
            notices.append((
                f"Profile {name}: your {some(values)} could not be carried over. Open the "
                "profile file and write it under [values] again.", "warn"))
        for name, values in report.gone.items():
            notices.append((
                f"Profile {name}: what you had for {some(values)} was not carried over, "
                "because the new profile has no value of that name. If it asks for the same "
                "thing under another name, set it there.", "warn"))
        for name, values in report.kept_values.items():
            notices.append((
                f"Profile {name} kept what you had for {some(values)}, where the upload has "
                "another value. If you did not set it yourself, take the uploaded one: open "
                "the profile file and write it under [values].", "warn"))
        if report.kept:
            notices.append((
                f"Kept as they are, because yours differ from the upload: {some(report.kept)}. "
                "Tick \"replace\" to take the uploaded ones; the values you filled in are "
                "carried over.", "warn"))
        flash_all(request, notices)
        return back("/exports")

    @app.post("/exports/value", dependencies=write)
    def exports_value(request: Request, profile: str = Form(...), name: str = Form(...),
                      value: str = Form("")) -> Response:
        found = exports.get_profile(state.config.exports_dir, profile)
        if not value.strip():
            raise RentalkitError(f"write your own {name} first")
        exports.set_value(found.directory / f"{found.name}.toml", name, value)
        flash(request, f"{name} saved in profile {found.name}.")
        return back("/exports")

    @app.post("/exports/preview", dependencies=write)
    def exports_preview(
        request: Request, profile: str = Form(...), month: str = Form(""), day: str = Form(""),
        replace: bool = Form(False), group: bool = Form(False),
        store: Store = Depends(get_store),
    ) -> Response:
        result = run_export(store, profile, month, day, replace, group)
        first = _parse_day(day) or exports.month_window(month)[0]
        # Nothing to export for the month that was asked for: the one before is a click away.
        before = exports.month_before(month) if not day and not result.included else ""
        return render(request, "exports_preview.html", result=result, month=month, day=day,
                      replace=replace, group=group, before=before,
                      guests_month=first.isoformat()[:7])

    @app.post("/exports/download", dependencies=write)
    def exports_download(
        profile: str = Form(...), month: str = Form(""), day: str = Form(""),
        replace: bool = Form(False), group: bool = Form(False), partial: bool = Form(False),
        store: Store = Depends(get_store),
    ) -> Response:
        result = run_export(store, profile, month, day, replace, group)
        if result.problems and not partial:
            raise RentalkitError(f"{len(result.problems)} reservation(s) are not ready: "
                                 "nothing was written")
        if not result.included:
            raise RentalkitError(f"no arrivals to export for {result.period}")
        exports.record_export(result, store)
        media = f"{EXPORT_MEDIA[result.profile.format]}; charset={result.profile.encoding}"
        filename = re.sub(r"[^A-Za-z0-9._-]+", "_", result.filename) or "export"
        return Response(result.content, media_type=media, headers={
            "Content-Disposition": f'attachment; filename="{filename}"'})

    # ---------------------------------------------------------------- knowledge

    @app.get("/knowledge", dependencies=auth)
    def knowledge_page(request: Request, q: str = "",
                       store: Store = Depends(get_store)) -> Response:
        kb, vectors = state.knowledge_base(store)
        return render(
            request, "knowledge.html", q=q, total=len(kb),
            matches=state.similar(store, q, limit=10) if q.strip() else [],
            topics=kb.topics(vectors=vectors)[:20],
            by_meaning=bool(vectors), embeddings_model=state.config.assistant.embeddings_model,
            house_info=state.config.assistant.house_info,
            house_info_found=bool(assistant.house_information(
                state.config.assistant.house_info)),
            destination=assistant.destination(state.config),
        )

    # ------------------------------------------------------------------- ledger

    def ledger_period(year: int, month: str, by: str) -> tuple[ledger.Period, str]:
        """The period a page of the ledger is about: one month, else one year, else the
        current year. With it, the same choice as the query of a link."""
        if by not in ledger.BY:
            raise RentalkitError("by is arrival or departure")
        if month.strip():
            period = ledger.month_period(month)
            return period, urlencode({"month": period.label, "by": by})
        period = ledger.year_period(year) if year else ledger.default_period(state.config)
        return period, urlencode({"year": period.label, "by": by})

    @app.get("/ledger", dependencies=auth)
    def ledger_page(request: Request, year: int = 0, month: str = "", by: str = "arrival",
                    store: Store = Depends(get_store)) -> Response:
        period, query = ledger_period(year, month, by)
        ledger.fill_from_stored(state.backend, store)
        book = ledger.build(store, state.config, period, by=by, backend=state.backend)
        can_read = state.backend.capabilities().invoices
        to_read = len(ledger.pending(store, state.backend.name, period, by=by)[0])
        years = sorted({*ledger.years(store, by=by), period.first.year})
        return render(
            request, "ledger.html", book=book, period=period, by=by, query=query,
            years=years, month=period.label if month.strip() else "", can_read=can_read,
            to_read=to_read, shown=[name for name in ("payout", "cleaning_cost", "left")
                                    if name in book.money_columns],
            coverage=ledger.coverage, unassigned=ledger.unassigned_sentence,
            labels=ledger.LABELS, empty=ledger.no_stay(period, by),
            max_read=ledger.MAX_REFRESH)

    @app.get("/ledger.csv", dependencies=auth)
    def ledger_csv(year: int = 0, month: str = "", by: str = "arrival",
                   store: Store = Depends(get_store)) -> Response:
        period, _ = ledger_period(year, month, by)
        ledger.fill_from_stored(state.backend, store)
        book = ledger.build(store, state.config, period, by=by, backend=state.backend)
        ledger.record_export(store, state.backend.name, book, names=True, where="download")
        name = f"ledger-{period.label}.csv"
        return Response(
            ledger.to_csv(book), media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{name}"',
                     "Cache-Control": "no-store"})

    @app.post("/ledger/refresh", dependencies=write)
    def ledger_refresh(request: Request, year: int = Form(0), month: str = Form(""),
                       by: str = Form("arrival"),
                       store: Store = Depends(get_store)) -> Response:
        """Ask the platform for the money of the stays of the period that have none."""
        period, query = ledger_period(year, month, by)
        url = f"/ledger?{query}"
        if not state.backend.capabilities().invoices:
            flash(request, "Reading the money of the stays is not supported by "
                           f"{state.backend.name}.", "warn")
            return back(url)
        if not state.sync_lock.acquire(blocking=False):
            flash(request, "A sync is running: try again when it has finished.", "warn")
            return back(url)
        try:
            result = ledger.refresh(state.backend, store, period, by=by)
        finally:
            state.sync_lock.release()
        flash(request, " ".join(result.sentences()),
              "warn" if result.failed or result.empty else "ok")
        return back(url)

    # ----------------------------------------------------------------- invoices

    @app.get("/invoices", dependencies=auth)
    def invoices_page(request: Request) -> Response:
        today = state.config.today()
        return render(request, "invoices.html", start=today.replace(month=1, day=1), end=today)

    @app.get("/invoices/export", dependencies=auth)
    def invoices_export(start: str, end: str, by: str = "arrival", fmt: str = "csv",
                        store: Store = Depends(get_store)) -> Response:
        first, last = _parse_day(start), _parse_day(end)
        if not first or not last or by not in ("arrival", "departure"):
            raise RentalkitError("give a start date, an end date and arrival or departure")
        records = invoices.collect(state.backend, store, first, last, by=by)
        name = f"invoices_{first}_{last}"
        if fmt == "json":
            return Response(invoices.to_json(records), media_type="application/json",
                            headers={"Content-Disposition": f'attachment; filename="{name}.json"'})
        buffer = io.StringIO()
        invoices.write_csv(records, buffer)
        return Response(buffer.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})

    # ----------------------------------------------------------------- cleaning

    def cleaning_view(request: Request, store: Store, *, month: str = "", text: str = "",
                      form_month: str = "", source: str = "typed", replace: bool = False,
                      problem: str = "", told: tuple[tuple[str, str], ...] = (),
                      unread: tuple[str, ...] = (), status_code: int = 200) -> Response:
        """The page: the rule, the form with what it holds at the moment, the stored
        statements and the check of one month. An error is a sentence on it, and what the
        owner had typed stays in the form. `told`: what is said above the form, each
        sentence with its kind, "ok" or "warn": a notice is not shown as good news."""
        config = state.config
        statements = store.cleaning_statements()
        chosen = month.strip() or (statements[-1].month if statements else "")
        # Who reads a picture and where it goes for that: on the page before a file is
        # chosen. With the model as the reader and no model switched on, the page says so.
        try:
            where, no_reader = cleaning.where_read(config), ""
        except RentalkitError as exc:
            where, no_reader = "", str(exc)
        result = None
        if chosen:
            try:
                result = cleaning.check(store, config, chosen)
            except RentalkitError as exc:
                if not problem:
                    problem, status_code = str(exc), 400
        return render(
            request, "cleaning.html", status_code=status_code,
            rule=cleaning.rule_in_words(config), where=where, no_reader=no_reader,
            by_model=cleaning.read_by_model(config),
            statements=statements[::-1], result=result,
            summary=cleaning.summary(result) if result else [],
            text=text, form_month=form_month, source=source, replace=replace,
            problem=problem.splitlines(), told=told, unread=unread[:MAX_PIECES_SHOWN],
            unread_more=max(len(unread) - MAX_PIECES_SHOWN, 0),
            shown_amount=cleaning.shown_amount,
            badges={cleaning.OK: "yes", cleaning.DIFFERS: "no", cleaning.NO_STAY: "no"})

    @app.get("/cleaning", dependencies=auth)
    def cleaning_page(request: Request, month: str = "", edit: str = "",
                      store: Store = Depends(get_store)) -> Response:
        """With `edit`: the stored lines of that month in the text box, as `rentalkit
        cleaning show` prints them, to be corrected and saved in their place."""
        if not edit.strip():
            return cleaning_view(request, store, month=month)
        statement = cleaning.stored_statement(store, edit)
        return cleaning_view(
            request, store, month=statement.month, form_month=statement.month,
            text=cleaning.statement_csv(statement.lines, statement.stated_total),
            source=statement.source, replace=True,
            told=((f"The {len(statement.lines)} line(s) stored for {statement.month} are in "
                   "the text box. Correct them, then press Save and check: they take the "
                   "place of the stored statement. Nothing is changed before that.", "ok"),))

    def cleaning_read(request: Request, month: str = Form(""), text: str = Form(""),
                      replace: str = Form(""), source: str = Form("typed"),
                      statement_file: UploadFile | None = File(None),
                      store: Store = Depends(get_store)) -> Response:
        """The lines of a file into the text box. Nothing is stored: a text file may need
        a correction, and what is read of a picture is a proposal."""
        config = state.config
        month = month.strip()
        told: list[tuple[str, str]] = []
        unread: tuple[str, ...] = ()

        def report(lines: int, total: Decimal, stated: Decimal | None, name: str) -> None:
            """How many lines and what total: good news, unless the lines do not add up
            to the statement's own total."""
            said = cleaning.reading_report(lines, total, stated, name, config.currency)
            told.append((said[0], "ok"))
            told.extend((sentence, "ok" if stated == total else "warn")
                        for sentence in said[1:])
        try:
            data = (statement_file.file.read(documents.MAX_UPLOAD_BYTES + 1)
                    if statement_file is not None else b"")
            if not data:
                raise RentalkitError("choose a file first: the lines as CSV, or a picture or "
                                     "a PDF of the statement")
            if len(data) > documents.MAX_UPLOAD_BYTES:
                raise RentalkitError("the file is larger than "
                                     f"{documents.MAX_UPLOAD_BYTES // 1_000_000} MB")
            if cleaning.picture_type(data) is None:
                if len(data) > cleaning.MAX_TEXT_BYTES:
                    raise RentalkitError(
                        f"the file is larger than {cleaning.MAX_TEXT_BYTES // 1000} kB: a "
                        "statement is a few lines of a few words")
                text, not_utf8 = cleaning.decode_text(data)
                source = "csv"
                draft, issues = cleaning.read_statement(
                    text, month=month or None, day_first=config.cleaning.day_first,
                    today=config.today(), currency=config.currency)
                report(len(draft.lines), draft.total, draft.stated_total, draft.month)
                told += [(notice, "warn") for notice in
                         (*([not_utf8] if not_utf8 else []), *draft.notices)]
                told += [(f"Cannot be read yet, {issue}", "warn")
                         for issue in issues[:MAX_PIECES_SHOWN]]
                if len(issues) > MAX_PIECES_SHOWN:
                    told.append((f"And {len(issues) - MAX_PIECES_SHOWN} more row(s) that "
                                 "cannot be read yet.", "warn"))
                told.append(("The lines of the file are in the text box. Nothing is stored "
                             "yet: look them over, then press Save and check.", "ok"))
            else:
                cleaning.where_read(config)  # refuses a model that is off
                reading = cleaning.read_picture(
                    data, config=config, secrets=state.secrets, month=month or None,
                    today=config.today())
                unread = reading.unread
                told.append((f"The picture was read {cleaning.where_read(config, done=True)}. "
                             + ("No copy of it is kept here."
                                if cleaning.read_by_model(config) else "It is not kept."),
                             "ok"))
                if reading.lines:
                    text = cleaning.statement_csv(reading.lines, reading.stated_total)
                    source = "picture"
                    month = month or reading.month
                    report(len(reading.lines), reading.total, reading.stated_total,
                           reading.month)
                    told += [(notice, "warn") for notice in reading.notices]
                    told.append((f"{cleaning.caution(config)} before you press Save and "
                                 "check. Nothing is stored yet.", "warn"))
                else:
                    told.append(("No line of a statement was found in the picture. Type the "
                                 "lines into the text box instead, one for each cleaning, "
                                 "as date, amount, guests, note.", "warn"))
        except RentalkitError as exc:
            return cleaning_view(request, store, text=text, form_month=month, source=source,
                                 replace=replace == "true", problem=str(exc), status_code=400)
        return cleaning_view(request, store, text=text, form_month=month, source=source,
                             replace=replace == "true", told=tuple(told), unread=unread)

    def cleaning_save(request: Request, month: str = Form(""), text: str = Form(""),
                      replace: str = Form(""), source: str = Form("typed"),
                      statement_file: UploadFile | None = File(None),
                      store: Store = Depends(get_store)) -> Response:
        """Store the lines of the text box, then show the check of their month."""
        config = state.config
        try:
            if not text.strip() and statement_file is not None and statement_file.filename:
                # A file is never stored unseen: its lines go through the text box.
                raise RentalkitError("the text box is empty. Press Read the file first: the "
                                     "lines of a file are looked over before they are stored")
            draft = cleaning.parse_statement(
                text, month=month.strip() or None, day_first=config.cleaning.day_first,
                today=config.today(), currency=config.currency)
            stored, replaced = cleaning.save_statement(
                store, config, draft, source=source if source in cleaning.SOURCES else "typed",
                replace=replace == "true")
        except RentalkitError as exc:
            return cleaning_view(request, store, text=text, form_month=month.strip(),
                                 source=source, replace=replace == "true", problem=str(exc),
                                 status_code=400)
        flash(request, f"Stored the statement of {stored.month}"
                       + (", in the place of the one that was stored" if replaced else "")
                       + f": {len(stored.lines)} line(s), {prices.money(stored.total)} "
                         f"{stored.currency} in all.")
        for notice in draft.notices:
            flash(request, notice, "warn")
        return back(f"/cleaning?month={stored.month}")

    # The two forms that may carry a picture of a statement: read into memory only.
    for path, endpoint in (("/cleaning/read", cleaning_read), ("/cleaning/save", cleaning_save)):
        app.router.add_api_route(path, endpoint, methods=["POST"], dependencies=write,
                                 route_class_override=InMemoryUploads)

    @app.post("/cleaning/remove", dependencies=write)
    def cleaning_remove(request: Request, month: str = Form(""),
                        store: Store = Depends(get_store)) -> Response:
        lines = cleaning.remove_statement(store, month)
        flash(request, f"Removed the statement of {cleaning.month_name(month)}: {lines} "
                       "line(s).")
        return back("/cleaning")

    @app.get("/cleaning/check.csv", dependencies=auth)
    def cleaning_check_csv(month: str = "", store: Store = Depends(get_store)) -> Response:
        name = month.strip() or cleaning.latest_month(store)
        if name is None:
            raise RentalkitError("no cleaning statement is stored yet: there is no check "
                                 "to download")
        result = cleaning.check(store, state.config, name)
        return Response(
            cleaning.check_csv(result), media_type="text/csv",
            headers={"Content-Disposition":
                     f'attachment; filename="cleaning-check-{result.month}.csv"'})

    # ------------------------------------------------------------------ backend

    @app.get("/backend", dependencies=auth)
    def backend_page(request: Request, check: bool = False) -> Response:
        status = state.backend.check_auth() if check else None
        return render(request, "backend.html", status=status)

    app.state.web = state
    # Kept for templates that need constants.
    templates.env.globals.update(ReservationStatus=ReservationStatus, Decimal=Decimal)
    return app


# ------------------------------------------------------------------------- serve


def log_report(report: sync_service.SyncReport) -> None:
    """What a scheduled run did, for the log of the process: counts and ids only, and for
    what went wrong the line that says what to do, since this log is all the owner has."""
    level = logging.INFO if report.ok else logging.ERROR
    log.log(level, "scheduled sync %s %s", "ok" if report.ok else "FAILED", report.summary())
    for error in report.errors:
        log.error("sync error: %s", error)
    if report.refused:
        # No error any more, so the run counts as a good one: still said at every run.
        log.warning("%s", report.refused)
    if report.documents_missed:
        log.warning("%s", report.missed_line())


def start_scheduler(state: WebState, every_minutes: int) -> threading.Thread:
    """Run the full sync on an interval in a daemon thread. Logs counts and ids only."""

    def loop() -> None:
        time.sleep(5)
        while True:
            started = time.monotonic()
            try:
                report = state.run_sync()
                if report is None:
                    log.info("scheduled sync skipped: another sync is running")
                else:
                    log_report(report)
            except Exception:  # noqa: BLE001 - the scheduler must survive anything
                log.exception("scheduled sync crashed")
            time.sleep(max(every_minutes * 60 - (time.monotonic() - started), 30))

    thread = threading.Thread(target=loop, name="rentalkit-sync", daemon=True)
    thread.start()
    return thread


def serve(*, host: str, port: int, sync_every_minutes: int = 0, sync_days: int = 30,
          sync_ahead: int | None = None) -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, force=True,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = load_config()
    secrets = default_secrets()
    state = WebState(config, secrets, build_backend(config, secrets))
    state.sync_days, state.sync_ahead = sync_days, sync_ahead
    if not secrets.get(WEB_PASSWORD):
        log.warning("no web password is set: nobody can log in until you run "
                    "`rentalkit web set-password`")
    for warning in config.docs_dir_warnings():
        log.warning(warning)
    app = create_app(state)
    if sync_every_minutes > 0:
        start_scheduler(state, sync_every_minutes)
        log.info("scheduled sync every %s minutes", sync_every_minutes)
    log.info("web interface on http://%s:%s (backend: %s)", host, port, state.backend.name)
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)
