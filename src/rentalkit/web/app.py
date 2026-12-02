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
from ..errors import BackendError, ConfigError, NotSupportedError, RentalkitError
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
from ..store import Store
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
CSP = ("default-src 'none'; style-src 'self'; img-src 'self'; object-src 'self'; "
       "frame-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'self'")


class WebState:
    """What the routes share: configuration, secret store, one backend instance."""

    def __init__(self, config: Config, secrets: SecretStore, backend: RentalBackend) -> None:
        self.config = config
        self.secrets = secrets
        self.backend = backend
        self.sync_lock = threading.Lock()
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

    def run_sync(self, days: int = 30) -> sync_service.SyncReport | None:
        """Full sync, or None when one is already running."""
        if not self.sync_lock.acquire(blocking=False):
            return None
        store = self.open_store()
        try:
            return sync_service.sync_all(self.backend, store, self.vault, self.config,
                                         days=days, reader=self.reader)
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
    templates.env.filters["money"] = lambda v: "" if v is None else f"{v:.2f}"
    templates.env.filters["stamp"] = lambda v: (
        v.astimezone(state.config.tz).strftime("%Y-%m-%d %H:%M") if v else "?"
    )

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
        # Reassign instead of appending in place: the session only saves tracked changes.
        request.session["flash"] = [*request.session.get("flash", []),
                                    {"text": text, "kind": kind}]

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
        return render(
            request,
            "dashboard.html",
            today=today,
            in_house=reservations.in_house(store, today),
            upcoming=[(r, len(store.guests(r.key)))
                      for r in reservations.upcoming(store, today, 5)],
            unread=messages.inbox(store, state.backend.name, unread_only=True),
            missed=store.attachments(state.backend.name, ["missed"]),
            documents=len(store.documents()),
            last_sync=store.get_meta(sync_service.LAST_SYNC_KEY, state.backend.name),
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
        last = _parse_day(end) or today + timedelta(days=365)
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
        return dict(
            reservation=reservation,
            thread=thread,
            unread=messages.unread_count(thread),
            documents=store.documents(reservation.key),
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
        flash(request, f"Message sent through {state.backend.name}.")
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
        return prices.make_plan(state.backend, store, ranges)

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
        audit_id = prices.apply_plan(state.backend, store, plan,
                                     csv_sha256=hashlib.sha256(raw).hexdigest())
        flash(request, f"{plan.dates_changed} date(s) written and verified. "
                       f"Audit record {audit_id}.")
        return back("/prices")

    # ---------------------------------------------------------------- documents

    @app.get("/documents", dependencies=auth)
    def documents_page(request: Request, store: Store = Depends(get_store)) -> Response:
        return render(request, "documents.html", docs=store.documents(),
                      missed=store.attachments(state.backend.name, ["missed"]),
                      docs_dir=state.config.docs_dir, retention=state.config.retention_days)

    @app.get("/documents/{doc_id}/view", dependencies=auth)
    def document_view(doc_id: int, store: Store = Depends(get_store)) -> Response:
        doc = documents.get_document(store, doc_id)
        data = state.vault.read(doc.path)  # decrypted in memory only, never written out
        inline = doc.mime_type.startswith("image/") or doc.mime_type == "application/pdf"
        disposition = "inline" if inline else "attachment"
        return Response(
            content=data,
            media_type=doc.mime_type if inline else "application/octet-stream",
            headers={"Content-Disposition": f'{disposition}; filename="document-{doc.id}.'
                                            f'{doc.ext}"'},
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

    @app.get("/guests", dependencies=auth)
    def guests_page(request: Request, month: str = "",
                    store: Store = Depends(get_store)) -> Response:
        month = month or f"{state.config.today():%Y-%m}"
        start, end = exports.month_window(month)
        stays = guest_service.stays(store, state.vault, start, end, state.config.home_country)
        unread = [d for d in store.documents() if store.document_scan(d.sha256) is None]
        return render(request, "guests.html", month=month, stays=stays, unread=len(unread),
                      reader_problem=reader_problem(), home_country=state.config.home_country)

    @app.post("/guests/scan", dependencies=write)
    def guests_scan(request: Request, store: Store = Depends(get_store)) -> Response:
        result = guest_service.scan_documents(store, state.vault, state.document_reader())
        flash(request, f"Read {result.documents} document(s): {result.guests_added} guest(s) "
                       f"added, {result.guests_completed} completed, {result.nothing_found} "
                       f"with nothing readable, {result.failed} failed.")
        for note in result.notes:
            flash(request, note, "warn")
        return back("/guests")

    def guest_context(store: Store, key: str) -> dict[str, Any]:
        reservation = reservations.resolve(store, key, state.backend.name)
        stay = guest_service.stay(store, state.vault, reservation, state.config.home_country)
        docs = store.documents(reservation.key)
        return dict(
            reservation=reservation,
            stay=stay,
            documents=[(doc, store.document_scan(doc.sha256)) for doc in docs],
            reader_problem=reader_problem(),
            countries=sorted((code, name) for code, (_, name) in COUNTRIES.items()),
            country_name=country_name,
            document_types=[kind.value for kind in DocumentType],
            home_country=state.config.home_country,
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

    def export_profiles() -> tuple[list[exports.Profile], list[str]]:
        """The usable profiles, and what is wrong with the others."""
        good: list[exports.Profile] = []
        broken: list[str] = []
        directory = state.config.exports_dir
        for path in sorted(directory.glob("*.toml")) if directory.is_dir() else []:
            try:
                good.append(exports.load_profile(path))
            except ConfigError as exc:
                broken.append(str(exc))
        return good, broken

    def run_export(store: Store, profile_name: str, month: str, day: str, replace: bool,
                   group: bool) -> exports.ExportResult:
        profile = exports.get_profile(state.config.exports_dir, profile_name)
        if day:
            start = end = _parse_day(day)
        elif month:
            start, end = exports.month_window(month)
        else:
            raise RentalkitError("choose a month or a day")
        assert start and end
        return exports.run_export(
            profile, store, state.vault, start=start, end=end,
            home_country=state.config.home_country, party="group" if group else "family",
            replace=replace)

    @app.get("/exports", dependencies=auth)
    def exports_page(request: Request) -> Response:
        profiles, broken = export_profiles()
        today = state.config.today()
        return render(request, "exports.html", profiles=profiles, broken=broken,
                      exports_dir=state.config.exports_dir, month=f"{today:%Y-%m}",
                      today=today)

    @app.post("/exports/preview", dependencies=write)
    def exports_preview(
        request: Request, profile: str = Form(...), month: str = Form(""), day: str = Form(""),
        replace: bool = Form(False), group: bool = Form(False),
        store: Store = Depends(get_store),
    ) -> Response:
        result = run_export(store, profile, month, day, replace, group)
        return render(request, "exports_preview.html", result=result, month=month, day=day,
                      replace=replace, group=group)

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
                    level = logging.INFO if report.ok else logging.ERROR
                    log.log(level, "scheduled sync %s %s", "ok" if report.ok else "FAILED",
                            report.summary())
                    for error in report.errors:
                        log.error("sync error: %s", error)
                    if report.documents_missed:
                        log.warning("missed attachments (message ids): %s",
                                    ", ".join(report.documents_missed))
            except Exception:  # noqa: BLE001 - the scheduler must survive anything
                log.exception("scheduled sync crashed")
            time.sleep(max(every_minutes * 60 - (time.monotonic() - started), 30))

    thread = threading.Thread(target=loop, name="rentalkit-sync", daemon=True)
    thread.start()
    return thread


def serve(*, host: str, port: int, sync_every_minutes: int = 0) -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, force=True,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = load_config()
    secrets = default_secrets()
    state = WebState(config, secrets, build_backend(config, secrets))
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
