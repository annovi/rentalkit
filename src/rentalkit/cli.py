"""Command line. Thin: parse arguments, call a service, print the result."""

from __future__ import annotations

import csv
import functools
import hashlib
import logging
import subprocess
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from .backends.base import RentalBackend
from .backends.factory import build_backend
from .config import BACKENDS, Config, config_path, load_config, write_default_config
from .countries import country_name
from .errors import RentalkitError
from .models import DocumentType, Guest, Reservation, ReservationStatus, Sender
from .secrets import ANTHROPIC_KEY, SecretStore, default_secrets
from .services import (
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
from .services import guests as guest_service
from .services import sync as sync_service
from .services.documents import Vault
from .store import Store

app = typer.Typer(no_args_is_help=True, add_completion=False,
                  help="Short-term rental toolkit on top of a channel-manager API.")
auth_app = typer.Typer(no_args_is_help=True, help="Credentials.")
backend_app = typer.Typer(no_args_is_help=True, help="The active backend.")
config_app = typer.Typer(no_args_is_help=True, help="Configuration file.")
reservations_app = typer.Typer(no_args_is_help=True, help="Reservations.")
report_app = typer.Typer(no_args_is_help=True, help="Reports.")
prices_app = typer.Typer(no_args_is_help=True, help="Calendar prices.")
messages_app = typer.Typer(no_args_is_help=True, help="Guest messages.")
docs_app = typer.Typer(no_args_is_help=True, help="Guest documents (encrypted).")
guests_app = typer.Typer(no_args_is_help=True, help="Guest register (encrypted).")
export_app = typer.Typer(no_args_is_help=True, help="Files for authorities, from profiles.")
kb_app = typer.Typer(no_args_is_help=True,
                     help="Knowledge base: past guest questions and your answers.")
assistant_app = typer.Typer(no_args_is_help=True,
                            help="Reply suggestions. Drafts only: nothing is ever sent.")
invoices_app = typer.Typer(no_args_is_help=True, help="Invoice data.")
web_app = typer.Typer(no_args_is_help=True, help="Web interface.")
for name, sub in (
    ("auth", auth_app), ("backend", backend_app), ("config", config_app),
    ("reservations", reservations_app), ("report", report_app), ("prices", prices_app),
    ("messages", messages_app), ("docs", docs_app), ("guests", guests_app),
    ("export", export_app), ("kb", kb_app), ("assistant", assistant_app),
    ("invoices", invoices_app), ("web", web_app),
):
    app.add_typer(sub, name=name)

out = Console()
err = Console(stderr=True)


def guarded[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Report expected failures as one line instead of a stack trace."""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return fn(*args, **kwargs)
        except RentalkitError as exc:
            err.print(f"[bold red]error:[/bold red] {escape(str(exc))}")
            raise typer.Exit(1) from None

    return wrapper


class Ctx:
    """Everything a command needs, built lazily."""

    def __init__(self) -> None:
        self.config: Config = load_config()
        self.secrets: SecretStore = default_secrets()
        self._store: Store | None = None
        self._backends: dict[str, RentalBackend] = {}

    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = Store(self.config.db_path)
        return self._store

    def backend(self, name: str | None = None) -> RentalBackend:
        name = name or self.config.backend
        if name not in self._backends:
            self._backends[name] = build_backend(self.config, self.secrets, name)
        return self._backends[name]

    @property
    def vault(self) -> Vault:
        return Vault(self.config.docs_dir, self.secrets)


@app.callback()
def _main(verbose: bool = typer.Option(False, "--verbose", "-v", help="Debug logging.")) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)


def _day(value: str | None, option: str) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise typer.BadParameter(f"{option} must be YYYY-MM-DD") from None


def _money(value: Any) -> str:
    return "" if value is None else f"{value:.2f}"


# --------------------------------------------------------------------------- auth


@auth_app.command("setup")
@guarded
def auth_setup(
    backend: str = typer.Option(None, "--backend", help=f"One of: {', '.join(BACKENDS)}."),
) -> None:
    """Ask for the backend's credentials and store them in the secret store."""
    ctx = Ctx()
    target = ctx.backend(backend)
    values = {
        f.key: typer.prompt(f.label, hide_input=f.secret) for f in target.credential_fields()
    }
    target.login(values)
    out.print(f"[green]Credentials for {target.name} stored.[/green]")
    table = Table(title="Units visible with these credentials")
    for column in ("unit id", "property id", "name", "currency"):
        table.add_column(column)
    for unit in target.list_units():
        table.add_row(unit.id, unit.property_id or "", escape(unit.name), unit.currency or "")
    out.print(table)
    out.print(f"Copy the ids into the [{target.name}] section of {config_path()}.")


@auth_app.command("status")
@guarded
def auth_status() -> None:
    """Credential health and remaining rate-limit budget."""
    ctx = Ctx()
    status = ctx.backend().check_auth()
    table = Table(show_header=False, title=f"{status.backend} credentials")
    table.add_row("valid", "[green]yes[/green]" if status.ok else "[red]no[/red]")
    table.add_row("detail", escape(status.detail))
    if status.scopes:
        table.add_row("scopes", ", ".join(status.scopes))
    if status.token_expires_in_seconds:
        table.add_row("token expires in", f"{status.token_expires_in_seconds // 60} min")
    if status.rate_limit and status.rate_limit.remaining is not None:
        limit = status.rate_limit
        text = f"{limit.remaining}" + (f" of {limit.limit}" if limit.limit else "")
        table.add_row("rate limit left", f"{text} {limit.window}".strip())
    out.print(table)
    if not status.ok:
        raise typer.Exit(1)


# ------------------------------------------------------------------------ backend


@backend_app.command("info")
@guarded
def backend_info() -> None:
    """The active backend and what it can do."""
    ctx = Ctx()
    backend = ctx.backend()
    caps = backend.capabilities()
    table = Table(title=f"Active backend: {backend.name}")
    table.add_column("capability")
    table.add_column("supported")
    table.add_column("note")
    for name in ("set_prices", "set_min_stay", "read_messages", "send_messages", "mark_read",
                 "attachments", "invoices", "guest_country"):
        supported = getattr(caps, name)
        mark = "[green]yes[/green]" if supported else "[red]no[/red]"
        table.add_row(name, mark, escape(caps.notes.get(name, "")))
    out.print(table)
    for key in ("general", "auth"):
        if key in caps.notes:
            out.print(f"[dim]{key}:[/dim] {escape(caps.notes[key])}")


# ------------------------------------------------------------------------- config


@config_app.command("init")
@guarded
def config_init() -> None:
    """Write a default config file."""
    out.print(f"Wrote {write_default_config()}")


@config_app.command("show")
@guarded
def config_show() -> None:
    """Print the effective configuration (it holds no secrets)."""
    ctx = Ctx()
    out.print(f"[dim]{config_path()}[/dim]")
    out.print_json(ctx.config.model_dump_json())
    for warning in ctx.config.docs_dir_warnings():
        err.print(f"[yellow]warning:[/yellow] {warning}")


# ------------------------------------------------------------------- reservations


def _reservation_table(rows: list[Reservation], title: str) -> Table:
    table = Table(title=title)
    for column in ("code", "id", "status", "arrival", "departure", "nights", "guests", "guest",
                   "country", "total"):
        table.add_column(column)
    for r in rows:
        table.add_row(
            r.airbnb_code or "", r.backend_id, r.status.value, r.arrival.isoformat(),
            r.departure.isoformat(), str(r.nights), str(r.guests), escape(r.guest_name),
            r.guest_country or "", _money(r.total_price),
        )
    return table


@reservations_app.command("sync")
@guarded
def reservations_sync(
    from_: str = typer.Option(None, "--from", help="YYYY-MM-DD (default: 12 months back)."),
    to: str = typer.Option(None, "--to", help="YYYY-MM-DD (default: 12 months ahead)."),
) -> None:
    """Pull reservations into the local cache."""
    ctx = Ctx()
    start, end = reservations.default_window(ctx.config.today())
    start = _day(from_, "--from") or start
    end = _day(to, "--to") or end
    count = reservations.sync_reservations(ctx.backend(), ctx.store, start, end)
    out.print(f"Synced {count} reservation(s) from {ctx.backend().name} ({start} .. {end}).")


@reservations_app.command("list")
@guarded
def reservations_list(
    from_: str = typer.Option(None, "--from", help="Arrival on or after, YYYY-MM-DD."),
    to: str = typer.Option(None, "--to", help="Arrival on or before, YYYY-MM-DD."),
    status: ReservationStatus = typer.Option(None, "--status", help="Only this status."),
    all_: bool = typer.Option(False, "--all", help="Include cancelled and blocked."),
    as_csv: bool = typer.Option(False, "--csv", help="CSV on standard output."),
) -> None:
    """List cached reservations (confirmed and requests unless told otherwise)."""
    ctx = Ctx()
    statuses: tuple[ReservationStatus, ...] | None = reservations.ACTIVE
    if status is not None:
        statuses = (status,)
    elif all_:
        statuses = None
    rows = reservations.list_reservations(
        ctx.store, _day(from_, "--from"), _day(to, "--to"), statuses=statuses
    )
    if as_csv:
        writer = csv.writer(sys.stdout)
        writer.writerow(["code", "backend", "backend_id", "status", "arrival", "departure",
                         "nights", "adults", "children", "guest_name", "guest_country",
                         "total_price", "currency"])
        for r in rows:
            writer.writerow([r.airbnb_code or "", r.backend, r.backend_id, r.status.value,
                             r.arrival, r.departure, r.nights, r.adults, r.children,
                             r.guest_name, r.guest_country or "", _money(r.total_price),
                             r.currency])
        return
    out.print(_reservation_table(rows, f"{len(rows)} reservation(s)"))


@reservations_app.command("upcoming")
@guarded
def reservations_upcoming(limit: int = typer.Option(10, "--limit")) -> None:
    """The next arrivals with their guest count."""
    ctx = Ctx()
    rows = reservations.upcoming(ctx.store, ctx.config.today(), limit)
    out.print(_reservation_table(rows, "Next arrivals"))


# ------------------------------------------------------------------------- report


@report_app.command("monthly")
@guarded
def report_monthly(
    year: int = typer.Option(..., "--year"),
    by_country: bool = typer.Option(False, "--by-country"),
    as_csv: bool = typer.Option(False, "--csv", help="CSV on standard output."),
) -> None:
    """People per month: bookings, arrivals, nights, guest-nights, occupancy."""
    ctx = Ctx()
    start, end = reports.report_window(year)
    report = reports.monthly_report(
        ctx.store.reservations(start=start, end=end, by="overlap"), year
    )
    columns = ["month", "bookings", "arrivals", "nights", "guest_nights", "occupancy_pct"]
    countries = report.countries if by_country else []
    for code in countries:
        columns += [f"arrivals_{code}", f"guest_nights_{code}"]
    lines: list[list[str]] = []
    for row in [*report.months, report.total]:
        line = [row.label, str(row.bookings), str(row.arrivals), str(row.nights),
                str(row.guest_nights), str(row.occupancy_pct)]
        for code in countries:
            stats = row.by_country.get(code)
            line += [str(stats.arrivals if stats else 0), str(stats.guest_nights if stats else 0)]
        lines.append(line)
    if as_csv:
        writer = csv.writer(sys.stdout)
        writer.writerow(columns)
        writer.writerows(lines)
        return
    table = Table(title=f"Guests per month, {year} (adults + children, infants not counted)")
    for column in columns:
        table.add_column(column, justify="left" if column == "month" else "right")
    for index, line in enumerate(lines):
        table.add_row(*line, end_section=index == len(lines) - 2)
    out.print(table)


# ------------------------------------------------------------------------- prices


def _print_plan(plan: prices.PricePlan) -> None:
    table = Table(title="Price changes")
    for column in ("from", "to", "nights", "old price", "new price", "change", "old min stay",
                   "new min stay"):
        table.add_column(column, justify="right")
    for row in plan.rows:
        pct = row.change_pct
        change = "" if pct is None else f"{pct:+}%"
        if not row.changed:
            change = "same"
        table.add_row(
            row.start.isoformat(), row.end.isoformat(), str(row.dates), _money(row.old_price),
            _money(row.new_price), change,
            "" if row.old_min_stay is None else str(row.old_min_stay),
            "unchanged" if row.new_min_stay is None else str(row.new_min_stay),
            style=None if row.changed else "dim",
        )
    out.print(table)
    out.print(f"{plan.dates_changed} of {plan.dates_total} date(s) would change.")
    for warning in plan.warnings:
        err.print(f"[yellow]warning:[/yellow] {escape(warning)}")


@prices_app.command("push")
@guarded
def prices_push(
    csv_file: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True),
    apply: bool = typer.Option(False, "--apply", help="Really write. Default is a dry run."),
) -> None:
    """Show what a price CSV would change; write it only with --apply."""
    ctx = Ctx()
    raw = csv_file.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RentalkitError(f"{csv_file} is not UTF-8") from None
    ranges = prices.parse_price_csv(
        text, today=ctx.config.today(), min_price=ctx.config.prices.min_price,
        max_price=ctx.config.prices.max_price,
    )
    backend = ctx.backend()
    plan = prices.make_plan(backend, ctx.store, ranges)
    _print_plan(plan)
    if not apply:
        out.print("[bold]Dry run:[/bold] nothing was changed. Re-run with --apply to push.")
        return
    if plan.dates_changed == 0:
        out.print("Nothing to change.")
        return
    answer = typer.prompt(
        f"Type 'apply' to push {plan.dates_changed} changed date(s) to {backend.name}"
    )
    if answer.strip() != "apply":
        out.print("Cancelled: nothing was changed.")
        raise typer.Exit(1)
    audit_id = prices.apply_plan(backend, ctx.store, plan,
                                 csv_sha256=hashlib.sha256(raw).hexdigest())
    out.print(f"[green]Prices written and verified on every date.[/green] Audit record "
              f"{audit_id}.")


@prices_app.command("show")
@guarded
def prices_show(
    from_: str = typer.Option(..., "--from", help="YYYY-MM-DD."),
    to: str = typer.Option(..., "--to", help="YYYY-MM-DD."),
) -> None:
    """The live calendar: price, min stay and availability per date."""
    ctx = Ctx()
    start, end = _day(from_, "--from"), _day(to, "--to")
    assert start and end
    table = Table(title=f"Calendar on {ctx.backend().name}")
    for column in ("date", "price", "min stay", "available"):
        table.add_column(column, justify="right")
    for day in ctx.backend().get_calendar(start, end):
        available = "" if day.available is None else ("yes" if day.available else "no")
        table.add_row(day.day.isoformat(), _money(day.price),
                      "" if day.min_stay is None else str(day.min_stay), available)
    out.print(table)


# ----------------------------------------------------------------------- messages


def _stamp(ctx: Ctx, message: Any) -> str:
    if message.sent_at is None:
        return "?"
    return message.sent_at.astimezone(ctx.config.tz).strftime("%Y-%m-%d %H:%M")


def _print_doc_sync(result: documents.DocSync) -> None:
    out.print(f"Documents: {result.stored} stored, {result.duplicates} duplicate(s), "
              f"{len(result.failed)} failed (will retry).")
    if result.missed:
        err.print(f"[yellow]warning:[/yellow] {len(result.missed)} attachment(s) missed "
                  f"(link expired). Message ids: {', '.join(result.missed)}")


@messages_app.command("sync")
@guarded
def messages_sync(
    days: int = typer.Option(60, "--days", help="Arrival within this many days of today."),
) -> None:
    """Pull message threads, then download any new attachment."""
    ctx = Ctx()
    backend = ctx.backend()
    result = messages.sync_messages(backend, ctx.store, today=ctx.config.today(), days=days)
    out.print(f"Synced {result.threads} thread(s), {result.new_messages} new message(s).")
    if result.failed:
        err.print(f"[yellow]warning:[/yellow] {len(result.failed)} thread(s) failed: "
                  f"{', '.join(result.failed)}")
    if backend.capabilities().attachments:
        _print_doc_sync(documents.sync_documents(backend, ctx.store, ctx.vault,
                                                 fresh=result.fresh_attachments))
    else:
        out.print(f"[dim]Documents skipped: downloading guest attachments is not supported by "
                  f"{backend.name}.[/dim]")


@messages_app.command("inbox")
@guarded
def messages_inbox(unread: bool = typer.Option(False, "--unread")) -> None:
    """Threads, newest first."""
    ctx = Ctx()
    table = Table(title="Inbox")
    for column in ("reservation", "guest", "stay", "unread", "last message", "preview"):
        table.add_column(column)
    for summary in messages.inbox(ctx.store, ctx.config.backend, unread_only=unread):
        res = summary.reservation
        who = "guest" if summary.last.sender is Sender.guest else summary.last.sender.value
        table.add_row(
            summary.res_key,
            escape(res.guest_name) if res else "",
            f"{res.arrival} .. {res.departure}" if res else "",
            str(summary.unread) if summary.unread else "",
            f"{_stamp(ctx, summary.last)} ({who})",
            escape(summary.preview),
        )
    out.print(table)


@messages_app.command("show")
@guarded
def messages_show(
    reservation: str = typer.Argument(..., help="Backend id or Airbnb code."),
) -> None:
    """Print a thread in time order."""
    ctx = Ctx()
    res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
    out.print(f"[bold]{escape(res.guest_name)}[/bold]  {res.arrival} .. {res.departure}  "
              f"({res.key})")
    for message in ctx.store.thread(res.key, ctx.config.backend):
        colour = {"guest": "cyan", "host": "green"}.get(message.sender.value, "dim")
        out.print(f"[{colour}]{_stamp(ctx, message)} {message.sender.value}[/{colour}]")
        out.print(escape(message.body), highlight=False)
        out.print()


@messages_app.command("templates")
@guarded
def messages_templates() -> None:
    """List the message templates."""
    ctx = Ctx()
    for name in messages.list_templates(messages.template_dirs(ctx.config.templates_dir)):
        out.print(name)


@messages_app.command("send")
@guarded
def messages_send(
    reservation: str = typer.Argument(..., help="Backend id or Airbnb code."),
    text: str = typer.Option(None, "--text", help="Free text."),
    template: str = typer.Option(None, "--template", help="Template name."),
    send: bool = typer.Option(False, "--send", help="Really deliver. Default is a preview."),
) -> None:
    """Render a reply; deliver it only with --send."""
    if (text is None) == (template is None):
        raise typer.BadParameter("give exactly one of --text or --template")
    ctx = Ctx()
    res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
    body = text if text is not None else messages.render_template(
        template, res, messages.template_dirs(ctx.config.templates_dir)
    )
    out.print(Panel(escape(body.strip()), title=f"To {escape(res.guest_name)} ({res.key})"))
    sent = messages.send_message(ctx.backend(), ctx.store, res, body, deliver=send)
    if sent:
        out.print(f"[green]Sent through {ctx.backend().name}.[/green]")
    else:
        out.print("[bold]Preview only:[/bold] nothing was sent. Re-run with --send to deliver.")


@messages_app.command("mark-read")
@guarded
def messages_mark_read(reservation: str = typer.Argument(...)) -> None:
    """Mark a thread read (on the platform when it supports that, otherwise locally)."""
    ctx = Ctx()
    res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
    where = messages.mark_read(ctx.backend(), ctx.store, res)
    if where == "remote":
        out.print(f"Thread {res.key} marked read on {ctx.backend().name}.")
    else:
        out.print(f"Thread {res.key} marked read locally "
                  f"({ctx.backend().name} cannot mark messages read).")


# --------------------------------------------------------------------------- docs


@docs_app.command("sync")
@guarded
def docs_sync(
    retry_missed: bool = typer.Option(False, "--retry-missed",
                                      help="Try expired items again."),
) -> None:
    """Download every attachment not stored yet."""
    ctx = Ctx()
    for warning in ctx.config.docs_dir_warnings():
        err.print(f"[yellow]warning:[/yellow] {warning}")
    _print_doc_sync(documents.sync_documents(ctx.backend(), ctx.store, ctx.vault,
                                             retry_missed=retry_missed))


@docs_app.command("list")
@guarded
def docs_list(reservation: str = typer.Option(None, "--reservation")) -> None:
    """Stored documents."""
    ctx = Ctx()
    key = None
    if reservation:
        key = reservations.resolve(ctx.store, reservation, ctx.config.backend).key
    table = Table(title=f"Documents in {ctx.config.docs_dir}")
    for column in ("id", "reservation", "type", "size", "downloaded", "message"):
        table.add_column(column)
    for doc in ctx.store.documents(key):
        table.add_row(str(doc.id), doc.res_key, doc.ext, f"{doc.size / 1024:.0f} kB",
                      doc.downloaded_at.strftime("%Y-%m-%d %H:%M"), doc.message_id)
    out.print(table)


@docs_app.command("open")
@guarded
def docs_open(doc_id: int = typer.Argument(...)) -> None:
    """Decrypt a document to a temporary file, open it, then remove the copy."""
    ctx = Ctx()
    with documents.decrypted_copy(ctx.store, ctx.vault, doc_id) as path:
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.run([opener, str(path)], check=False)
        typer.prompt("Press Enter to remove the decrypted copy", default="", show_default=False)
    out.print("Decrypted copy removed.")


@docs_app.command("purge")
@guarded
def docs_purge(
    older_than: int = typer.Option(None, "--older-than", metavar="DAYS",
                                   help="Days after departure. Default: retention_days."),
    apply: bool = typer.Option(False, "--apply", help="Really delete. Default is a dry run."),
) -> None:
    """Delete the documents (files and database rows) of stays that ended over DAYS ago."""
    ctx = Ctx()
    days = older_than if older_than is not None else ctx.config.retention_days
    if not days:
        raise RentalkitError("give --older-than DAYS (retention_days is 0 in the config)")
    old = documents.purge(ctx.store, ctx.vault, older_than_days=days, apply=apply)
    verb = "Deleted" if apply else "Would delete"
    out.print(f"{verb} {len(old)} document(s) of stays that ended more than {days} day(s) "
              f"ago: {', '.join(str(d.id) for d in old) or 'none'}")
    if not apply:
        out.print("[bold]Dry run:[/bold] nothing was deleted. Re-run with --apply.")


@docs_app.command("add")
@guarded
def docs_add(
    reservation: str = typer.Argument(..., help="Backend id or Airbnb code."),
    files: list[Path] = typer.Argument(..., exists=True, dir_okay=False, readable=True),
) -> None:
    """Store document files by hand (a backend without attachments, a file sent by mail)."""
    ctx = Ctx()
    res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
    for path in files:
        doc, new = documents.add_document(ctx.store, ctx.vault, res, path.read_bytes())
        state = "stored" if new else "already stored"
        out.print(f"{path.name}: {state} as document {doc.id} of {res.key}.")
    out.print("The files you added from are untouched: delete them yourself if they should "
              "not stay outside the encrypted folder.")


# ------------------------------------------------------------------------- guests


def _month(value: str | None, ctx: Ctx) -> tuple[date, date]:
    return exports.month_window(value or f"{ctx.config.today():%Y-%m}")


def _guest_fields(
    surname: str | None, given_names: str | None, sex: str | None, birth_date: str | None,
    birth_country: str | None, birth_place: str | None, nationality: str | None,
    region: str | None, document_type: DocumentType | None, document_number: str | None,
    document_country: str | None, document_place: str | None,
) -> dict[str, Any]:
    """The options that were given, as Guest fields."""
    given = {
        "surname": surname, "given_names": given_names, "sex": sex, "birth_date": birth_date,
        "birth_country": birth_country, "birth_place": birth_place, "nationality": nationality,
        "residence_region": region,
        "document_type": document_type.value if document_type else None,
        "document_number": document_number, "document_country": document_country,
        "document_place": document_place,
    }
    return {name: value for name, value in given.items() if value is not None}


def _build_guest(base: Guest, changes: dict[str, Any]) -> Guest:
    try:
        return Guest.model_validate({**base.model_dump(), **changes})
    except ValueError as exc:
        problems = "; ".join(f"{err['loc'][0]}: {err['msg']}"
                             for err in getattr(exc, "errors", lambda: [])())
        raise RentalkitError(f"invalid guest data: {problems or exc}") from None


_SURNAME = typer.Option(None, "--surname")
_GIVEN = typer.Option(None, "--given-names")
_SEX = typer.Option(None, "--sex", help="M or F.")
_BIRTH = typer.Option(None, "--birth-date", help="YYYY-MM-DD.")
_BIRTH_COUNTRY = typer.Option(None, "--birth-country", help="ISO code, e.g. DE or DEU.")
_BIRTH_PLACE = typer.Option(None, "--birth-place", help="Town.")
_NATIONALITY = typer.Option(None, "--nationality", help="ISO code, e.g. DE or DEU.")
_REGION = typer.Option(None, "--region",
                       help="Residence region code, for guests from the home country.")
_DOC_TYPE = typer.Option(None, "--document-type")
_DOC_NUMBER = typer.Option(None, "--document-number")
_DOC_COUNTRY = typer.Option(None, "--document-country", help="Issuing state, ISO code.")
_DOC_PLACE = typer.Option(None, "--document-place", help="Issuing town, where one is asked.")


@guests_app.command("scan")
@guarded
def guests_scan(
    reservation: str = typer.Option(None, "--reservation", help="Only this reservation."),
    rescan: bool = typer.Option(False, "--rescan", help="Read again what was read before."),
) -> None:
    """Read the stored documents on this machine and propose guests from them."""
    ctx = Ctx()
    missing = idscan.availability()
    if missing:
        raise RentalkitError(f"documents cannot be read here: {missing}")
    if idscan.mrz_model(ctx.config.ocr_data_dir) is None:
        err.print("[yellow]warning:[/yellow] no model for passports and ID cards is installed; "
                  "names will be read poorly. Run `rentalkit guests setup-reader` once.")
    key = None
    if reservation:
        key = reservations.resolve(ctx.store, reservation, ctx.config.backend).key
    result = guest_service.scan_documents(
        ctx.store, ctx.vault, guest_service.default_reader(ctx.config), res_key=key,
        rescan=rescan)
    out.print(f"Read {result.documents} document(s): {result.recognised} with a person in it, "
              f"{result.nothing_found} with nothing readable, {result.failed} failed. "
              f"{result.guests_added} guest(s) added, {result.guests_completed} completed.")
    for note in result.notes:
        err.print(f"[yellow]note:[/yellow] {escape(note)}")
    out.print("Check every guest that was read automatically: `rentalkit guests show <code>`.")


@guests_app.command("setup-reader")
@guarded
def guests_setup_reader() -> None:
    """Download the recogniser model for passports and ID cards (once, about 11 MB)."""
    import hashlib as _hashlib

    import httpx

    ctx = Ctx()
    target = ctx.config.ocr_data_dir / "ocrb.traineddata"
    if target.is_file():
        out.print(f"Already installed: {target}")
        return
    out.print(f"Downloading {idscan.MRZ_MODEL_URL}")
    try:
        response = httpx.get(idscan.MRZ_MODEL_URL, follow_redirects=True, timeout=120)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise RentalkitError(f"download failed: {type(exc).__name__}") from exc
    if _hashlib.sha256(response.content).hexdigest() != idscan.MRZ_MODEL_SHA256:
        raise RentalkitError("the downloaded file does not have the expected checksum; "
                             "nothing was installed")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(response.content)
    out.print(f"[green]Installed {target}[/green]")
    missing = idscan.availability()
    if missing:
        err.print(f"[yellow]warning:[/yellow] still missing: {missing}")


@guests_app.command("list")
@guarded
def guests_list(
    month: str = typer.Option(None, "--month", help="YYYY-MM (default: this month)."),
) -> None:
    """Arrivals of a month: guests registered against guests booked, and their origins."""
    ctx = Ctx()
    start, end = _month(month, ctx)
    table = Table(title=f"Arrivals {start:%Y-%m}")
    for column in ("reservation", "arrival", "departure", "booked", "registered", "to review",
                   "origins", "to do"):
        table.add_column(column)
    for stay in guest_service.stays(ctx.store, ctx.vault, start, end, ctx.config.home_country):
        res = stay.reservation
        origins = ", ".join(f"{g.code} x{g.persons}" for g in stay.origins)
        if stay.assumed:
            origins += f" ({stay.assumed} assumed)"
        table.add_row(res.key, res.arrival.isoformat(), res.departure.isoformat(),
                      str(stay.expected), str(len(stay.entries)), str(stay.unconfirmed or ""),
                      origins, escape("; ".join(stay.problems)))
    out.print(table)


@guests_app.command("show")
@guarded
def guests_show(reservation: str = typer.Argument(..., help="Backend id or Airbnb code.")) -> None:
    """The guests of one reservation. Prints personal data on this terminal."""
    ctx = Ctx()
    res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
    table = Table(title=f"Guests of {res.key}, {res.arrival} .. {res.departure} "
                        f"({res.guests} booked)")
    for column in ("id", "surname", "given names", "sex", "born", "birth place", "nationality",
                   "region", "document", "number", "issued by", "state"):
        table.add_column(column)
    for entry in guest_service.entries(ctx.store, ctx.vault, res.key):
        g = entry.guest
        born = " ".join(filter(None, [g.birth_place, g.birth_country]))
        issued = " ".join(filter(None, [g.document_place, g.document_country]))
        state = "reviewed" if entry.confirmed else "read automatically: check"
        if g.anonymous:
            state = "personal data erased"
        table.add_row(str(entry.id), escape(g.surname), escape(g.given_names), g.sex,
                      g.birth_date.isoformat() if g.birth_date else "", escape(born),
                      f"{g.nationality} {country_name(g.nationality)}" if g.nationality else "",
                      g.residence_region, g.document_type, escape(g.document_number),
                      escape(issued), state)
    out.print(table)
    out.print("[dim]The first guest is the lead guest. Change with `guests edit`, "
              "`guests lead`, `guests remove`; accept all with `guests confirm`.[/dim]")


@guests_app.command("add")
@guarded
def guests_add(
    reservation: str = typer.Argument(..., help="Backend id or Airbnb code."),
    count: int = typer.Option(1, "--count", min=1, max=99,
                              help="Add this many guests with the same data (head counts)."),
    surname: str = _SURNAME, given_names: str = _GIVEN, sex: str = _SEX,
    birth_date: str = _BIRTH, birth_country: str = _BIRTH_COUNTRY,
    birth_place: str = _BIRTH_PLACE, nationality: str = _NATIONALITY, region: str = _REGION,
    document_type: DocumentType = _DOC_TYPE, document_number: str = _DOC_NUMBER,
    document_country: str = _DOC_COUNTRY, document_place: str = _DOC_PLACE,
) -> None:
    """Add a guest by hand. For a head count, nationality (and region) is enough."""
    ctx = Ctx()
    res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
    guest = _build_guest(Guest(), _guest_fields(
        surname, given_names, sex, birth_date, birth_country, birth_place, nationality, region,
        document_type, document_number, document_country, document_place))
    ids = [guest_service.save_guest(ctx.store, ctx.vault, res.key, guest) for _ in range(count)]
    out.print(f"Added guest(s) {', '.join(str(i) for i in ids)} to {res.key}.")


@guests_app.command("edit")
@guarded
def guests_edit(
    reservation: str = typer.Argument(..., help="Backend id or Airbnb code."),
    guest_id: int = typer.Argument(..., help="The id shown by `guests show`."),
    surname: str = _SURNAME, given_names: str = _GIVEN, sex: str = _SEX,
    birth_date: str = _BIRTH, birth_country: str = _BIRTH_COUNTRY,
    birth_place: str = _BIRTH_PLACE, nationality: str = _NATIONALITY, region: str = _REGION,
    document_type: DocumentType = _DOC_TYPE, document_number: str = _DOC_NUMBER,
    document_country: str = _DOC_COUNTRY, document_place: str = _DOC_PLACE,
) -> None:
    """Change fields of a guest. Saving marks the guest as reviewed."""
    ctx = Ctx()
    res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
    current = next((e for e in guest_service.entries(ctx.store, ctx.vault, res.key)
                    if e.id == guest_id), None)
    if current is None:
        raise RentalkitError(f"reservation {res.key} has no guest with id {guest_id}")
    guest = _build_guest(current.guest, _guest_fields(
        surname, given_names, sex, birth_date, birth_country, birth_place, nationality, region,
        document_type, document_number, document_country, document_place))
    guest_service.save_guest(ctx.store, ctx.vault, res.key, guest, guest_id=guest_id)
    out.print(f"Guest {guest_id} of {res.key} saved and marked as reviewed.")


@guests_app.command("remove")
@guarded
def guests_remove(reservation: str = typer.Argument(...),
                  guest_id: int = typer.Argument(...)) -> None:
    """Delete a guest record (a duplicate, a wrong reading)."""
    ctx = Ctx()
    res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
    guest_service.remove_guest(ctx.store, res.key, guest_id)
    out.print(f"Guest {guest_id} removed from {res.key}.")


@guests_app.command("lead")
@guarded
def guests_lead(reservation: str = typer.Argument(...),
                guest_id: int = typer.Argument(...)) -> None:
    """Make this guest the lead guest (first in files that list the party)."""
    ctx = Ctx()
    res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
    guest_service.make_lead(ctx.store, res.key, guest_id)
    out.print(f"Guest {guest_id} is now the lead guest of {res.key}.")


@guests_app.command("confirm")
@guarded
def guests_confirm(reservation: str = typer.Argument(...)) -> None:
    """Mark every guest of a reservation as reviewed, after you checked them."""
    ctx = Ctx()
    res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
    count = guest_service.confirm_all(ctx.store, res.key)
    out.print(f"{count} guest(s) of {res.key} marked as reviewed.")


@guests_app.command("purge")
@guarded
def guests_purge(
    older_than: int = typer.Option(None, "--older-than", metavar="DAYS",
                                   help="Days after departure. Default: retention_days."),
    apply: bool = typer.Option(False, "--apply", help="Really erase. Default is a dry run."),
) -> None:
    """Erase the personal data of past guests. Nationality stays, for head counts."""
    ctx = Ctx()
    days = older_than if older_than is not None else ctx.config.retention_days
    if not days:
        raise RentalkitError("give --older-than DAYS (retention_days is 0 in the config)")
    old = guest_service.purge(ctx.store, ctx.vault, older_than_days=days, apply=apply,
                              today=ctx.config.today())
    verb = "Erased the personal data of" if apply else "Would erase the personal data of"
    out.print(f"{verb} {len(old)} guest(s) whose stay ended more than {days} day(s) ago.")
    if not apply:
        out.print("[bold]Dry run:[/bold] nothing was changed. Re-run with --apply.")


# ------------------------------------------------------------------------- export


@export_app.command("list")
@guarded
def export_list() -> None:
    """The export profiles found in the exports folder."""
    ctx = Ctx()
    table = Table(title=f"Export profiles in {ctx.config.exports_dir}")
    for column in ("name", "one record per", "format", "usual period", "description"):
        table.add_column(column)
    for profile in exports.list_profiles(ctx.config.exports_dir):
        per = "group of guests with one origin" if profile.records == "origin" else "guest"
        table.add_row(profile.name, per, profile.format, profile.period,
                      escape(profile.description))
    out.print(table)


@export_app.command("run")
@guarded
def export_run(
    profile_name: str = typer.Argument(..., metavar="PROFILE"),
    month: str = typer.Option(None, "--month", help="Arrivals of this month, YYYY-MM."),
    day: str = typer.Option(None, "--date", help="Arrivals of this day, YYYY-MM-DD."),
    reservation: str = typer.Option(None, "--reservation", help="Only this reservation."),
    out_file: Path = typer.Option(None, "--out", help="Default: the profile's file name here."),
    replace: bool = typer.Option(False, "--replace",
                                 help="Add the profile's replacement records (corrections)."),
    group: bool = typer.Option(False, "--group",
                               help="The party is a group, not a family (per-guest files)."),
    partial: bool = typer.Option(False, "--partial",
                                 help="Write the file even if some reservations are left out."),
) -> None:
    """Write an export file. Nothing is sent anywhere: you upload the file yourself."""
    ctx = Ctx()
    profile = exports.get_profile(ctx.config.exports_dir, profile_name)
    key = None
    if reservation:
        res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
        key, start, end = res.key, res.arrival, res.arrival
    elif day:
        start = end = _day(day, "--date")  # type: ignore[assignment]
    elif month or profile.period == "month":
        start, end = _month(month, ctx)
    else:
        start = end = ctx.config.today()
    result = exports.run_export(
        profile, ctx.store, ctx.vault, start=start, end=end, res_key=key,
        home_country=ctx.config.home_country, party="group" if group else "family",
        replace=replace)
    for res_key, problem in result.problems:
        err.print(f"[yellow]left out:[/yellow] {res_key}: {escape(problem)}")
    if result.problems and not partial:
        raise RentalkitError(
            f"{len(result.problems)} reservation(s) are not ready, so no file was written. "
            "Fix them (`rentalkit guests show <code>`) or pass --partial.")
    if not result.included:
        out.print(f"No arrivals to export for {result.period}: no file was written.")
        return
    target = exports.write_export(result, out_file or Path(result.filename), ctx.store)
    out.print(f"Wrote {result.records} record(s) for {len(result.included)} reservation(s) "
              f"to {target}.")
    if result.assumed:
        out.print(f"[yellow]note:[/yellow] the origin of {result.assumed} person(s) was assumed "
                  "from the rest of their party or from the booking. See `rentalkit guests "
                  "list`.")
    if profile.records == "guest":
        out.print("This file holds personal data: delete it once it is uploaded.")


# ------------------------------------------------------------------ knowledge base


def _short(text: str, width: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[:width - 3] + "..."


def _knowledge(ctx: Ctx) -> tuple[knowledge.KnowledgeBase, dict[str, list[float]]]:
    kb = knowledge.load(ctx.store, ctx.config.backend)
    return kb, knowledge.entry_vectors(ctx.store, kb, ctx.config.assistant.embeddings_model)


def _query_vector(ctx: Ctx, text: str) -> list[float] | None:
    """The query as a vector, when an embeddings model is set and its server answers."""
    embed = assistant.embedder(ctx.config, timeout=10)
    if embed is None or not text.strip():
        return None
    try:
        return knowledge.query_vector(embed, text)
    except RentalkitError as exc:
        err.print(f"[yellow]note:[/yellow] searching by keywords only ({escape(str(exc))})")
        return None


@kb_app.command("build")
@guarded
def kb_build(
    history: int = typer.Option(
        0, "--history", metavar="DAYS",
        help="First fetch the threads of stays that began up to DAYS ago (text only)."),
) -> None:
    """Index the answered questions of the stored threads (optionally after fetching more)."""
    ctx = Ctx()
    if history:
        result = messages.sync_messages(ctx.backend(), ctx.store, today=ctx.config.today(),
                                        back_days=history)
        out.print(f"Fetched {result.threads} thread(s), {result.new_messages} new message(s). "
                  "Attachments of past stays were not downloaded.")
        if result.failed:
            err.print(f"[yellow]warning:[/yellow] {len(result.failed)} thread(s) failed: "
                      f"{', '.join(result.failed)}")
    kb = knowledge.load(ctx.store, ctx.config.backend)
    out.print(f"{len(kb)} answered question(s) found in {len(ctx.store.thread_keys())} stored "
              "thread(s).")
    model = ctx.config.assistant.embeddings_model
    embed = assistant.embedder(ctx.config)
    if embed is None:
        out.print("Search is by keywords. For search by meaning, which also works across "
                  "languages, set embeddings_model under [assistant] (see the README).")
        return
    added = knowledge.build_vectors(ctx.store, kb, embed, model)
    ctx.store.drop_knowledge_vectors(keep_model=model)
    out.print(f"Search by meaning is ready: {added} new vector(s) from the local model {model}.")


@kb_app.command("search")
@guarded
def kb_search(
    query: str = typer.Argument(..., help="A question, as a guest would write it."),
    limit: int = typer.Option(5, "--limit", min=1, max=50),
) -> None:
    """Past questions like this one, with the answers you gave. Prints message text."""
    ctx = Ctx()
    kb, vectors = _knowledge(ctx)
    matches = kb.search(query, limit=limit, query_vector=_query_vector(ctx, query),
                        vectors=vectors)
    if not matches:
        out.print(f"Nothing similar among {len(kb)} answered question(s).")
        return
    for match in matches:
        entry = match.entry
        when = "?"
        if entry.asked_at:
            when = entry.asked_at.astimezone(ctx.config.tz).strftime("%Y-%m-%d")
        out.print(Panel(
            f"[cyan]{escape(entry.question)}[/cyan]\n\n{escape(entry.answer)}",
            title=f"{when} · {entry.res_key} · matched by {match.how}", title_align="left"))


@kb_app.command("topics")
@guarded
def kb_topics(
    limit: int = typer.Option(15, "--limit", min=1, max=200),
    min_count: int = typer.Option(2, "--min-count", min=1,
                                  help="Only questions asked at least this often."),
    out_file: Path = typer.Option(None, "--out",
                                  help="Write them as a text to edit into house information."),
) -> None:
    """The questions guests ask most, with your latest answer to each."""
    ctx = Ctx()
    kb, vectors = _knowledge(ctx)
    topics = kb.topics(vectors=vectors, min_count=min_count)
    if out_file is not None:
        out_file.write_text(knowledge.topics_markdown(topics, limit), encoding="utf-8")
        out_file.chmod(0o600)
        out.print(f"Wrote {min(limit, len(topics))} topic(s) to {out_file}. It holds text "
                  "from guest conversations: remove names before you reuse it.")
        return
    table = Table(title=f"Frequent questions ({len(kb)} answered question(s) in all)")
    table.add_column("asked", justify="right")
    table.add_column("question")
    table.add_column("latest answer")
    for topic in topics[:limit]:
        table.add_row(str(topic.count), escape(_short(topic.question, 70)),
                      escape(_short(topic.answer, 90)))
    out.print(table)
    if not topics:
        out.print("No question was asked more than once yet. Fetch more history with "
                  "`rentalkit kb build --history 365`.")


# ---------------------------------------------------------------------- assistant


@assistant_app.command("status")
@guarded
def assistant_status(
    check: bool = typer.Option(False, "--check",
                               help="Also ask the provider whether the model is there."),
) -> None:
    """What the reply assistant is set to, and where conversation text would go."""
    ctx = Ctx()
    settings = ctx.config.assistant
    table = Table(show_header=False, title="Reply assistant")
    table.add_row("provider", settings.provider)
    table.add_row("sends messages", "never: it only drafts, you send")
    table.add_row("text goes to", assistant.destination(ctx.config))
    if settings.provider != "off":
        table.add_row("model", assistant.model_name(ctx.config) or "[red]not set[/red]")
    info = assistant.house_information(settings.house_info)
    table.add_row("house information",
                  f"{settings.house_info} ({len(info)} characters)" if info
                  else f"[yellow]missing[/yellow]: {settings.house_info}")
    kb = knowledge.load(ctx.store, ctx.config.backend)
    table.add_row("past answers", f"{len(kb)} answered question(s); up to "
                                  f"{settings.examples} shown to the model per draft")
    if settings.embeddings_model:
        vectors = knowledge.entry_vectors(ctx.store, kb, settings.embeddings_model)
        table.add_row("search by meaning", f"{settings.embeddings_model} on the local server, "
                                           f"{len(vectors)} of {len(kb)} indexed")
    else:
        table.add_row("search by meaning", "off (keywords only)")
    if settings.provider == "anthropic":
        stored = bool(ctx.secrets.get(ANTHROPIC_KEY))
        table.add_row("API key", "stored" if stored
                      else "not stored (the ANTHROPIC_API_KEY variable is used if set)")
        model = assistant.model_name(ctx.config)
        table.add_row("if the model declines",
                      "the API retries on the fallback model Anthropic recommends"
                      if assistant.claude_module().uses_fallback(model)
                      else "no fallback exists for this model")
        table.add_row("effort", settings.effort)
    out.print(table)
    if not check or settings.provider == "off":
        return
    if settings.provider == "local":
        from .services import assistant_local

        names = assistant_local.models(settings.base_url)
        out.print(f"The server at {settings.base_url} offers: {', '.join(names) or 'no model'}")
        for wanted in filter(None, (settings.model, settings.embeddings_model)):
            if wanted not in names and f"{wanted}:latest" not in names:
                err.print(f"[yellow]warning:[/yellow] it has no model named {wanted}")
    else:
        model = assistant.model_name(ctx.config)
        name = assistant.claude_module().check(
            assistant.claude_client(ctx.config, ctx.secrets), model)
        out.print(f"[green]The key works and the model is available:[/green] {name}")


@assistant_app.command("setup")
@guarded
def assistant_setup(
    remove: bool = typer.Option(False, "--remove", help="Delete the stored key instead."),
) -> None:
    """Store the Anthropic API key in the secret store (only for the Claude provider)."""
    ctx = Ctx()
    if remove:
        ctx.secrets.delete(ANTHROPIC_KEY)
        out.print("Anthropic API key removed.")
        return
    key = typer.prompt("Anthropic API key", hide_input=True).strip()
    if not key:
        raise RentalkitError("no key was entered")
    ctx.secrets.set(ANTHROPIC_KEY, key)
    out.print("Anthropic API key stored. Check it with `rentalkit assistant status --check`.")
    if ctx.config.assistant.provider != "anthropic":
        out.print(f"To use it, set provider = \"anthropic\" under [assistant] in "
                  f"{config_path()}.")


@assistant_app.command("draft")
@guarded
def assistant_draft(
    reservation: str = typer.Argument(..., help="Backend id or Airbnb code."),
) -> None:
    """Suggest a reply to the guest's latest message. Nothing is sent."""
    ctx = Ctx()
    res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
    thread = ctx.store.thread(res.key, ctx.config.backend)
    generate, model = assistant.generator(ctx.config, ctx.secrets)
    kb, vectors = _knowledge(ctx)
    question = knowledge.last_question(thread)
    examples = kb.search(question, limit=ctx.config.assistant.examples, exclude_res_key=res.key,
                         query_vector=_query_vector(ctx, question), vectors=vectors)
    draft = assistant.draft_reply(ctx.config, res, thread, examples=examples,
                                  generate=generate, model=model)
    assistant.record_draft(ctx.store, res, draft)
    out.print(Panel(escape(draft.text),
                    title=f"Draft for {escape(res.guest_name)} ({res.key}): not sent"))
    out.print(f"[dim]{draft.provider} · {draft.model} · {draft.examples} past answer(s) "
              "used as examples[/dim]")
    if draft.open_points:
        err.print(f"[yellow]to do:[/yellow] {draft.open_points} "
                  f"{messages.DRAFT_MARK}: ...] note(s) to replace before sending.")
    if not draft.house_info:
        err.print(f"[yellow]note:[/yellow] no house information file at "
                  f"{ctx.config.assistant.house_info}: the model only had your past answers.")
    out.print("Nothing was sent. Edit it, then send it yourself: "
              f"`rentalkit messages send {res.key} --text \"...\" --send`, or use the web page.")


# ----------------------------------------------------------------------- invoices


@invoices_app.command("export")
@guarded
def invoices_export(
    from_: str = typer.Option(..., "--from", help="YYYY-MM-DD."),
    to: str = typer.Option(..., "--to", help="YYYY-MM-DD."),
    by: str = typer.Option("arrival", "--by", help="arrival or departure."),
    out_file: Path = typer.Option(None, "--out", help="CSV file (default: standard output)."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Invoice lines per booking, with a total per reservation."""
    if by not in ("arrival", "departure"):
        raise typer.BadParameter("--by must be arrival or departure")
    ctx = Ctx()
    start, end = _day(from_, "--from"), _day(to, "--to")
    assert start and end
    records = invoices.collect(ctx.backend(), ctx.store, start, end, by=by)
    if as_json:
        text = invoices.to_json(records)
        if out_file:
            out_file.write_text(text + "\n", encoding="utf-8")
        else:
            sys.stdout.write(text + "\n")
    elif out_file:
        with out_file.open("w", encoding="utf-8", newline="") as handle:
            invoices.write_csv(records, handle)
    else:
        invoices.write_csv(records, sys.stdout)
    if out_file:
        out.print(f"Wrote {len(records)} reservation(s) to {out_file}.")


# --------------------------------------------------------------------------- sync


@app.command("sync")
@guarded
def sync(
    all_: bool = typer.Option(False, "--all", help="Reservations, messages and documents."),
    days: int = typer.Option(30, "--days", help="Message window around today."),
) -> None:
    """The scheduled job. Prints counts and ids only, so its log holds no guest data."""
    if not all_:
        raise typer.BadParameter("pass --all (or use the sync command of one area)")
    ctx = Ctx()
    report = sync_service.sync_all(ctx.backend(), ctx.store, ctx.vault, ctx.config, days=days)
    out.print(f"sync {report.started_at.isoformat(timespec='seconds')} {report.summary()}",
              highlight=False)
    for note in report.notes:
        out.print(f"note: {note}", highlight=False)
    if report.documents_missed:
        err.print("missed attachments (message ids): " + ", ".join(report.documents_missed),
                  highlight=False)
    for error in report.errors:
        err.print(f"error: {escape(error)}", highlight=False)
    if not report.ok:
        raise typer.Exit(1)


# ---------------------------------------------------------------------------- web


def _web_module() -> Any:
    try:
        from . import web
    except ImportError as exc:
        raise RentalkitError(
            "the web interface needs extra packages: install with `uv sync --extra web`"
        ) from exc
    return web


@web_app.command("set-password")
@guarded
def web_set_password() -> None:
    """Set the password of the web interface."""
    web = _web_module()
    ctx = Ctx()
    password = typer.prompt("New web password", hide_input=True, confirmation_prompt=True)
    web.set_password(ctx.secrets, password)
    out.print("Web password stored.")


@web_app.command("serve")
@guarded
def web_serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8765, "--port"),
    sync_every: int = typer.Option(0, "--sync-every", metavar="MINUTES",
                                   help="Also run the full sync on this interval (0 = off)."),
) -> None:
    """Run the web interface (and optionally the scheduled sync) in one process."""
    web = _web_module()
    web.serve(host=host, port=port, sync_every_minutes=sync_every)


if __name__ == "__main__":
    app()
