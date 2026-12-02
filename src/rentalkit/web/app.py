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
from ..errors import BackendError, NotSupportedError, RentalkitError
from ..models import ReservationStatus
from ..secrets import SecretStore, default_secrets
from ..services import documents, invoices, messages, prices, reports, reservations
from ..services import sync as sync_service
from ..services.documents import Vault
from ..store import Store
from .auth import WEB_PASSWORD, LoginThrottle, session_secret, verify_password

log = logging.getLogger("rentalkit.web")

HERE = Path(__file__).resolve().parent
PENDING_TTL_SECONDS = 900
MAX_CSV_BYTES = 200_000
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
            return sync_service.sync_all(self.backend, store, self.vault, self.config, days=days)
        finally:
            store.close()
            self.sync_lock.release()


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
            upcoming=reservations.upcoming(store, today, 5),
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
        return dict(
            reservation=reservation,
            thread=thread,
            unread=messages.unread_count(thread),
            documents=store.documents(reservation.key),
            template_names=messages.list_templates(
                messages.template_dirs(state.config.templates_dir)),
        )

    @app.get("/messages/{key}", dependencies=auth)
    def thread_page(request: Request, key: str, store: Store = Depends(get_store)) -> Response:
        return render(request, "thread.html", **thread_context(store, key))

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
        # Capability check now, so the preview never offers a send that cannot work.
        messages.send_message(state.backend, store, context["reservation"], body, deliver=False)
        return render(request, "thread.html", preview=body, **context)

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
