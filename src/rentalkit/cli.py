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
from .errors import RentalkitError
from .models import Reservation, ReservationStatus, Sender
from .secrets import SecretStore, default_secrets
from .services import documents, invoices, messages, prices, reports, reservations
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
invoices_app = typer.Typer(no_args_is_help=True, help="Invoice data.")
web_app = typer.Typer(no_args_is_help=True, help="Web interface.")
for name, sub in (
    ("auth", auth_app), ("backend", backend_app), ("config", config_app),
    ("reservations", reservations_app), ("report", report_app), ("prices", prices_app),
    ("messages", messages_app), ("docs", docs_app), ("invoices", invoices_app),
    ("web", web_app),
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
                                   help="Default: retention_days from the config."),
    apply: bool = typer.Option(False, "--apply", help="Really delete. Default is a dry run."),
) -> None:
    """Delete documents (files and database rows) older than DAYS."""
    ctx = Ctx()
    days = older_than if older_than is not None else ctx.config.retention_days
    if not days:
        raise RentalkitError("give --older-than DAYS (retention_days is 0 in the config)")
    old = documents.purge(ctx.store, ctx.vault, older_than_days=days, apply=apply)
    verb = "Deleted" if apply else "Would delete"
    out.print(f"{verb} {len(old)} document(s) downloaded more than {days} day(s) ago: "
              f"{', '.join(str(d.id) for d in old) or 'none'}")
    if not apply:
        out.print("[bold]Dry run:[/bold] nothing was deleted. Re-run with --apply.")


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
