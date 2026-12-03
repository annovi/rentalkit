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
import threading
import time
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from ..backends.base import RentalBackend
from ..backends.factory import build_backend
from ..config import Config, load_config
from ..countries import COUNTRIES, country_name
from ..errors import (
    AuthError,
    BackendError,
    NotSupportedError,
    RateLimitError,
    RentalkitError,
)
from ..models import DocumentType, Guest, ReservationStatus
from ..secrets import SecretStore, default_secrets
from ..services import (
    assistant,
    documents,
    exports,
    idscan,
    invoices,
    knowledge,
    messages,
    prices,
    reports,
    reservations,
)
from ..services import guests as guest_service
from ..services import sync as sync_service
from ..services.documents import Vault
from ..store import MAX_REFUSALS, Store, not_kept
from .auth import WEB_PASSWORD, LoginThrottle, session_secret, verify_password

log = logging.getLogger("rentalkit.web")

HERE = Path(__file__).resolve().parent
PENDING_TTL_SECONDS = 900
MAX_CSV_BYTES = 200_000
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

    # -------------------------------------------------------------------- login

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> PlainTextResponse:
        return PlainTextResponse("ok")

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
        return render(
            request,
            "dashboard.html",
            today=today,
            in_house=reservations.in_house(store, today),
            upcoming=[(r, len(store.guests(r.key)))
                      for r in reservations.upcoming(store, today, 5)],
            unread=messages.inbox(store, state.backend.name, unread_only=True),
            missed=store.attachments(state.backend.name, ["missed"]),
            waiting=len(store.attachments(state.backend.name, ["pending"])),
            documents=len(store.documents()),
            last_sync=store.get_meta(sync_service.LAST_SYNC_KEY, state.backend.name),
            last_error=last_error,
            warnings=state.config.docs_dir_warnings(),
        )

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
                      show_all=show_all, today=today)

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
        except (AuthError, RateLimitError, NotSupportedError):
            raise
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

    @app.get("/prices", dependencies=auth)
    def prices_page(request: Request, start: str = "", end: str = "") -> Response:
        calendar = None
        first, last = _parse_day(start), _parse_day(end)
        if first and last:
            if (last - first).days > 400:
                raise RentalkitError("choose a span of at most 400 days")
            calendar = state.backend.get_calendar(first, last)
        return render(request, "prices.html", calendar=calendar, start=first, end=last,
                      guards=state.config.prices)

    def read_plan(raw: bytes, store: Store) -> prices.PricePlan:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise RentalkitError("the file is not UTF-8") from None
        ranges = prices.parse_price_csv(
            text, today=state.config.today(), min_price=state.config.prices.min_price,
            max_price=state.config.prices.max_price)
        return prices.make_plan(state.backend, store, ranges, today=state.config.today())

    @app.post("/prices/preview", dependencies=write)
    def prices_preview(request: Request, csv_file: UploadFile = File(...),
                       store: Store = Depends(get_store)) -> Response:
        raw = csv_file.file.read(MAX_CSV_BYTES + 1)
        if len(raw) > MAX_CSV_BYTES:
            raise RentalkitError("the CSV file is too large")
        plan = read_plan(raw, store)
        now = time.monotonic()
        for token in [t for t, (at, _) in state.pending_prices.items()
                      if now - at > PENDING_TTL_SECONDS]:
            del state.pending_prices[token]
        token = pysecrets.token_urlsafe(16)
        state.pending_prices[token] = (now, raw)
        return render(request, "prices_preview.html", plan=plan, token=token)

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
        plan = read_plan(raw, store)  # re-read the live calendar just before writing
        if plan.dates_changed == 0:
            flash(request, "Nothing to change.", "warn")
            return back("/prices")
        done = prices.apply_plan(state.backend, store, plan,
                                 csv_sha256=hashlib.sha256(raw).hexdigest())
        if done.verified:
            flash(request, f"{plan.dates_changed} date(s) written and verified. "
                           f"Audit record {done.audit_id}.")
        else:
            flash(request,
                  f"{state.backend.name} took the {plan.dates_changed} date(s) and applies "
                  f"them in the background: after {done.waited_seconds} s {len(done.unseen)} "
                  "did not show the new values yet. Nothing was refused. Look at the calendar "
                  "again in a few minutes before you write a second time. "
                  f"Audit record {done.audit_id}.", "warn")
        return back("/prices")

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
            parts.append(f"{failed} could not be read this time "
                         f"({', '.join(result.earlier_failed)}): they are tried again at the "
                         "next press.")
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
