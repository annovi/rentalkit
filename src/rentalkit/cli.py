"""Command line. Thin: parse arguments, call a service, print the result."""

from __future__ import annotations

import csv
import functools
import hashlib
import logging
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .backends.base import RentalBackend
from .backends.factory import build_backend
from .config import BACKENDS, Config, config_path, load_config, write_default_config
from .countries import country_name
from .errors import RentalkitError
from .models import DocumentType, Guest, Reservation, ReservationStatus, SavedPeriod, Sender
from .secrets import ANTHROPIC_KEY, SecretStore, default_secrets
from .services import (
    assistant,
    availability,
    cleaning,
    diagnose,
    documents,
    exports,
    feed,
    idscan,
    invoices,
    knowledge,
    ledger,
    messages,
    periods,
    price_history,
    prices,
    reports,
    reservations,
    saved_periods,
)
from .services import guests as guest_service
from .services import sync as sync_service
from .services.documents import Vault
from .store import IN_USE, MAX_REFUSALS, Store, database_in_use

app = typer.Typer(no_args_is_help=True, add_completion=False,
                  help="Short-term rental toolkit on top of a channel-manager API.")
auth_app = typer.Typer(no_args_is_help=True, help="Credentials.")
backend_app = typer.Typer(no_args_is_help=True, help="The active backend.")
config_app = typer.Typer(no_args_is_help=True, help="Configuration file.")
reservations_app = typer.Typer(no_args_is_help=True, help="Reservations.")
report_app = typer.Typer(no_args_is_help=True, help="Reports.")
prices_app = typer.Typer(no_args_is_help=True, help="Calendar prices.")
calendar_app = typer.Typer(no_args_is_help=True,
                           help="The nights that cannot be booked, and opening blocked ones.")
messages_app = typer.Typer(no_args_is_help=True, help="Guest messages.")
docs_app = typer.Typer(no_args_is_help=True, help="Guest documents (encrypted).")
guests_app = typer.Typer(no_args_is_help=True, help="Guest register (encrypted).")
export_app = typer.Typer(no_args_is_help=True, help="Files for authorities, from profiles.")
kb_app = typer.Typer(no_args_is_help=True,
                     help="Knowledge base: past guest questions and your answers.")
assistant_app = typer.Typer(no_args_is_help=True,
                            help="Reply suggestions. Drafts only: nothing is ever sent.")
invoices_app = typer.Typer(no_args_is_help=True, help="Invoice data.")
cleaning_app = typer.Typer(
    no_args_is_help=True, help="The cleaner's monthly statement, checked against the stays.")
web_app = typer.Typer(no_args_is_help=True, help="Web interface.")
for name, sub in (
    ("auth", auth_app), ("backend", backend_app), ("config", config_app),
    ("reservations", reservations_app), ("report", report_app), ("prices", prices_app),
    ("calendar", calendar_app),
    ("messages", messages_app), ("docs", docs_app), ("guests", guests_app),
    ("export", export_app), ("kb", kb_app), ("assistant", assistant_app),
    ("invoices", invoices_app), ("cleaning", cleaning_app), ("web", web_app),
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
        except sqlite3.OperationalError as exc:
            if not database_in_use(exc):
                raise
            err.print(f"[bold red]error:[/bold red] {IN_USE}")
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
def _main(
    verbose: bool = typer.Option(
        False, "--verbose", "-v",
        help="Also print rentalkit's own debug lines: each request to the platform's API "
             "with its path and status, never a whole link or a token."),
) -> None:
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    # Only this package's loggers go to DEBUG. Other libraries stay at WARNING: at lower
    # levels they log whole links (httpx), response headers (httpcore) and request
    # bodies (the assistant's SDK), which must never be in a log.
    logging.getLogger("rentalkit").setLevel(logging.DEBUG if verbose else logging.NOTSET)


def _day(value: str | None, option: str) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise typer.BadParameter(f"{option} must be YYYY-MM-DD") from None


def _money(value: Any) -> str:
    return prices.money(value)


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
    # The bracket is escaped: the console would take the section name for a style.
    out.print(f"Copy the ids into the \\[{target.name}] section of "
              f"{escape(str(config_path()))}.")


@auth_app.command("status")
@guarded
def auth_status() -> None:
    """Whether the platform accepts the stored credential, with its scopes and the
    budget left where the platform reports them."""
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
                 "attachments", "invoices", "guest_country", "calendar_defaults"):
        supported = getattr(caps, name)
        mark = "[green]yes[/green]" if supported else "[red]no[/red]"
        table.add_row(name, mark, escape(caps.notes.get(name, "")))
    table.add_row("set_availability",
                  "[green]yes[/green]" if availability.supported(backend) else "[red]no[/red]",
                  escape(caps.notes.get("set_availability", "")))
    out.print(table)
    for key in ("general", "auth", "price_rules"):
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
    to: str = typer.Option(None, "--to", help="YYYY-MM-DD (default: 24 months ahead)."),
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


def _read_file(path: Path) -> tuple[bytes, str]:
    """A price file as it is on disk (for its hash) and as text. One that cannot be read
    is one line, not a stack trace."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise RentalkitError(f"cannot read {path}: {exc.strerror or exc}") from None
    try:
        return raw, raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RentalkitError(f"{path} is not UTF-8") from None


def _print_reading(found: prices.PriceFile) -> None:
    """Which column of a price file was read as what, and which were left alone. Nothing
    for a file with the header of the first version."""
    for line in prices.describe_reading(found):
        out.print(line, markup=False, highlight=False)


def _print_written(backend: RentalBackend, plan: prices.PricePlan, done: prices.Applied) -> None:
    """What became of a price write that the platform took."""
    if done.verified:
        out.print(f"[green]Prices written and verified on every date.[/green] Audit record "
                  f"{done.audit_id}.")
        return
    low, high = plan.span
    out.print(
        f"[yellow]{backend.name} took the prices and applies them in the background.[/yellow] "
        f"After {done.waited_seconds} s {len(done.unseen)} date(s) did not show the new "
        f"values yet ({escape('; '.join(done.unseen[:3]))}"
        f"{' ...' if len(done.unseen) > 3 else ''}). Nothing was refused: look again in a few "
        f"minutes with `rentalkit prices show --from {low} --to {high}` before you write a "
        f"second time. Audit record {done.audit_id}.")


def _say_settle(backend: RentalBackend) -> None:
    """Said before the wait for a write, so that a silent minute is not taken for a hang."""
    settle = backend.capabilities().write_settle_seconds
    if settle:
        out.print(f"Writing. {backend.name} applies a change in the background, so the "
                  f"check after it can take up to {settle} s. Let it finish.")


def _save_file(store: Store, found: prices.PriceFile) -> None:
    """Put the periods of a file that the calendar holds on the list, and say so."""
    saved = saved_periods.save_file(store, found, origin="push")
    count = len(saved.periods)
    out.print(" ".join([
        f"{count} period{'' if count == 1 else 's'} of the file "
        f"{'is' if count == 1 else 'are'} saved: `rentalkit prices periods` lists them.",
        *saved.notes]))


@prices_app.command("push")
@guarded
def prices_push(
    csv_file: Path = typer.Argument(..., help="A price file (see the README, \"Prices from "
                                              "CSV\")."),
    apply: bool = typer.Option(False, "--apply", help="Really write. Default is a dry run."),
) -> None:
    """Show what a price CSV would change; write it only with --apply.

    After a write the platform took, the periods of the file are saved:
    `rentalkit prices periods` lists them.
    """
    ctx = Ctx()
    raw, text = _read_file(csv_file)
    today = ctx.config.today()
    found = prices.read_price_file(
        text, today=today, min_price=ctx.config.prices.min_price,
        max_price=ctx.config.prices.max_price, columns=ctx.config.prices.columns,
    )
    _print_reading(found)
    backend = ctx.backend()
    plan = prices.make_plan(backend, ctx.store, prices.expand(found.periods), today=today)
    _print_plan(plan)
    if not apply:
        out.print("[bold]Dry run:[/bold] nothing was changed. Re-run with --apply to push.")
        return
    if plan.dates_changed == 0:
        # The calendar holds what the file says, so the list may say it too.
        out.print(f"Nothing to change: {backend.name} already shows these prices.")
        _save_file(ctx.store, found)
        return
    answer = typer.prompt(
        f"Type 'apply' to push {plan.dates_changed} changed date(s) to {backend.name}"
    )
    if answer.strip() != "apply":
        out.print("Cancelled: nothing was changed.")
        raise typer.Exit(1)
    _say_settle(backend)
    done = prices.apply_plan(backend, ctx.store, plan,
                             csv_sha256=hashlib.sha256(raw).hexdigest())
    _print_written(backend, plan, done)
    _save_file(ctx.store, found)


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
    calendar = ctx.backend().get_calendar(start, end)
    price_history.note_calendar(ctx.store, ctx.backend().name, calendar)
    for day in calendar:
        available = "" if day.available is None else ("yes" if day.available else "no")
        table.add_row(day.day.isoformat(), _money(day.price),
                      "" if day.min_stay is None else str(day.min_stay), available)
    out.print(table)


# ------------------------------------------------------------------ price periods

periods_app = typer.Typer(invoke_without_command=True,
                          help="The saved price periods. Without a command: the list.")
prices_app.add_typer(periods_app, name="periods")

NO_PERIODS = ("No period is saved yet. Periods get on this list with `rentalkit prices push "
              "FILE --apply` (the periods of a file that was written), `rentalkit prices "
              "periods import FILE` (a file, without writing it) and `rentalkit prices periods "
              "adopt` (the prices the calendar shows).")
CHECK_DAYS = 365
_PERIOD_NAME = typer.Argument(None, metavar="NAME",
                              help="The periods with this name (case does not matter).")
_PERIOD_IDS = typer.Option(None, "--id", metavar="N",
                           help="A period by its id from the list. Can be given several times.")
_PERIOD_YEAR = typer.Option(None, "--year",
                            help="Only the periods listed under this year (the year of the "
                                 "first night).")
_BASE = typer.Option(None, "--base", metavar="PRICE",
                     help="The ordinary price of a night, where the platform does not say it.")
_WEEKEND_BASE = typer.Option(None, "--weekend-base", metavar="PRICE",
                             help="The ordinary price of the nights of Friday and Saturday.")


def _amount(value: str | None, option: str) -> Any:
    """A price given with an option, or None when it was not given."""
    if value is None:
        return None
    amount = periods.number(value, option)
    if amount <= 0:
        raise RentalkitError(f"{option} must be greater than 0.")
    return amount


def _count(number: int, what: str = "period") -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


def _periods_table(found: list[Any], title: str) -> Table:
    """Periods as they are listed: by name, then by year. Saved ones with their id and
    where they came from."""
    saved = all(isinstance(period, SavedPeriod) for period in found)
    table = Table(title=title)
    for column in ("name", "year", *(("id",) if saved else ()), "from", "to"):
        table.add_column(column)
    for column in ("nights", "price", "weekend price", "min stay"):
        table.add_column(column, justify="right")
    for column in ("moves", *(("origin",) if saved else ())):
        table.add_column(column)
    for name, year, group in periods.by_name_and_year(found):
        for index, period in enumerate(group):
            first = index == 0
            table.add_row(
                (escape(name) or "[dim](no name)[/dim]") if first else "",
                str(year) if first else "",
                *((str(period.id),) if saved else ()),
                period.start.isoformat(), period.end.isoformat(), str(period.nights),
                _money(period.price), _money(period.weekend_price),
                "" if period.min_stay is None else str(period.min_stay), period.moves,
                *((period.origin,) if saved else ()),
                end_section=index == len(group) - 1,
            )
    return table


@periods_app.callback()
@guarded
def periods_list(
    context: typer.Context,
    year: int = typer.Option(None, "--year",
                             help="The list: only the periods listed under this year (the "
                                  "year of the first night)."),
    name: str = typer.Option(None, "--name", help="The list: only the periods with this name."),
) -> None:
    """The saved price periods, by name and year. Nothing is read from the platform.

    The two options are for the list. The options of a command stand after its name.
    """
    command = context.invoked_subcommand
    if command is not None:
        # An option before the name of a command is one of the list: the command would
        # run without it, on the periods of every year.
        given = [option for option, value in (("--year", year), ("--name", name))
                 if value is not None]
        if given:
            both = len(given) > 1
            raise RentalkitError(
                f"{' and '.join(given)} stand{'' if both else 's'} before the command "
                f"`{command}`: there {'they only choose' if both else 'it only chooses'} what "
                f"the list shows, and `{command}` would not see {'them' if both else 'it'}. "
                "Write the options of a command after its name; `rentalkit prices periods "
                f"{command} --help` lists them.")
        return
    ctx = Ctx()
    if not ctx.store.periods():
        out.print(NO_PERIODS)
        return
    if name is not None and name.strip():
        found = saved_periods.select(ctx.store, name=name, year=year)
    else:
        found = ctx.store.periods(year=year, name=name)
    if not found:
        listed = ", ".join(str(number) for number in periods.years_of(ctx.store.periods()))
        raise RentalkitError(
            (f"No saved period is without a name{'' if year is None else f' in {year}'}. "
             if name is not None else f"No saved period is listed under {year}. ")
            + f"There are saved periods under {listed}.")
    out.print(_periods_table(found, "Saved price periods"))
    nights = sum(period.nights for period in found)
    out.print(f"{_count(len(found))}, {_count(nights, 'night')}. The year of a period is the "
              "year of its first night.")
    out.print("[dim]Change a name or how a period moves to another year with `prices periods "
              "set`; take one out of the calendar with `prices periods remove`, off this "
              "list only with `prices periods forget`.[/dim]")


def _run_text(run: saved_periods.Run) -> str:
    span = str(run.start) if run.start == run.end else f"{run.start}..{run.end}"
    stay = "" if run.min_stay is None else f", min stay {run.min_stay}"
    return f"{span}: {_money(run.price)}{stay}"


def _print_check(found: saved_periods.Check) -> None:
    out.print(f"The calendar of {found.backend} from {found.first} to {found.last}.",
              highlight=False)
    if found.nightly is not None:
        weekend = ("" if found.weekend in (None, found.nightly)
                   else f", {_money(found.weekend)} on the nights of Friday and Saturday")
        out.print(f"Ordinary price: {_money(found.nightly)} a night{weekend}.", highlight=False)
    if found.periods:
        table = Table(title="Saved periods against the calendar")
        for column in ("name", "id", "from", "to"):
            table.add_column(column)
        for column in ("price", "weekend price", "min stay", "nights here"):
            table.add_column(column, justify="right")
        table.add_column("state")
        table.add_column("the calendar shows")
        for item in found.periods:
            period = item.period
            if item.off:
                state = (f"[yellow]{item.off} of {_count(item.nights, 'night')} differ, first "
                         f"{item.first_off}[/yellow]")
            elif item.unpriced == item.nights:
                state = "[yellow]no price on any night[/yellow]"
            else:
                state = "[green]as saved[/green]"
            if 0 < item.unpriced < item.nights:
                state += f"; {_count(item.unpriced, 'night')} without a price left out"
            shown = "; ".join(_run_text(run) for run in item.shown)
            if item.more_runs:
                shown += f"; and {_count(item.more_runs, 'more run')}"
            table.add_row(
                escape(period.name) or "[dim](no name)[/dim]", str(period.id),
                period.start.isoformat(), period.end.isoformat(), _money(period.price),
                _money(period.weekend_price),
                "" if period.min_stay is None else str(period.min_stay), str(item.nights),
                state, shown)
        out.print(table)
    else:
        out.print("No saved period has a night in this span.")
    if found.other:
        table = Table(title="Other prices: nights outside every saved period"
                            + ("" if found.nightly is None
                               else " that do not cost the ordinary price"))
        table.add_column("from")
        table.add_column("to")
        for column in ("nights", "price", "min stay"):
            table.add_column(column, justify="right")
        for run in found.other:
            table.add_row(run.start.isoformat(), run.end.isoformat(), str(run.nights),
                          _money(run.price), "" if run.min_stay is None else str(run.min_stay))
        out.print(table)
        if found.nightly is not None:
            out.print("`rentalkit prices periods adopt --other` saves these as periods; "
                      "`rentalkit prices periods adopt --from A --to B` the prices of one "
                      "span.")
    elif found.nightly is not None:
        out.print("No other prices: outside the saved periods the calendar shows the ordinary "
                  "price only.")
    for note in found.notes:
        err.print(f"[yellow]note:[/yellow] {escape(note)}", highlight=False)


@periods_app.command("check")
@guarded
def periods_check(
    days: int = typer.Option(CHECK_DAYS, "--days", min=1, max=1100,
                             help="How many nights from today on."),
    base: str = _BASE,
    weekend_base: str = _WEEKEND_BASE,
) -> None:
    """Compare the saved periods with the live calendar. Nothing is changed.

    For every saved period: how many of its nights do not show its price, and what they
    show. Then the other prices: the nights outside every saved period that do not cost
    the ordinary price.
    """
    ctx = Ctx()
    backend = ctx.backend()
    today = ctx.config.today()
    found = saved_periods.check(
        backend, ctx.store, first=today, last=today + timedelta(days=days - 1),
        nightly=_amount(base, "--base"), weekend=_amount(weekend_base, "--weekend-base"))
    _print_check(found)
    rules = backend.capabilities().notes.get("price_rules")
    if rules:
        out.print(rules, markup=False, highlight=False)


@periods_app.command("import")
@guarded
def periods_import(
    csv_file: Path = typer.Argument(..., help="A price file (see the README, \"Prices from "
                                              "CSV\"). First nights in the past are allowed."),
) -> None:
    """Take the periods of a price file onto the list. Nothing is written anywhere else."""
    ctx = Ctx()
    _, text = _read_file(csv_file)
    found = prices.read_price_file(
        text, min_price=ctx.config.prices.min_price, max_price=ctx.config.prices.max_price,
        columns=ctx.config.prices.columns)
    _print_reading(found)
    saved = saved_periods.save_file(ctx.store, found, origin="file")
    out.print(_periods_table(saved.periods, "Taken over from the file"))
    out.print(" ".join([
        f"{_count(len(saved.periods))} saved.", *saved.notes,
        "Nothing was written to the platform: its calendar is as it was. `rentalkit prices "
        "periods check` compares the list with it."]))


@periods_app.command("adopt")
@guarded
def periods_adopt(
    from_: str = typer.Option(None, "--from", help="The first night of a span, YYYY-MM-DD."),
    to: str = typer.Option(None, "--to", help="Its last night, YYYY-MM-DD."),
    name: str = typer.Option("", "--name", help="The name the new periods get."),
    other: bool = typer.Option(
        False, "--other",
        help="Instead of a span: every price that `prices periods check` lists under other "
             "prices."),
    days: int = typer.Option(None, "--days", min=1, max=1100,
                             help=f"With --other: how many nights from today on (default "
                                  f"{CHECK_DAYS})."),
    base: str = _BASE,
    weekend_base: str = _WEEKEND_BASE,
) -> None:
    """Take prices the calendar shows over as saved periods. The platform is only read."""
    ctx = Ctx()
    start, end = _day(from_, "--from"), _day(to, "--to")
    if other == bool(start or end) or bool(start) != bool(end):
        raise RentalkitError(
            "Say what to take over: the prices of one span with --from and --to, or with "
            "--other every price that `rentalkit prices periods check` lists under other "
            "prices.")
    backend = ctx.backend()
    if start and end:
        if days is not None or base is not None or weekend_base is not None:
            raise RentalkitError(
                "--days, --base and --weekend-base go with --other, not with --from and --to.")
        saved = saved_periods.adopt(backend, ctx.store, start, end, name=name)
        nothing = f"{backend.name} shows no price between {start} and {end}"
    else:
        today = ctx.config.today()
        found = saved_periods.check(
            backend, ctx.store, first=today,
            last=today + timedelta(days=(days or CHECK_DAYS) - 1),
            nightly=_amount(base, "--base"), weekend=_amount(weekend_base, "--weekend-base"))
        # Why the platform could not say its ordinary price, before the refusal for it.
        for problem in (found.defaults.problems if found.defaults else ()):
            err.print(f"[yellow]note:[/yellow] {escape(problem)}", highlight=False)
        saved = saved_periods.save_other(ctx.store, found, name=name)
        nothing = (f"{backend.name} shows no other price between {found.first} and "
                   f"{found.last}")
    if not saved:
        out.print(f"{nothing}: nothing was saved.", highlight=False)
        return
    out.print(_periods_table(saved, f"Taken over from the calendar of {backend.name}"))
    out.print(f"{_count(len(saved))} saved. {backend.name} was only read: nothing was written.")


@periods_app.command("set")
@guarded
def periods_set(
    period_name: str = _PERIOD_NAME,
    ids: list[int] = _PERIOD_IDS,
    year: int = _PERIOD_YEAR,
    new_name: str = typer.Option(None, "--name", help="The new name."),
    moves: str = typer.Option(
        None, "--moves",
        help="How the periods move to another year: date (the same dates), easter (the same "
             "distance from Easter Sunday) or weekday (the same weekday near the same date)."),
) -> None:
    """Give saved periods another name or another way to move to the next year.

    Only the list changes.
    """
    ctx = Ctx()
    chosen = saved_periods.select(ctx.store, name=period_name, ids=ids or (), year=year)
    count = saved_periods.change(ctx.store, chosen, name=new_name, moves=moves)
    out.print(_periods_table(ctx.store.periods(ids=[period.id for period in chosen]),
                             "Changed"))
    out.print(f"{_count(count)} changed. Only the list changed: the calendar was not touched.")


@periods_app.command("reuse")
@guarded
def periods_reuse(
    year: int = typer.Option(None, "--year",
                             help="The year to make the file for: all its nights."),
    from_: str = typer.Option(None, "--from", help="Or a span: its first night, YYYY-MM-DD."),
    to: str = typer.Option(None, "--to", help="Its last night, YYYY-MM-DD."),
    years: int = typer.Option(
        1, "--years", help="By how many years the saved periods are moved: 1 takes those of "
                           "the year before the span."),
    raise_: str = typer.Option("0", "--raise", metavar="PERCENT",
                               help="Raise every price by this many per cent."),
    round_: str = typer.Option("1", "--round", metavar="STEP",
                               help="Round every price to a whole multiple of this: 1, 5, "
                                    "0.5; 0.01 leaves the prices as they are."),
    out_file: Path = typer.Option(..., "--out", help="The price file to write."),
) -> None:
    """Write a price file for another span, made of the saved periods.

    Nothing is written to the platform: the file is for `rentalkit prices push`.
    """
    ctx = Ctx()
    start, end = _day(from_, "--from"), _day(to, "--to")
    if (year is None) == (start is None and end is None) or (start is None) != (end is None):
        raise RentalkitError(
            "Say which nights the file is for: a whole year with --year, or a span with "
            "--from and --to.")
    if year is not None:
        if not date.min.year <= year <= date.max.year:
            raise RentalkitError(f"--year {year} is not a year.")
        start, end = date(year, 1, 1), date(year, 12, 31)
    assert start and end
    saved = ctx.store.periods()
    result = periods.reuse(
        saved, start, end, years=years, raise_pct=raise_, round_to=round_,
        today=ctx.config.today(), min_price=ctx.config.prices.min_price,
        max_price=ctx.config.prices.max_price)
    if not result.periods:
        raise RentalkitError(f"{periods.nothing_to_reuse(saved, start, end, years)} No file "
                             "was written.")
    replaced = out_file.exists()
    try:
        out_file.write_text(periods.write_csv(result.periods), encoding="utf-8", newline="")
    except OSError as exc:
        raise RentalkitError(f"cannot write {out_file}: {exc.strerror or exc}") from None
    out.print(_periods_table(result.periods, f"Periods for {start} .. {end}"))
    out.print(f"Wrote {_count(len(result.periods))} to {escape(str(out_file))}"
              f"{', in place of the file that was there' if replaced else ''}.",
              highlight=False, soft_wrap=True)
    for note in result.notes:
        err.print(f"[yellow]note:[/yellow] {escape(note)}", highlight=False)
    out.print("Nothing was written to the platform. Look at the file, then see what it would "
              f"change: `rentalkit prices push {escape(str(out_file))}` (a dry run).",
              highlight=False, soft_wrap=True)


@periods_app.command("remove")
@guarded
def periods_remove(
    period_name: str = _PERIOD_NAME,
    ids: list[int] = _PERIOD_IDS,
    year: int = _PERIOD_YEAR,
    price: str = typer.Option(
        None, "--price", metavar="PRICE",
        help="The ordinary price to write back, where the platform does not say it."),
    weekend_price: str = typer.Option(
        None, "--weekend-price", metavar="PRICE",
        help="The ordinary price for the nights of Friday and Saturday."),
    min_stay: int = typer.Option(
        None, "--min-stay", metavar="NIGHTS",
        help="The minimum stay to write on the nights of periods that had one. Default: "
             "what the platform says its default is."),
    keep_min_stay: bool = typer.Option(False, "--keep-min-stay",
                                       help="Leave the minimum stay as the calendar has it."),
    apply: bool = typer.Option(False, "--apply", help="Really write. Default is a dry run."),
) -> None:
    """Take saved periods out of the calendar. Default is a dry run.

    No platform can clear a price through its API, so the ordinary price is written back
    as a fixed price over the nights of the periods from today on. With --apply, after
    the typed word, the write and the check, the periods are taken off the list.
    """
    ctx = Ctx()
    chosen = saved_periods.select(ctx.store, name=period_name, ids=ids or (), year=year)
    backend = ctx.backend()
    plan = saved_periods.removal(
        backend, ctx.store, chosen, today=ctx.config.today(),
        min_price=ctx.config.prices.min_price, max_price=ctx.config.prices.max_price,
        price=price, weekend_price=weekend_price, min_stay=min_stay,
        keep_min_stay=keep_min_stay)
    out.print(_periods_table(chosen, "Periods to take out of the calendar"))
    _print_plan(plan)
    if not apply:
        out.print("[bold]Dry run:[/bold] nothing was changed. Re-run with --apply to write "
                  "the ordinary price back and take the periods off the list.")
        return
    gone = f"{_count(len(chosen))} taken off the list."
    if plan.dates_changed == 0:
        saved_periods.apply_removal(backend, ctx.store, plan, chosen)
        out.print(f"Nothing to change: {backend.name} already shows the ordinary price on "
                  f"every night, so nothing was written. {gone}")
        return
    answer = typer.prompt(f"Type 'apply' to write the ordinary price back on "
                          f"{plan.dates_changed} date(s) on {backend.name}")
    if answer.strip() != "apply":
        out.print("Cancelled: nothing was changed.")
        raise typer.Exit(1)
    _say_settle(backend)
    done = saved_periods.apply_removal(backend, ctx.store, plan, chosen)
    assert done is not None
    _print_written(backend, plan, done)
    out.print(gone)


@periods_app.command("forget")
@guarded
def periods_forget(
    period_name: str = _PERIOD_NAME,
    ids: list[int] = _PERIOD_IDS,
    year: int = _PERIOD_YEAR,
) -> None:
    """Take saved periods off the list. The calendar is not touched."""
    ctx = Ctx()
    chosen = saved_periods.select(ctx.store, name=period_name, ids=ids or (), year=year)
    count = saved_periods.forget(ctx.store, chosen)
    out.print(f"{_count(count)} taken off the list. The calendar of the platform was not "
              "touched: the prices on these nights stay as they are there.")


# ------------------------------------------------------------------ price history

history_app = typer.Typer(invoke_without_command=True,
                          help="The price history: what every night cost, and what it cost "
                               "before. Without a command: the numbers and the changes.")
prices_app.add_typer(history_app, name="history")
HISTORY_CHANGES = 30


def _when(ctx: Ctx, moment: Any) -> str:
    return moment.astimezone(ctx.config.tz).strftime("%Y-%m-%d %H:%M")


def _numbers_table(rows: list[price_history.Numbers], title: str, first: str) -> Table:
    table = Table(title=title)
    for column in (first, "from", "to"):
        table.add_column(column)
    for column in ("nights", "average", "lowest", "highest", "average at first", "change",
                   "nights changed", "times changed"):
        table.add_column(column, justify="right")
    for row in rows:
        pct = row.change_pct
        table.add_row(
            escape(row.label), row.start.isoformat(), row.end.isoformat(), str(row.nights),
            _money(row.average), _money(row.lowest), _money(row.highest),
            _money(row.first_average), "" if pct is None else f"{pct:+}%",
            str(row.changed), str(row.versions))
    return table


def _write_out(out_file: Path, text: str) -> str:
    """Write a file a command was asked for. Returns the end of the sentence about it."""
    replaced = out_file.exists()
    try:
        out_file.write_text(text, encoding="utf-8", newline="")
    except OSError as exc:
        raise RentalkitError(f"cannot write {out_file}: {exc.strerror or exc}") from None
    return (f"{escape(str(out_file))}"
            f"{', in place of the file that was there' if replaced else ''}.")


@history_app.callback()
@guarded
def history_show(
    context: typer.Context,
    from_: str = typer.Option(None, "--from", help="Only the nights from this one on."),
    to: str = typer.Option(None, "--to", help="Only the nights up to this one."),
    night: str = typer.Option(None, "--night", help="Every version of this one night."),
    first_seen: bool = typer.Option(
        False, "--first-seen", help="Among the changes, also when each night was first seen."),
    limit: int = typer.Option(HISTORY_CHANGES, "--limit", min=1,
                              help="How many of the newest changes are listed."),
) -> None:
    """The history of the prices, as it is stored. Nothing is read from the platform.

    For each month and each saved period: what a night costs now and what it cost when
    it was first seen. Then the changes, newest first.
    """
    if context.invoked_subcommand is not None:
        return
    ctx = Ctx()
    one = _day(night, "--night")
    start, end = (one, one) if one else (_day(from_, "--from"), _day(to, "--to"))
    found = price_history.versions(ctx.store, ctx.config.backend, first=start, last=end)
    if not found:
        out.print(price_history.EMPTY if start is None and end is None
                  else "The price history has no night in this span.",
                  highlight=False, soft_wrap=True)
        return
    if one:
        table = Table(title=f"The versions of {one} ({one:%a}) on {ctx.config.backend}")
        for column, side in (("since", "left"), ("price", "right"), ("min stay", "right"),
                             ("source", "left"), ("audit record", "right")):
            table.add_column(column, justify=side)  # type: ignore[arg-type]
        for version in found:
            table.add_row(_when(ctx, version.seen_at), _money(version.price),
                          "" if version.min_stay is None else str(version.min_stay),
                          version.source,
                          "" if version.audit_id is None else str(version.audit_id))
        out.print(table)
        return
    saved = ctx.store.periods(first=start, last=end)
    out.print(_numbers_table(price_history.by_month(found),
                             f"Prices by month on {ctx.config.backend}", "month"))
    out.print(_numbers_table(price_history.by_period(found, saved),
                             "Prices by saved period", "period"))
    rows = price_history.changes(found, first_seen=first_seen)
    if not rows:
        out.print("No price has changed since the nights were first seen.")
        return
    table = Table(title=f"Changes, newest first ({min(limit, len(rows))} of {len(rows)})")
    for column in ("when", "source", "from", "to"):
        table.add_column(column)
    for column in ("nights", "old price", "new price", "change", "old min stay",
                   "new min stay"):
        table.add_column(column, justify="right")
    for row in rows[:limit]:
        pct = row.change_pct
        table.add_row(
            _when(ctx, row.when),
            row.source + ("" if row.audit_id is None else f" #{row.audit_id}"),
            row.start.isoformat(), row.end.isoformat(), str(row.nights),
            "first seen" if row.first_seen else _money(row.old_price), _money(row.price),
            "" if pct is None else f"{pct:+}%",
            "" if row.old_min_stay is None else str(row.old_min_stay),
            "" if row.min_stay is None else str(row.min_stay))
    out.print(table)


@history_app.command("record")
@guarded
def history_record(
    days: int = typer.Option(CHECK_DAYS, "--days", min=1, max=1100,
                             help="How many nights from today on."),
) -> None:
    """Read the calendar and keep what it shows, where the history says otherwise.

    This is how a price that was changed on the platform itself gets into the history.
    The platform is only read.
    """
    ctx = Ctx()
    today = ctx.config.today()
    done = price_history.record(ctx.backend(), ctx.store, today,
                                today + timedelta(days=days - 1))
    out.print(f"{_count(done.nights, 'night')} read from {ctx.backend().name}: "
              f"{done.added} new or changed, kept in the price history.")


@history_app.command("file")
@guarded
def history_file(
    as_of: str = typer.Option(
        None, "--as-of", metavar="DAY",
        help="The prices as they were at the end of this day (2026-12-03), or at a moment "
             "(2026-12-03T10:15). Left out: as they are now."),
    from_: str = typer.Option(None, "--from", help="Only the nights from this one on."),
    to: str = typer.Option(None, "--to", help="Only the nights up to this one."),
    out_file: Path = typer.Option(..., "--out", help="The price file to write."),
) -> None:
    """Write the prices of the history as a price file: as they are, or as they were.

    Nothing is written to the platform: the file is for `rentalkit prices push` (to go
    back to earlier prices) and for `rentalkit prices periods import` (to use them for
    another year).
    """
    ctx = Ctx()
    start, end = _day(from_, "--from"), _day(to, "--to")
    when = (price_history.moment(as_of, ctx.config.tz) if as_of
            else price_history.moment("9999-12-31"))
    found = price_history.versions(ctx.store, ctx.config.backend, first=start, last=end)
    made = price_history.periods_as_of(found, ctx.store.periods(first=start, last=end), when)
    if not made:
        raise RentalkitError(
            "The price history knows no night of this span "
            f"{'as of ' + as_of if as_of else 'yet'}. No file was written.")
    written = _write_out(out_file, periods.write_csv(made))
    out.print(_periods_table(made, "Prices as of " + (as_of or "now")))
    out.print(f"Wrote {_count(len(made))} to {written}", highlight=False, soft_wrap=True)
    out.print("Nothing was written to the platform.")


@history_app.command("csv")
@guarded
def history_csv(
    from_: str = typer.Option(None, "--from", help="Only the nights from this one on."),
    to: str = typer.Option(None, "--to", help="Only the nights up to this one."),
    out_file: Path = typer.Option(..., "--out", help="The CSV file to write."),
) -> None:
    """Write every version of every night as a CSV, for a spreadsheet."""
    ctx = Ctx()
    start, end = _day(from_, "--from"), _day(to, "--to")
    found = price_history.versions(ctx.store, ctx.config.backend, first=start, last=end)
    if not found:
        raise RentalkitError("The price history has no night in this span. No file was "
                             "written.")
    written = _write_out(out_file, price_history.write_csv(
        found, ctx.store.periods(first=start, last=end)))
    out.print(f"Wrote {_count(len(found), 'row')} to {written}", highlight=False,
              soft_wrap=True)


# ----------------------------------------------------------------------- calendar


def _span(from_: str | None, to: str | None, days: int, today: date) -> tuple[date, date]:
    first = _day(from_, "--from") or today
    last = _day(to, "--to") or first + timedelta(days=days - 1)
    return first, last


@calendar_app.command("closed")
@guarded
def calendar_closed(
    from_: str = typer.Option(None, "--from", help="The first night. Left out: today."),
    to: str = typer.Option(None, "--to", help="The last night. Left out: --days nights."),
    days: int = typer.Option(CHECK_DAYS, "--days", min=1, max=1100,
                             help="How many nights from the first one on, without --to."),
    blocked: bool = typer.Option(False, "--blocked", help="Leave the reserved nights out."),
) -> None:
    """The nights that cannot be booked, as the calendar of the platform shows them now:
    reserved, blocked, or closed without a reason given. Nothing is written."""
    ctx = Ctx()
    backend = ctx.backend()
    first, last = _span(from_, to, days, ctx.config.today())
    found = availability.read(backend, ctx.store, first, last)
    if blocked:
        found = [run for run in found if run.reason != availability.RESERVED]
    if not found:
        out.print(f"No {'blocked' if blocked else 'closed'} night on {backend.name} from "
                  f"{first} to {last}.")
        return
    table = Table(title=f"Closed nights on {backend.name}, {first} to {last}")
    for column in ("from", "to"):
        table.add_column(column)
    table.add_column("nights", justify="right")
    table.add_column("why")
    for run in found:
        table.add_row(run.start.isoformat(), run.end.isoformat(), str(run.nights), run.reason)
    out.print(table)
    count = sum(run.nights for run in found if run.reason != availability.RESERVED)
    if count and availability.supported(backend):
        out.print(f"{_count(count, 'night')} that can be opened. To open some of them: "
                  "`rentalkit calendar open --from ... --to ...` (a dry run first).")


def _change_nights(from_: str, to: str | None, apply: bool, *, available: bool) -> None:
    """`calendar open` and `calendar block`: the plan, and with --apply the write."""
    ctx = Ctx()
    backend = ctx.backend()
    first = _day(from_, "--from")
    assert first
    last = _day(to, "--to") or first
    plan = availability.make_plan(backend, ctx.store, first, last, today=ctx.config.today(),
                                  available=available)
    verb = plan.verb
    for note in plan.notes:
        out.print(f"[yellow]note:[/yellow] {note}")
    if not plan.nights:
        state = "can be booked" if available else "cannot be booked"
        out.print(f"No night to {verb} from {first} to {last}"
                  + (f": {_count(plan.already, 'night')} {state} already."
                     if plan.already else "."))
        return
    table = Table(title=f"Nights to {verb} on {backend.name}")
    for column in ("from", "to"):
        table.add_column(column)
    table.add_column("nights", justify="right")
    for run in plan.to_change:
        table.add_row(run.start.isoformat(), run.end.isoformat(), str(run.nights))
    out.print(table)
    if available:
        out.print("They get the price and the minimum stay the calendar holds for them: "
                  f"`rentalkit prices show --from {first} --to {last}` shows both.")
    if not apply:
        out.print(f"[bold]Dry run:[/bold] nothing was changed. Re-run with --apply to {verb}.")
        return
    answer = typer.prompt(
        f"Type '{verb}' to {'make' if available else 'close'} "
        f"{_count(len(plan.nights), 'night')} "
        f"{'bookable ' if available else ''}on {backend.name}")
    if answer.strip() != verb:
        out.print("Cancelled: nothing was changed.")
        raise typer.Exit(1)
    _say_settle(backend)
    done = availability.apply_plan(backend, ctx.store, plan)
    out.print(availability.outcome(backend.name, plan, done))
    if not done.verified:
        raise typer.Exit(1)


@calendar_app.command("open")
@guarded
def calendar_open(
    from_: str = typer.Option(..., "--from", help="The first night to open, YYYY-MM-DD."),
    to: str = typer.Option(None, "--to", help="The last night. Left out: the first alone."),
    apply: bool = typer.Option(False, "--apply", help="Really write. Default is a dry run."),
) -> None:
    """Make the closed nights of a span bookable again; write only with --apply.

    A reserved night and a night that lies in a stay are left as they are: the stays
    are asked from the platform for this. The price and the minimum stay of a night do
    not change: look at them before you open it.
    """
    _change_nights(from_, to, apply, available=True)


@calendar_app.command("block")
@guarded
def calendar_block(
    from_: str = typer.Option(..., "--from", help="The first night to block, YYYY-MM-DD."),
    to: str = typer.Option(None, "--to", help="The last night. Left out: the first alone."),
    apply: bool = typer.Option(False, "--apply", help="Really write. Default is a dry run."),
) -> None:
    """Close the nights of a span that can be booked now; write only with --apply.

    A night that is closed already is left as it is. `rentalkit calendar open` opens a
    blocked night again.
    """
    _change_nights(from_, to, apply, available=False)


# ----------------------------------------------------------------------- messages

# Which conversations a sync reads: said the same way by every command that reads them.
DAYS_HELP = "Read the conversations of the stays that have not ended before this many days ago."
AHEAD_HELP = ("Read the conversations of the stays that do not begin after this many days "
              "from now.")


def _print_unread(ctx: Ctx, backend: RentalBackend, result: messages.MessageSync) -> None:
    """Say which conversations could not be read and why: booking codes and status codes
    only. The advice is to run the command again, not to wait for the scheduled sync,
    which may not reach the days this command was asked for. One the platform refuses
    again and again gets the sentence that is true for it: asking again changes nothing."""
    if not result.failed:
        return
    refused = messages.refused_in_a_row(ctx.store, backend.name, result)
    for_good = {result.codes[reservation_id]: result.reasons[reservation_id]
                for reservation_id, times in refused.items() if times >= MAX_REFUSALS}
    others = [reservation_id for reservation_id in result.failed
              if result.codes.get(reservation_id) not in for_good]
    if others:
        err.print(f"[yellow]warning:[/yellow] {len(others)} conversation(s) could not be "
                  f"read: {escape(result.failures(others))}. Nothing is lost: run the command "
                  "again. `rentalkit docs check` names the stays whose conversation was "
                  "never read.", highlight=False)
    # Never read and refused again: put aside by this run or an earlier one. Only where
    # the backend hands out pictures: that sentence is about them, and the command it
    # names is refused elsewhere, where every run still asks for the conversation.
    aside = (ctx.store.refused_threads(backend.name)
             if backend.capabilities().attachments else {})
    put_aside = {key: answer for key, answer in for_good.items() if key in aside}
    read_before = {key: answer for key, answer in for_good.items() if key not in aside}
    if put_aside:
        err.print(f"[yellow]warning:[/yellow] {escape(_put_aside(put_aside))}",
                  highlight=False)
    if read_before:
        err.print("[yellow]warning:[/yellow] "
                  f"{escape(sync_service.refused_note(backend, read_before))}", highlight=False)


def _relists(result: messages.MessageSync) -> int:
    """How many conversations the download step may read again after this reading. None
    when the reading has just given up because the platform does not answer: each try
    would cost minutes, and what waits for one of them waits for the next run."""
    return 0 if result.gave_up else MANUAL_RELISTS


def _stamp(ctx: Ctx, message: Any) -> str:
    if message.sent_at is None:
        return "?"
    return message.sent_at.astimezone(ctx.config.tz).strftime("%Y-%m-%d %H:%M")


# Conversations a command run by hand reads again to get links that still work. The
# scheduled sync reads fewer (documents.MAX_RELISTS) and leaves the rest for its next run.
MANUAL_RELISTS = 300


def _print_earlier(result: documents.DocSync) -> None:
    """What a run with --past did about the conversations an earlier version stored as
    text: how many it read again, how many are left, and which could not be read. The
    ones that are put aside are named by the command itself (see `docs_sync`)."""
    failed = result.earlier_failed
    waiting = result.earlier_left - len(failed)
    if result.earlier_read:
        out.print(f"Read {result.earlier_read} earlier conversation(s) again to find their "
                  "attachments.")
        if waiting > 0:
            out.print(f"{waiting} more {'is' if waiting == 1 else 'are'} still to be read: "
                      "run `rentalkit docs sync --past` again.")
    elif waiting > 0:
        out.print(f"{waiting} earlier conversation(s) {'is' if waiting == 1 else 'are'} still "
                  "to be read to find their attachments: run `rentalkit docs sync --past` "
                  "again.")
    if failed:
        # Not "at the next run": they come after all the others (Store.unchecked_threads).
        err.print(f"[yellow]warning:[/yellow] {len(failed)} earlier conversation(s) could not "
                  f"be read this time: {escape(', '.join(failed))}. They are tried again "
                  "after the others have been read; `rentalkit docs sync --reservation "
                  "<code>` reads one of them and says what the platform answers.")


def _put_aside(refused: dict[str, str], limit: int = 10) -> str:
    """The sentence about conversations the platform refused more than once: they are no
    longer asked for with the others, and this is what can still be done."""
    shown = ", ".join(f"{key}: {answer}" for key, answer in list(refused.items())[:limit])
    more = f" and {len(refused) - limit} more" if len(refused) > limit else ""
    return (f"{len(refused)} conversation(s) are put aside: the platform refused "
            f"{'it' if len(refused) == 1 else 'each of them'} {MAX_REFUSALS} "
            f"times ({shown}{more}), so whatever pictures they hold cannot be fetched from "
            "it. They are no longer counted among the ones still to be read. `rentalkit docs "
            "sync --reservation <code>` asks for one again; a picture saved from the booking "
            "platform is filed with `rentalkit docs add <code> <files>`.")


def _never_read_hint(ctx: Ctx, backend_name: str) -> str | None:
    """A sentence about ended stays whose conversation was never read, naming the
    commands that read them; None when there is no such stay."""
    stays = documents.never_read(ctx.store, backend_name, ctx.config.today())
    if not stays:
        return None
    # The oldest comes first. A sync of this many days reaches back to its arrival.
    days = max((ctx.config.today() - stays[0].arrival).days, 1)
    codes = ", ".join(stay.key for stay in stays[:5]) + (", ..." if len(stays) > 5 else "")
    return (f"{len(stays)} ended stay(s) have no message stored here: their conversations "
            f"were never read ({codes}). `rentalkit messages sync --days {days}` reads the "
            f"conversation of every stay of the last {days} days and downloads its pictures; "
            "`rentalkit docs sync --reservation <code>` does it for one stay.")


def _unknown_pictures(ctx: Ctx, found: diagnose.Report, key: str | None) -> list[str]:
    """What the attachments check cannot count, in sentences that name the command for
    it: a conversation that was never read, and stored conversations without a reading
    on record (an earlier version kept no record of what older conversations announce)."""
    refused = ctx.store.refused_threads(found.backend)
    if key:
        if key in refused:
            return [f"The conversation of {key} is put aside: the platform refused it "
                    f"{MAX_REFUSALS} times ({refused[key]}). `rentalkit docs "
                    f"sync --reservation {key}` asks for it again; a picture saved from the "
                    f"booking platform is filed with `rentalkit docs add {key} <files>`."]
        if not found.messages and key not in ctx.store.read_threads(found.backend):
            return [f"The conversation of {key} was never read here: `rentalkit docs sync "
                    f"--reservation {key}` reads it and downloads its pictures."]
        if found.unchecked:
            return [f"The conversation of {key} has no reading on record (an earlier version "
                    "stored older conversations as text only), so its attachments may not be "
                    f"counted above: `rentalkit docs sync --reservation {key}` reads it again "
                    "and downloads its pictures."]
        return []
    notes: list[str] = []
    if found.unchecked:
        notes.append(f"{found.unchecked} stored conversation(s) have no reading on record "
                     "(an earlier version stored older conversations as text only), so their "
                     "attachments may not be counted above: `rentalkit docs sync --past` reads "
                     "them again and downloads the pictures.")
    if refused:
        notes.append(_put_aside(refused))
    hint = _never_read_hint(ctx, found.backend)
    return [*notes, hint] if hint else notes


def _doc_ids(ids: list[int], limit: int = 20) -> str:
    """The documents a line of the check is about: all the ids when they are few."""
    shown = ", ".join(str(doc_id) for doc_id in ids[:limit])
    more = f" and {len(ids) - limit} more" if len(ids) > limit else ""
    return f"document{'s' if len(ids) > 1 else ''} {shown}{more}"


def _print_doc_sync(result: documents.DocSync) -> None:
    _print_earlier(result)
    out.print(f"Documents: {result.stored} stored, {result.duplicates} duplicate(s), "
              f"{len(result.failed)} failed (will retry).")
    if result.discarded:
        out.print(f"{result.discarded} file(s) stored earlier were not documents (the answer "
                  "of a link that had expired): removed, and asked for again.")
    if result.later:
        out.print(f"{result.later} attachment(s) wait for the next run: their conversations "
                  "were not read again in this one.")
    if result.missed:
        err.print(f"[yellow]warning:[/yellow] {len(result.missed)} attachment(s) could not "
                  f"be downloaded. Message ids: {', '.join(result.missed)}. "
                  "`rentalkit docs check` says why for each; `rentalkit docs sync "
                  "--retry-missed` tries them again.")
    if result.skipped:
        out.print(f"{result.skipped} attachment(s) of stays outside the sync window are known "
                  "and were not downloaded: `rentalkit docs sync --reservation <code>` "
                  "fetches those of one stay, `rentalkit docs sync --past` those of all.")


@messages_app.command("sync")
@guarded
def messages_sync(
    days: int = typer.Option(60, "--days", help=DAYS_HELP),
    ahead: int = typer.Option(messages.AHEAD_DAYS, "--ahead", metavar="DAYS", help=AHEAD_HELP),
) -> None:
    """Read the conversations of the stays that touch the days from --days ago to --ahead
    days from now, then download any new attachment."""
    ctx = Ctx()
    backend = ctx.backend()
    result = messages.sync_messages(backend, ctx.store, today=ctx.config.today(), days=days,
                                    ahead_days=ahead)
    out.print(f"Synced {result.threads} thread(s), {result.new_messages} new message(s).")
    _print_unread(ctx, backend, result)
    if backend.capabilities().attachments:
        _print_doc_sync(documents.sync_documents(backend, ctx.store, ctx.vault,
                                                 fresh=result.fresh_attachments,
                                                 relists=_relists(result),
                                                 failed_before=set(result.codes.values())))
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
    attached: dict[str, list[Any]] = {}
    for row in ctx.store.thread_attachments(res.key):
        attached.setdefault(row.message_id, []).append(row)
    for message in ctx.store.thread(res.key, ctx.config.backend):
        colour = {"guest": "cyan", "host": "green"}.get(message.sender.value, "dim")
        note = ""
        if message.unchecked:
            note = (f" [yellow](sent from here, but the conversation at {message.backend} could "
                    "not be read since: it may not have reached the guest)[/yellow]")
        elif message.unconfirmed:
            note = (f" [yellow](sent from here, but not in the conversation at {message.backend} "
                    "minutes later: it may not have reached the guest)[/yellow]")
        elif message.pending:
            note = f" [dim](handed to {message.backend}, being delivered)[/dim]"
        out.print(f"[{colour}]{_stamp(ctx, message)} {message.sender.value}[/{colour}]{note}")
        if message.body:
            out.print(escape(message.body), highlight=False)
        for row in attached.get(message.id, []):
            out.print(f"[dim]attachment: {escape(documents.describe(row))}[/dim]",
                      highlight=False)
        out.print()
    waiting = [row for rows in attached.values() for row in rows
               if row.status in ("pending", "missed", "skipped")]
    if waiting:
        out.print(f"{len(waiting)} attachment(s) of this conversation are not stored: "
                  f"`rentalkit docs sync --reservation {res.key}` asks for them again.")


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
    backend = ctx.backend()
    sent = messages.send_message(backend, ctx.store, res, body, deliver=send)
    if sent and messages.in_delivery(ctx.store.thread(res.key, backend.name)):
        out.print(f"[green]Handed to {backend.name}[/green], which delivers it in the "
                  "background. It is kept here as it was sent. If the conversation does not "
                  "show it by then, the conversation page says so after the next sync that "
                  "runs five minutes or more from now.")
    elif sent:
        out.print(f"[green]Sent through {backend.name}.[/green]")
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
    retry_missed: bool = typer.Option(
        False, "--retry-missed",
        help="Also try again what could not be downloaded before. Each conversation is "
             "read again first, for the links the platform hands out now."),
    past: bool = typer.Option(
        False, "--past",
        help="Also fetch the pictures of earlier stays: the conversations an earlier "
             "version stored as text are read again to find their attachments, and the "
             "pictures of stays outside the days the sync covers are downloaded. It says "
             "how many conversations are left; run it again until none is."),
    reservation: str = typer.Option(
        None, "--reservation", metavar="CODE",
        help="Ask the platform for this conversation again and store every picture in it "
             "that is not stored yet, whatever the age of the stay."),
) -> None:
    """Download every attachment not stored yet.

    A conversation is read again before its pictures are asked for, because a link the
    platform handed out earlier may have stopped working.
    """
    ctx = Ctx()
    for warning in ctx.config.docs_dir_warnings():
        err.print(f"[yellow]warning:[/yellow] {warning}")
    if reservation:
        res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
        result = documents.fetch_thread(ctx.backend(), ctx.store, ctx.vault, res)
        if not ctx.store.thread_attachments(res.key):
            out.print(f"{ctx.backend().name} reports no attachment in the conversation of "
                      f"{res.key}. If the booking platform shows pictures there, save them "
                      f"from it and add them: `rentalkit docs add {res.key} <files>`.")
            return
        _print_doc_sync(result)
        return
    backend = ctx.backend()
    _print_doc_sync(documents.sync_documents(backend, ctx.store, ctx.vault,
                                             retry_missed=retry_missed, past=past,
                                             relists=MANUAL_RELISTS))
    if not past:
        return
    # Every conversation that is put aside, at every run: this run reads none of them,
    # whichever command put them aside, and the owner must not take the pictures of
    # earlier stays for complete. Said where `docs check` says it, next to the hint.
    aside = ctx.store.refused_threads(backend.name)
    if aside:
        out.print(_put_aside(aside), highlight=False, markup=False)
    # A stay whose conversation was never read has no picture on record to ask for: this
    # command cannot get at it, so it names the ones that can.
    hint = _never_read_hint(ctx, backend.name)
    if hint:
        out.print(hint, highlight=False, markup=False)


@docs_app.command("dismiss")
@guarded
def docs_dismiss(
    reservation: str = typer.Argument(..., help="Backend id or Airbnb code."),
    message: str = typer.Option(None, "--message", metavar="ID",
                                help="Only the attachments of this message."),
) -> None:
    """Stop reporting attachments that could not be downloaded (you added the picture by
    hand, or do not need it). Nothing is deleted."""
    ctx = Ctx()
    res = reservations.resolve(ctx.store, reservation, ctx.config.backend)
    count = ctx.store.dismiss_attachments(res.key, message_id=message)
    out.print(f"{count} attachment(s) of {res.key} marked as dealt with."
              if count else f"{res.key} has no attachment that could not be downloaded.")


@docs_app.command("check")
@guarded
def docs_check(
    reservation: str = typer.Option(None, "--reservation", metavar="CODE",
                                    help="Only this conversation."),
    try_links: int = typer.Option(
        0, "--try", metavar="N",
        help="Also try up to N of the attachments that are not stored, now, and say what "
             "the platform answers. Nothing is stored."),
) -> None:
    """What became of every attachment guests sent, and why some are not stored.

    The output holds no name, no message text, no whole link and no token, so it can be
    passed on when asking for help.
    """
    ctx = Ctx()
    key = None
    if reservation:
        key = reservations.resolve(ctx.store, reservation, ctx.config.backend).key
    backend = ctx.backend()
    found = diagnose.report(ctx.store, backend.name, res_key=key)

    def say(text: str = "") -> None:
        out.print(text, highlight=False, markup=False, soft_wrap=True)

    say(f"Attachments check, backend {found.backend}. No names, message texts or whole "
        "links are shown.")
    say(f"Messages stored: {found.messages} in {found.conversations} conversation(s). "
        f"Last sync: {ctx.store.get_meta(sync_service.LAST_SYNC_KEY, found.backend) or 'never'}")
    total = sum(found.counts.values())
    states = ", ".join(f"{name} {found.counts.get(name, 0)}"
                       for name in ("stored", "duplicate", "pending", "missed", "skipped",
                                    "purged", "dismissed", "ignored"))
    say(f"Attachments the messages announce: {total} ({states})")
    # Only where the channel manager passes pictures on is there anything to read again.
    unknown = _unknown_pictures(ctx, found, key) if backend.capabilities().attachments else []
    for note in unknown:
        say(note)
    if not total and not (unknown and (key or found.unchecked or found.refused)):
        say("No stored message announces an attachment. If the booking platform shows "
            "pictures in a conversation, the fields below tell whether the channel manager "
            "passes them on at all.")
    for other, count in found.elsewhere.items():
        say(f"Recorded while {other} was the backend: {count} more attachment(s).")
    on_disk = diagnose.stored(ctx.store, ctx.vault, res_key=key)
    kinds = ", ".join(f"{ext} {count}" for ext, count in on_disk.kinds.items())
    say(f"Documents on disk: {on_disk.total}" + (f" ({kinds})" if kinds else ""))
    for problem, ids in on_disk.affected.items():
        say(f"- {len(ids)} document(s): {problem} ({_doc_ids(ids)}). "
            f"{diagnose.ADVICE[problem]}")
    if on_disk.total and not on_disk.problems:
        say("- every one of them can be opened")
    if on_disk.converted:
        say(f"- {on_disk.converted} picture(s) are of a kind browsers do not draw (HEIC, "
            "TIFF): the web pages show them as JPEG, "
            + ("which works here" if documents.can_convert()
               else "which needs the packages of `uv sync --extra ocr`"))
    say()
    for line in found.lines:
        row = line.row
        if row.status in ("stored", "duplicate"):
            continue
        say(f"- {row.res_key} (arrival {line.arrival}) message {row.message_id} #{row.idx}: "
            f"{row.status}, {row.attempts} tr{'y' if row.attempts == 1 else 'ies'}, "
            f"{line.link}; reason: {row.error or 'none recorded'}")
    say()
    say("Fields in the channel manager's own message data whose name suggests a file:")
    for path, (count, shapes) in found.fields.items():
        say(f"- {path}: in {count} message(s); {'; '.join(shapes)}")
    if not found.fields:
        say("- none")
    links = ", ".join(f"{host} x{count}" for host, count in found.file_links.items())
    say(f"Links to picture or PDF files inside guest message texts: {links or 'none'} "
        f"(other links in guest texts: {found.other_links})")
    say(f"Messages whose own data holds a picture tag (HTML): {found.embedded}")
    if try_links > 0:
        open_lines = [line for line in found.lines
                      if line.row.status in ("missed", "pending", "skipped")][:try_links]
        say()
        say(f"Trying {len(open_lines)} attachment(s) now, each after reading its "
            "conversation again (nothing is stored):")
        prober = diagnose.Prober(backend, ctx.store)
        for line in open_lines:
            row = line.row
            say(f"- {row.res_key} message {row.message_id} #{row.idx}: {prober.probe(row)}")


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


# `guests scan` prints a line of progress after each of this many documents.
SCAN_PROGRESS_EVERY = 10


@guests_app.command("scan")
@guarded
def guests_scan(
    reservation: str = typer.Option(None, "--reservation", help="Only this reservation."),
    rescan: bool = typer.Option(False, "--rescan", help="Read again what was read before."),
) -> None:
    """Read the stored documents on this machine and propose guests from them.

    With `retention_days` set, the documents of a stay that ended longer ago than that
    are read only when the stay is named with --reservation.
    """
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

    def progress(done: int, total: int) -> None:
        # Reading takes seconds for each document: say now and then how far it is.
        if done % SCAN_PROGRESS_EVERY == 0 and done < total:
            out.print(f"{done} of {total} document(s) read ...")

    result = guest_service.scan_documents(
        ctx.store, ctx.vault, guest_service.default_reader(ctx.config), res_key=key,
        rescan=rescan, progress=progress,
        kept_from=guest_service.retention_cutoff(ctx.config))
    out.print(f"Read {result.documents} document(s): {result.recognised} with a person in it, "
              f"{result.nothing_found} with nothing readable, {result.failed} failed. "
              f"{result.guests_added} guest(s) added, {result.guests_completed} completed.")
    if result.beyond_retention:
        days = ctx.config.retention_days
        out.print(f"{result.beyond_retention} document(s) were not read: they belong to stays "
                  f"that ended more than {days} day(s) ago, whose guest data is erased "
                  f"(`retention_days = {days}`). `rentalkit guests scan --reservation <code>` "
                  "reads the documents of one such stay.")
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
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(response.content)
    except OSError as exc:
        raise RentalkitError(
            f"cannot write {target}: {exc.strerror or type(exc).__name__}. Set "
            "`ocr_data_dir` in the configuration to a folder you may write to.") from exc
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
    # The country an installed export profile is written for stands in for a config that
    # names none, so this list asks for what the export will need.
    home = ctx.config.home_country or exports.home_country(ctx.config.exports_dir)
    for stay in guest_service.stays(ctx.store, ctx.vault, start, end, home):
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
            # Without personal data: the purge emptied it, or it never held any.
            state = "personal data erased" if entry.erased else "head count"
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


NO_PROFILE_HELP = (
    "No export profile is installed yet. A profile describes one file an office or a "
    "portal accepts. If you have a profile bundle (a folder or a zip file), install it "
    "with `rentalkit export install <folder or zip>`; you only write a profile yourself "
    "for a file format nobody has described yet (README, \"Export files\")."
)
# What a command adds when the file it was to write could not be written.
WRITE_ELSEWHERE = ("Give --out <path>: a file in a folder that is there and that you may "
                   "write to.")


def _cannot_write(target: Path, exc: OSError) -> RentalkitError:
    """One line for a file given with --out that could not be written: the system's own
    reason, without the path it repeats."""
    return RentalkitError(
        f"cannot write {target}: {exc.strerror or type(exc).__name__}. {WRITE_ELSEWHERE}")


def _write_owner_only(target: Path, text: str) -> None:
    """Write a file that only its owner can read, from the first byte on: one made with
    the usual rights and closed afterwards could be read in between."""
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(target, 0o600)  # a file that was there before keeps its rights otherwise


def _print_todo(todo: dict[str, list[str]]) -> None:
    for name, missing in todo.items():
        for value in map(escape, missing):  # a name the profile chose: text, not markup
            out.print(f"[yellow]to do:[/yellow] profile {name} needs your own {value}: "
                      f"`rentalkit export set {name} {value} <your {value}>`")


def _print_not_usable(problems: list[str]) -> None:
    """Files in the exports folder that are not a usable profile, one line each."""
    for problem in problems:
        out.print(f"[yellow]not usable:[/yellow] {escape(problem)}", soft_wrap=True)


def _not_ready(result: exports.ExportResult, home: str) -> str:
    """What `export run` says when it leaves stays out and so writes no file.

    `guests show` is where to look at the guests a stay has. For a stay with nobody
    registered it shows an empty table, so when the file is a head count by origin the
    line names the command that registers one. `home` is the country whose guests are
    counted by their residence region.
    """
    total, nobody = len(result.problems), len(result.unregistered)
    text = f"{total} reservation(s) are not ready, so no file was written. "
    look = "(`rentalkit guests show <code>`) or pass --partial."
    if result.profile.records != "origin" or not nobody:
        return f"{text}Fix them {look}"
    which = "it" if total == 1 else "them" if nobody == total else f"{nobody} of them"
    region = f", with `--region` for guests from {home}" if home else ""
    text += (f"Nobody is registered for {which}. A head count is enough for this file: "
             f"`rentalkit guests add <code> --nationality XX --count N`{region}. ")
    return text + ("Or pass --partial." if nobody == total else f"Fix the others {look}")


@export_app.command("list")
@guarded
def export_list() -> None:
    """The export profiles found in the exports folder."""
    ctx = Ctx()
    folder = ctx.config.exports_dir
    profiles, broken = exports.find_profiles(folder)
    if not profiles:
        out.print(f"No {'usable ' if broken else ''}export profile in {folder}.")
        _print_not_usable(broken)
        out.print("Correct the file, or install the bundle again: `rentalkit export install "
                  "<folder or zip>`." if broken else NO_PROFILE_HELP)
        return
    table = Table(title=f"Export profiles in {folder}")
    for column in ("name", "one record per", "format", "usual period", "description"):
        table.add_column(column)
    for profile in profiles:
        per = "group of guests with one origin" if profile.records == "origin" else "guest"
        table.add_row(profile.name, per, profile.format, profile.period,
                      escape(profile.description))
    out.print(table)
    written = exports.last_written(ctx.store, ctx.config.tz)
    for profile in profiles:
        if profile.name in written:
            out.print(f"last written: profile {profile.name}: "
                      f"{escape(written[profile.name].text)}")
    _print_todo({p.name: exports.empty_values(p) for p in profiles
                 if exports.empty_values(p)})
    for profile in profiles:
        for problem in exports.table_problems(profile):
            out.print(f"[yellow]to do:[/yellow] profile {profile.name}: {escape(problem)}")
    _print_not_usable(broken)
    out.print("Write a file with `rentalkit export run <name> --month YYYY-MM` "
              "(or `--date YYYY-MM-DD`).")


@export_app.command("install")
@guarded
def export_install(
    source: Path = typer.Argument(..., exists=True, readable=True,
                                  help="A profile bundle: a folder or a zip file."),
    replace: bool = typer.Option(False, "--replace",
                                 help="Overwrite profiles you already have (the values you "
                                      "filled in are carried over)."),
) -> None:
    """Install export profiles and their code tables into the exports folder."""
    ctx = Ctx()
    report = exports.install_profiles(source, ctx.config.exports_dir, replace=replace)
    out.print(f"Exports folder: {report.target}")
    for label, names in (("installed", report.installed), ("replaced", report.replaced),
                         ("already there, identical", report.unchanged)):
        if names:
            out.print(f"Profiles {label}: {', '.join(names)}")
    if report.kept:
        out.print(f"[yellow]Profiles kept as they are[/yellow] (yours differ from the bundle; "
                  f"pass --replace to take the bundle's): {', '.join(report.kept)}")
    if report.tables:
        out.print(f"Code tables written: {len(report.tables)}")
    for table, names in report.shared.items():
        out.print(f"[yellow]Code table {table}[/yellow] is also read outside this bundle, by "
                  f"{', '.join(names)}: the new table is now used there too. If that is not "
                  "meant, give one of the two tables another file name and change the `file` "
                  "line that names it.")
    for name, values in report.lost.items():
        out.print(f"[yellow]Profile {name}[/yellow]: your {escape(', '.join(values))} could "
                  f"not be carried over. Set it again: `rentalkit export set {name} <value name> "
                  "<your value>`.")
    for name, values in report.gone.items():
        # Nothing can be set under a name the new profile does not have, so no command
        # with that name is offered.
        out.print(f"[yellow]Profile {name}[/yellow]: what you had for "
                  f"{escape(', '.join(values))} was not carried over, because the new profile "
                  "has no value of that name. If it asks for the same thing under another "
                  f"name, set it there: `rentalkit export set {name} <value name> <your value>`.")
    for name, values in report.kept_values.items():
        out.print(f"[yellow]Profile {name}[/yellow] kept what you had for "
                  f"{escape(', '.join(values))}, where the bundle has another value. If you "
                  "did not set it yourself, take the bundle's: it is in the bundle's "
                  f"{name}.toml, and `rentalkit export set {name} <value name> <value>` "
                  "writes it.")
    _print_todo(report.todo)
    out.print("Next: `rentalkit export list`.")


@export_app.command("set")
@guarded
def export_set(
    profile_name: str = typer.Argument(..., metavar="PROFILE",
                                       help="A name from `rentalkit export list`."),
    name: str = typer.Argument(..., help="The name of the value, as `export list` shows it."),
    value: str = typer.Argument(..., help="Your own code or number."),
) -> None:
    """Fill in a value a profile needs from you (a property code, an account number)."""
    ctx = Ctx()
    profile = exports.get_profile(ctx.config.exports_dir, profile_name)
    exports.set_value(profile.directory / f"{profile.name}.toml", name, value)
    out.print(f"{escape(name)} saved in profile {profile.name}.")


@export_app.command("run")
@guarded
def export_run(
    profile_name: str = typer.Argument(..., metavar="PROFILE",
                                       help="A name from `rentalkit export list`."),
    month: str = typer.Option(None, "--month",
                              help="Arrivals of this month, YYYY-MM. Without it a monthly "
                                   "profile takes the month that is still running."),
    day: str = typer.Option(None, "--date",
                            help="Arrivals of this day, YYYY-MM-DD. Without it a daily profile "
                                 "takes today."),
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
    missing = exports.empty_values(profile)
    if missing:
        _print_todo({profile.name: missing})
        raise RentalkitError(f"profile {profile.name} is not set up yet, so no file was "
                             "written")
    exports.require_tables(profile)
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
    # No period was given for a monthly profile, so it is the month that is still running:
    # whatever comes of it, the output names that month and gives the command for the
    # last complete one, the month such a file is usually made for.
    running = profile.period == "month" and not (month or day or reservation)
    usual = ("A monthly file is usually made for the month that has ended. For last month: "
             f"`rentalkit export run {profile.name} --month "
             f"{exports.last_complete_month(ctx.config.today())}`")
    # The country `guests list` asked the data for, so that a profile which names none
    # writes what that list shows.
    home = ctx.config.home_country or exports.home_country(ctx.config.exports_dir)
    result = exports.run_export(
        profile, ctx.store, ctx.vault, start=start, end=end, res_key=key,
        home_country=home, party="group" if group else "family", replace=replace)
    for res_key, problem in result.problems:
        err.print(f"[yellow]left out:[/yellow] {res_key}: {escape(problem)}")
    if result.problems and not partial:
        if running:
            out.print(f"[yellow]note:[/yellow] no month was given, so this looked at "
                      f"{result.period}, the month that is still running. {usual}")
        raise RentalkitError(_not_ready(result, profile.home_country or home))
    if not result.included:
        out.print(f"No arrivals to export for {result.period}: no file was written.")
        if running:
            out.print(usual)
        return
    target = out_file or Path(result.filename)
    try:
        target = exports.write_export(result, target, ctx.store).resolve()
    except OSError as exc:
        # Without --out the file goes into the folder the command is run from, and that
        # can be one nobody may write to (the top of a container): the line says so and
        # names the option. The reason is the system's own, without the path it repeats.
        where = " into the folder this command was run from" if out_file is None else ""
        raise RentalkitError(
            f"cannot write {target}{where}: {exc.strerror or type(exc).__name__}. "
            f"{WRITE_ELSEWHERE}") from exc
    out.print(f"Wrote {result.records} record(s) for {len(result.included)} reservation(s) "
              f"to {escape(str(target))}.", soft_wrap=True)
    if running:
        out.print(f"[yellow]note:[/yellow] this file is for {result.period}, the month that is "
                  f"still running. {usual}")
    if result.more_than_booked:
        # A note, not a refusal: more guests than booked can be right.
        stays = escape(", ".join(result.more_than_booked))
        out.print(f"[yellow]note:[/yellow] more guests are registered than booked for {stays}. "
                  "Check that nobody is there twice, for example as a head count and again "
                  "from a document (`rentalkit guests show <code>`); a baby, whom a booking "
                  "does not count, is fine. The file holds everybody who is registered.")
    if result.assumed:
        out.print(f"[yellow]note:[/yellow] the origin of {result.assumed} person(s) was assumed "
                  "from the rest of their party or from the booking. See `rentalkit guests "
                  "list`.")
    if profile.instructions:
        out.print("What to do with the file, as this profile says:")
        # As the profile wrote it: no markup, no emoji codes, no colours.
        out.print(profile.instructions, markup=False, emoji=False, highlight=False,
                  soft_wrap=True)
    else:
        out.print("Upload that file on the site of the office that asked for it: rentalkit "
                  "sends nothing.")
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
        help="First read the conversations of the stays that had not ended DAYS ago (text "
             "only of those that ended more than 60 days ago)."),
) -> None:
    """Index the answered questions of the stored threads (optionally after fetching more)."""
    ctx = Ctx()
    if history:
        result = messages.sync_messages(ctx.backend(), ctx.store, today=ctx.config.today(),
                                        back_days=history)
        out.print(f"Fetched {result.threads} thread(s), {result.new_messages} new message(s). "
                  "Attachments of past stays were not downloaded: `rentalkit docs sync "
                  "--reservation <code>` fetches those of one stay, `rentalkit docs sync "
                  "--past` those of all.")
        _print_unread(ctx, ctx.backend(), result)
        if ctx.backend().capabilities().attachments:
            # The pictures of recent stays were queued by this reading: fetch them now,
            # while the links it came with still work.
            _print_doc_sync(documents.sync_documents(
                ctx.backend(), ctx.store, ctx.vault, fresh=result.fresh_attachments,
                relists=_relists(result), failed_before=set(result.codes.values())))
    kb = knowledge.load(ctx.store, ctx.config.backend)
    out.print(f"{len(kb)} answered question(s) found in {len(ctx.store.thread_keys())} stored "
              "thread(s).")
    model = ctx.config.assistant.embeddings_model
    embed = assistant.embedder(ctx.config)
    if embed is None:
        out.print("Search is by keywords. For search by meaning, which also works across "
                  "languages, set embeddings_model under \\[assistant] (see the README).")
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
        try:
            _write_owner_only(out_file, knowledge.topics_markdown(topics, limit))
        except OSError as exc:
            raise _cannot_write(out_file, exc) from exc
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
    # The one other thing a model can be given, and only when the owner writes so.
    if cleaning.read_by_model(ctx.config) and not assistant.enabled(ctx.config):
        picture = ('is not read: the reply assistant is off, and reader = "assistant" under '
                   "[cleaning] gives a picture to its model")
    elif cleaning.read_by_model(ctx.config):
        picture = (f"goes to {assistant.destination(ctx.config, picture=True)} "
                   '(reader = "assistant" under [cleaning])')
    else:
        picture = 'is read on this machine (reader = "ocr" under [cleaning])'
    table.add_row("a picture of a cleaning statement", escape(picture))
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
        out.print("To use it, set provider = \"anthropic\" under \\[assistant] in "
                  f"{escape(str(config_path()))}.")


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
    try:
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
    except OSError as exc:
        if not out_file:
            raise  # the standard output went away: nothing a line could add
        raise _cannot_write(out_file, exc) from exc
    if out_file:
        out.print(f"Wrote {len(records)} reservation(s) to {out_file}.")


# ----------------------------------------------------------------------- cleaning

MAX_PIECES_SHOWN = 20


def _plain(text: str, *, console: Console | None = None) -> None:
    """A sentence as it is: no markup, no colours for numbers, no cut at the right edge."""
    (console or out).print(text, highlight=False, markup=False, soft_wrap=True)


def _write_for_owner(path: Path, text: str, *, overwrite: bool) -> None:
    """A file of the cleaning commands, readable by its owner only, and an error of the
    file system as a sentence. Its name is its own: another helper of this module that
    writes a file must not be replaced by it when two branches meet."""
    try:
        cleaning.write_private(path, text, overwrite=overwrite)
    except FileExistsError:
        raise RentalkitError(f"{path} exists already and is not overwritten: give another "
                             "name, or delete it first") from None
    except OSError as exc:
        raise RentalkitError(f"{path} cannot be written ({type(exc).__name__})") from None


def _refuse_existing(path: Path) -> None:
    """Refuse a file to write that is there already, before any work is done for it. A
    link counts as being there wherever it leads, also nowhere: nothing is written
    through one."""
    if os.path.lexists(path):
        raise RentalkitError(f"{path} exists already and is not overwritten: give another "
                             "name, or delete it first")


def _statement_text(path: Path) -> tuple[str, str | None]:
    """The text of a statement file, and a notice when it was not written in UTF-8. A
    picture is not imported: what is read of it is a proposal, and nothing counts before
    the owner has looked the lines over."""
    with path.open("rb") as handle:
        raw = handle.read(cleaning.MAX_TEXT_BYTES + 1)
    if cleaning.picture_type(raw) is not None:
        raise RentalkitError(
            f"{path} is a picture or a PDF, and a reading has to be looked over before it "
            f"counts. Read it into lines first with `rentalkit cleaning read {path} --out "
            "lines.csv`, check them against the picture, then import that file")
    if len(raw) > cleaning.MAX_TEXT_BYTES:
        raise RentalkitError(f"{path} is larger than {cleaning.MAX_TEXT_BYTES // 1000} kB: a "
                             "statement is a few lines of a few words")
    try:
        return cleaning.decode_text(raw)
    except RentalkitError as exc:
        raise RentalkitError(f"{path}: {exc}") from None


def _stay_words(stay: cleaning.Stay | None, *, dates: bool = True) -> str:
    if stay is None:
        return ""
    return f"{stay.code}, {stay.arrival} to {stay.departure}" if dates else (
        f"{stay.code}, {stay.arrival}")


def _stay_cell(stay: cleaning.Stay | None, *, dates: bool = True) -> str:
    """A stay as the cell of a table. Its code comes from a platform and is text like
    any other: a square bracket in it is no markup."""
    return escape(_stay_words(stay, dates=dates))


#: The narrowest a column of words is printed: a stay with its dates on three lines, a
#: remark or a note as a narrow paragraph. It is the same for every such column: the
#: table library narrows the widest of them first, so with one least width for all none
#: is taken below it while the table fits.
_WORDS_WIDTH = 20


def _fits(table: Table) -> bool:
    """Whether a table can be printed on this console with every column that is never
    cut at its whole width and every column of words at its least width or more.

    The table library does not answer this: its own measure of a table counts a column
    that must not wrap as one that can be cut, and it cuts the days and the amounts with
    a "…" before it gives up. So the widths are added up here. A column of words that
    holds less than its least width is not made wider than what it holds."""
    wide = out.options.update(max_width=10_000)
    # A rule before each column and one after the last, and a space on each side of a cell.
    needed = 3 * len(table.columns) + 1
    for column in table.columns:
        natural = max((out.measure(cell, options=wide).maximum
                       for cell in (column.header, *column.cells)), default=0)
        if not column.no_wrap:
            column.min_width = min(natural, column.min_width or 1)
        needed += natural if column.no_wrap else column.min_width
    return needed <= out.width


def _check_blocks(result: cleaning.Check) -> None:
    """The lines of a check, each as a few short lines of words: for a console too
    narrow for the table. Nothing is cut: a long line is wrapped by the terminal."""
    _plain(f"Cleaning statement of {result.month} ({result.currency}), line by line:")
    for row in result.rows:
        line = row.line
        _plain(f"{line.day.isoformat()}  {cleaning.shown_amount(line)}  {row.status}")
        if row.expected is not None:
            _plain(f"    expected {_money(row.expected)}, difference {_money(row.difference)}")
        if row.stay is not None:
            _plain(f"    stay {_stay_words(row.stay)}, {row.stay.guests} guest(s)")
        if row.arriving is not None:
            _plain(f"    next to arrive {_stay_words(row.arriving, dates=False)}, "
                   f"{row.arriving.guests} guest(s)")
        on_it = [f"{line.guests} guest(s)"] if line.guests is not None else []
        if line.note:
            on_it.append(f"note: {line.note}")
        if on_it:
            _plain(f"    on the statement: {'; '.join(on_it)}")
        for remark in row.remarks:
            _plain(f"    {remark}")


def _missing_blocks(result: cleaning.Check) -> None:
    _plain(f"Stays that ended in {result.month} and have no line:")
    for item in result.missing:
        _plain(f"{_stay_words(item.stay)}, {item.stay.guests} guest(s)")
        if item.expected is not None:
            _plain(f"    expected {_money(item.expected)}")
        if item.arriving is not None:
            _plain(f"    next to arrive {_stay_words(item.arriving, dates=False)}, "
                   f"{item.arriving.guests} guest(s)")
        for remark in item.remarks:
            _plain(f"    {remark}")


def _print_cleaning_check(result: cleaning.Check) -> None:
    """The check of a month: the rule, the lines next to their stays, the stays without
    a line, the totals."""
    _plain(result.rule)
    said = any(row.line.guests is not None for row in result.rows)
    noted = any(row.line.note for row in result.rows)
    # The day, the amounts, the status and the numbers of guests are never cut and never
    # folded; the columns of words fold, down to a least width. A console too narrow for
    # that gets the lines as blocks of words, in which nothing is cut either.
    table = Table(title=f"Cleaning statement of {result.month} ({result.currency})")
    table.add_column("Day", no_wrap=True)
    table.add_column("Amount", justify="right", no_wrap=True)
    if said:
        table.add_column("Guests said", justify="right", no_wrap=True)
    if noted:
        table.add_column("Note", overflow="fold", min_width=_WORDS_WIDTH)
    table.add_column("Status", no_wrap=True)
    table.add_column("Stay", overflow="fold", min_width=_WORDS_WIDTH)
    table.add_column("Guests", justify="right", no_wrap=True)
    table.add_column("Next to arrive", overflow="fold", min_width=_WORDS_WIDTH)
    table.add_column("Guests", justify="right", no_wrap=True)
    table.add_column("Expected", justify="right", no_wrap=True)
    table.add_column("Difference", justify="right", no_wrap=True)
    table.add_column("Remarks", overflow="fold", min_width=_WORDS_WIDTH)
    for row in result.rows:
        line = row.line
        cells = [line.day.isoformat(), cleaning.shown_amount(line)]
        if said:
            cells.append("" if line.guests is None else str(line.guests))
        if noted:
            cells.append(escape(line.note))
        cells += [
            row.status, _stay_cell(row.stay), "" if row.stay is None else str(row.stay.guests),
            _stay_cell(row.arriving, dates=False),
            "" if row.arriving is None else str(row.arriving.guests),
            _money(row.expected), _money(row.difference), escape("; ".join(row.remarks)),
        ]
        table.add_row(*cells, style=None if row.status != cleaning.OK else "dim")
    if _fits(table):
        out.print(table)
    else:
        _check_blocks(result)
    if result.missing:
        table = Table(title=f"Stays that ended in {result.month} and have no line")
        words = ("Stay", "Next to arrive", "Remarks")
        for name in ("Stay", "Guests", "Next to arrive", "Guests", "Expected", "Remarks"):
            table.add_column(name, justify="right" if name in ("Guests", "Expected") else "left",
                             no_wrap=name not in words, overflow="fold",
                             min_width=_WORDS_WIDTH if name in words else None)
        for item in result.missing:
            table.add_row(
                _stay_cell(item.stay), str(item.stay.guests),
                _stay_cell(item.arriving, dates=False),
                "" if item.arriving is None else str(item.arriving.guests),
                _money(item.expected), escape("; ".join(item.remarks)))
        if _fits(table):
            out.print(table)
        else:
            _missing_blocks(result)
    elif result.totals.stays:
        _plain(f"Every stay that ended in {result.month} has its line.")
    for sentence in (*cleaning.summary(result), *result.notes):
        _plain(sentence)


@cleaning_app.command("import")
@guarded
def cleaning_import(
    file: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True,
                                help="The lines as text: date, amount, guests, note."),
    month: str = typer.Option(
        None, "--month", help="YYYY-MM. Default: the month most of the lines fall in."),
    replace: bool = typer.Option(
        False, "--replace", help="Put the lines in the place of the statement that is stored "
                                 "for the month."),
) -> None:
    """Store the statement of a month and check it against the stays."""
    ctx = Ctx()
    config = ctx.config
    text, not_utf8 = _statement_text(file)
    draft = cleaning.parse_statement(
        text, month=month, day_first=config.cleaning.day_first, today=config.today(),
        currency=config.currency)
    for notice in (*([not_utf8] if not_utf8 else []), *draft.notices):
        err.print(f"[yellow]note:[/yellow] {escape(notice)}")
    stored, replaced = cleaning.save_statement(ctx.store, config, draft, source="csv",
                                               replace=replace)
    _plain(f"Stored the statement of {stored.month}"
           + (", in the place of the one that was stored" if replaced else "")
           + f": {len(stored.lines)} line(s), {_money(stored.total)} {stored.currency} in all.")
    # Whether the lines add up to the statement's own total is said with the totals.
    _print_cleaning_check(cleaning.check(ctx.store, config, stored.month))


@cleaning_app.command("read")
@guarded
def cleaning_read(
    picture: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True,
                                   help="A photo, a screenshot or a PDF of the statement."),
    month: str = typer.Option(
        None, "--month", help="YYYY-MM. Default: the month most of the lines fall in."),
    out_file: Path = typer.Option(
        None, "--out", help="Write the lines to this CSV file (default: standard output). "
                            "A file that exists is not overwritten."),
) -> None:
    """Read a picture of a statement into lines, to be checked and then imported."""
    ctx = Ctx()
    config = ctx.config
    if out_file is not None:
        # Before the picture is read: with a model as the reader, before it is sent.
        _refuse_existing(out_file)
    # Who reads the picture, and where it goes for that. A model that is switched off is
    # refused here, before the file is opened.
    where = cleaning.where_read(config)
    with picture.open("rb") as handle:
        data = handle.read(documents.MAX_UPLOAD_BYTES + 1)
    # Without --out the lines are the standard output, so what is said goes beside it.
    console = err if out_file is None else out
    # Said before the picture is read: with a model as the reader, before it is sent.
    _plain(f"The picture is read {where}.", console=console)
    reading = cleaning.read_picture(data, config=config, secrets=ctx.secrets, month=month,
                                    today=config.today())
    if reading.unread:
        _plain(f"{len(reading.unread)} piece(s) of text were not understood:", console=console)
        for piece in reading.unread[:MAX_PIECES_SHOWN]:
            _plain(f"  {piece}", console=console)
        if len(reading.unread) > MAX_PIECES_SHOWN:
            _plain(f"  and {len(reading.unread) - MAX_PIECES_SHOWN} more", console=console)
    if not reading.lines:
        raise RentalkitError(
            "no line of a statement was found in the picture, so nothing was written. Type "
            "the lines into a file instead, one for each cleaning, as date, amount, guests, "
            "note")
    text = cleaning.statement_csv(reading.lines, reading.stated_total)
    if out_file is None:
        sys.stdout.write(text)
        sys.stdout.flush()
    else:
        _write_for_owner(out_file, text, overwrite=False)
    for sentence in (*cleaning.reading_report(len(reading.lines), reading.total,
                                              reading.stated_total, reading.month,
                                              config.currency), *reading.notices):
        _plain(sentence, console=console)
    target = f"`rentalkit cleaning import {out_file}`" if out_file else (
        "`rentalkit cleaning import FILE`")
    if out_file is not None:
        _plain(f"Wrote the lines to {out_file}. Nothing is stored yet.", console=console)
    _plain(f"{cleaning.caution(config)} before the file is imported with {target}.",
           console=console)


@cleaning_app.command("check")
@guarded
def cleaning_check(
    month: str = typer.Option(
        None, "--month", help="YYYY-MM. Default: the latest statement that is stored."),
    csv_file: Path = typer.Option(
        None, "--csv", help="Also write the check to this CSV file. A file that exists is "
                            "not overwritten."),
) -> None:
    """Compare the statement of a month with the stays."""
    ctx = Ctx()
    if csv_file is not None:
        _refuse_existing(csv_file)
    name = month or cleaning.latest_month(ctx.store)
    if name is None:
        raise RentalkitError("no cleaning statement is stored yet. Import one with "
                             "`rentalkit cleaning import FILE`, or on the Cleaning page")
    result = cleaning.check(ctx.store, ctx.config, name)
    _print_cleaning_check(result)
    if csv_file is not None:
        _write_for_owner(csv_file, cleaning.check_csv(result), overwrite=False)
        _plain(f"Wrote the check to {csv_file}.")


@cleaning_app.command("list")
@guarded
def cleaning_list() -> None:
    """The statements that are stored."""
    ctx = Ctx()
    statements = ctx.store.cleaning_statements()
    if not statements:
        _plain("No statement is stored yet. Import one with `rentalkit cleaning import FILE`.")
        return
    table = Table(title="Cleaning statements")
    for name in ("Month", "Lines", "Total", "Its own total", "From", "Stored"):
        table.add_column(name, justify="right" if name in ("Lines", "Total",
                                                            "Its own total") else "left")
    for statement in statements:
        table.add_row(
            statement.month, str(len(statement.lines)),
            f"{_money(statement.total)} {statement.currency}", _money(statement.stated_total),
            statement.source,
            # The day as the page shows it: in the time of the property.
            "" if statement.imported_at is None
            else statement.imported_at.astimezone(ctx.config.tz).strftime("%Y-%m-%d"))
    out.print(table)


@cleaning_app.command("show")
@guarded
def cleaning_show(month: str = typer.Option(..., "--month", help="YYYY-MM.")) -> None:
    """The stored lines of a month as CSV, to correct and import again with --replace."""
    statement = cleaning.stored_statement(Ctx().store, month)
    sys.stdout.write(cleaning.statement_csv(statement.lines, statement.stated_total))


@cleaning_app.command("remove")
@guarded
def cleaning_remove(month: str = typer.Option(..., "--month", help="YYYY-MM.")) -> None:
    """Delete the stored statement of a month."""
    lines = cleaning.remove_statement(Ctx().store, month)
    _plain(f"Removed the statement of {cleaning.month_name(month)}: {lines} line(s).")


@cleaning_app.command("fees")
@guarded
def cleaning_fees() -> None:
    """The agreed fee in words, and for 1 to 8 guests."""
    config = Ctx().config
    _plain(cleaning.rule_in_words(config))
    if not config.cleaning.has_rule:
        return
    table = Table(title=f"Fee of one cleaning ({config.currency})")
    table.add_column("Guests", justify="right")
    table.add_column("Fee", justify="right")
    for number, fee in cleaning.fees(config):
        table.add_row(str(number), _money(fee))
    out.print(table)


# --------------------------------------------------------------------------- sync


@app.command("sync")
@guarded
def sync(
    all_: bool = typer.Option(False, "--all", help="Reservations, messages and documents."),
    days: int = typer.Option(30, "--days", help=DAYS_HELP),
    ahead: int = typer.Option(messages.AHEAD_DAYS, "--ahead", metavar="DAYS", help=AHEAD_HELP),
) -> None:
    """The scheduled job. Prints counts and ids only, so its log holds no guest data.

    The conversations read are those of the stays that touch the days from --days ago to
    --ahead days from now.
    """
    if not all_:
        raise typer.BadParameter("pass --all (or use the sync command of one area)")
    ctx = Ctx()
    report = sync_service.sync_all(ctx.backend(), ctx.store, ctx.vault, ctx.config, days=days,
                                   ahead_days=ahead)
    out.print(f"sync {report.started_at.isoformat(timespec='seconds')} {report.summary()}",
              highlight=False)
    for note in report.notes:
        out.print(f"note: {note}", highlight=False)
    if report.documents_missed:
        err.print(escape(report.missed_line()), highlight=False)
    for error in report.errors:
        err.print(f"error: {escape(error)}", highlight=False)
    if not report.ok:
        raise typer.Exit(1)


# ------------------------------------------------------------------------- ledger

# What stands where a number is not known: never a zero.
BLANK = "—"
# The guest's name is the one column of the ledger that is shortened, down to this.
MIN_NAME_WIDTH = 8
LEDGER_NAME = "Guest"
# The money columns the table of a month shows; the total of the period shows them all.
LEDGER_SHOWN = {"payout": "Payout", "cleaning_cost": "Cleaning", "left": "Left"}


def _refused(text: str) -> typer.Exit:
    """Options that exclude each other: one sentence and exit status 2."""
    err.print(f"[bold red]error:[/bold red] {escape(text)}")
    return typer.Exit(2)


def _ledger_amount(value: Any) -> str:
    return BLANK if value is None else _money(value)


def _ledger_period(ctx: Ctx, year: int | None, month: str | None, from_: str | None,
                   to: str | None) -> ledger.Period:
    if year is not None:
        return ledger.year_period(year)
    if month is not None:
        return ledger.month_period(month)
    first, last = _day(from_, "--from"), _day(to, "--to")
    if first and last:
        return ledger.dates_period(first, last)
    return ledger.default_period(ctx.config)


def _ledger_table(title: str, header: list[str], lines: list[tuple[list[str], str | None]],
                  totals: list[list[str]]) -> tuple[Table, bool]:
    """A table of the ledger, and whether it is wider than the terminal. Every column is
    as wide as what it holds, and only the guest's name is shortened to make the table
    fit: a code or an amount is never cut. A table that does not fit even so is printed
    wider than the terminal."""
    cells = [line for line, _ in lines] + totals
    widths = [max(Text(name).cell_len, *(Text(line[at]).cell_len for line in cells))
              for at, name in enumerate(header)]
    borders = 3 * len(header) + 1
    if LEDGER_NAME in header:
        at = header.index(LEDGER_NAME)
        room = out.width - borders - (sum(widths) - widths[at])
        widths[at] = max(min(widths[at], room), min(widths[at], MIN_NAME_WIDTH))
    wide = sum(widths) + borders > out.width
    table = Table(title=title, width=sum(widths) + borders if wide else None)
    for name, width in zip(header, widths, strict=True):
        table.add_column(
            name, width=width, no_wrap=True,
            overflow="ellipsis" if name == LEDGER_NAME else "fold",
            justify="left" if name in ("Code", "Arrival", LEDGER_NAME, "Cur") else "right")
    for line, style in lines:
        table.add_row(*(Text(cell) for cell in line), style=style)
    table.add_section()
    for line in totals:
        table.add_row(*(Text(cell) for cell in line), style="bold")
    return table, wide


def _print_ledger(book: ledger.Ledger, *, names: bool) -> None:
    """A table for each month with its total line, then the total of the period and the
    notes."""
    several = len(book.total) > 1
    shown = [name for name in LEDGER_SHOWN if name in book.money_columns]
    header = ["Code", "Arrival", "Nts", *([LEDGER_NAME] if names else []), "Guests", "Docs",
              *(LEDGER_SHOWN[name] for name in shown), *(["Cur"] if several else [])]
    _plain(f"Ledger of {book.period.label}, by {book.by}. Guests: how many are in the "
           f"guest register, of how many were booked. {BLANK} is a number that is not "
           "known.")
    for month in sorted({total.label for total in book.months}):
        rows = book.of_month(month)
        lines = [
            ([row.code, row.arrival.isoformat(), str(row.nights),
              *([row.guest_name] if names else []), f"{row.registered} of {row.guests}",
              str(row.documents), *(_ledger_amount(getattr(row, name)) for name in shown),
              *([row.currency] if several else [])],
             None if row.money_stored else "dim")
            for row in rows]
        totals = [total for total in book.months if total.label == month]
        table, wide = _ledger_table(month, header, lines, [
            ["total", f"{total.stays} stay(s)", str(total.nights), *([""] if names else []),
             str(total.guests), "",
             *(_ledger_amount(getattr(total, name).amount) for name in shown),
             *([total.currency] if several else [])]
            for total in totals])
        out.print(table, crop=not wide)
        for row in rows:
            if row.remarks:
                _plain(f"  {row.code}: {'; '.join(row.remarks)}")
        for total in totals:
            said = [*ledger.coverage(total, shown), ledger.unassigned_sentence(total)]
            said = [sentence for sentence in said if sentence]
            if said:
                unit = f" ({total.currency})" if several else ""
                _plain(f"  {month}{unit}: {'; '.join(said)}.")
    for total in book.total:
        table = Table(title=f"Total of {total.label} ({total.currency})")
        table.add_column("")
        table.add_column("", justify="right")
        table.add_column("Covers", justify="right")
        for name, count in (("stays", total.stays), ("nights", total.nights),
                            ("guests", total.guests)):
            table.add_row(name, str(count), "")
        unit = "stays" if total.rows == total.stays else "rows"
        for name in book.money_columns:
            found = getattr(total, name)
            table.add_row(ledger.LABELS[name], _ledger_amount(found.amount),
                          f"{found.rows} of {total.rows} {unit}")
        out.print(table)
        sentence = ledger.unassigned_sentence(total)
        if sentence:
            _plain(f"  {sentence}.")
    for note in (*book.currency_notes, *book.notes):
        _plain(note)


@app.command("ledger")
@guarded
def ledger_command(
    year: int = typer.Option(None, "--year", help="A year, as 2026. Default: this year."),
    month: str = typer.Option(None, "--month", help="A month, as YYYY-MM."),
    from_: str = typer.Option(None, "--from", help="YYYY-MM-DD, together with --to."),
    to: str = typer.Option(None, "--to", help="YYYY-MM-DD, the last day of the period."),
    by: str = typer.Option(
        "arrival", "--by", help="arrival or departure: the date that decides which period "
                                "and which month a stay falls in."),
    out_file: Path = typer.Option(
        None, "--out", help="Write the rows to this CSV file, readable by its owner only."),
    no_names: bool = typer.Option(
        False, "--no-names", help="Leave the guests' names out: for a file that is handed "
                                  "to somebody else."),
    refresh: bool = typer.Option(
        False, "--refresh",
        help=f"First ask the platform for the money of the stays that have none stored, "
             f"at most {ledger.MAX_REFRESH} stays in one run."),
    all_cleaning: bool = typer.Option(
        False, "--all-cleaning", help="Take the cleaning lines that belong to no stay off "
                                      "what is left in the totals."),
    as_json: bool = typer.Option(
        False, "--json", help="The rows, the totals and the notes as JSON."),
) -> None:
    """One row per stay: income, guests, documents and cleaning cost, with totals.

    Read from what is stored: run `rentalkit sync --all` first. A number that is not
    known is left blank, never written as zero.
    """
    if year is not None and month is not None:
        raise _refused("--year and --month exclude each other: give one period.")
    if (from_ is None) != (to is None):
        raise _refused("--from and --to go together: give both days of the period.")
    if from_ is not None and (year is not None or month is not None):
        raise _refused("--from and --to exclude --year and --month: give one period.")
    if out_file is not None and as_json:
        raise _refused("--out writes a CSV file and --json prints JSON: give one of them.")
    if by not in ledger.BY:
        raise _refused("--by is arrival or departure.")
    ctx = Ctx()
    period = _ledger_period(ctx, year, month, from_, to)
    backend = ctx.backend()
    # What is not the ledger itself goes to the error stream when the output is JSON.
    said = err if as_json else out
    filled = ledger.fill_from_stored(backend, ctx.store)
    if filled:
        _plain(f"The money lines of {filled} stay(s) were taken from the reservation data "
               "that was stored already.", console=said)
    if refresh:
        for sentence in ledger.refresh(backend, ctx.store, period, by=by).sentences():
            _plain(sentence, console=said)
    book = ledger.build(ctx.store, ctx.config, period, by=by, all_cleaning=all_cleaning,
                        backend=backend)
    if as_json:
        sys.stdout.write(ledger.to_json(book, names=not no_names) + "\n")
    if not book.rows:
        _plain(ledger.no_stay(period, by), console=said)
        return
    if as_json:
        return
    if out_file is None:
        _print_ledger(book, names=not no_names)
        return
    try:
        _write_owner_only(out_file, ledger.to_csv(book, names=not no_names))
    except OSError as exc:
        raise _cannot_write(out_file, exc) from exc
    ledger.record_export(ctx.store, backend.name, book, names=not no_names, where="file")
    _plain(f"Wrote {len(book.rows)} row(s) to {out_file}"
           f"{', without the names of the guests' if no_names else ''}.")
    for note in (*book.currency_notes, *book.notes):
        _plain(note)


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


@web_app.command("feed")
@guarded
def web_feed(
    new: bool = typer.Option(False, "--new", help="A new key: the old address stops working."),
    off: bool = typer.Option(False, "--off", help="Turn the calendar off: no address opens it."),
) -> None:
    """The address of the stays calendar, for another program such as a thermostat
    (see the README, "Stays calendar"). The first time it makes the key."""
    if new and off:
        raise typer.BadParameter("--new or --off, not both")
    ctx = Ctx()
    if off:
        feed.turn_off(ctx.secrets)
        out.print("The stays calendar is off: no address opens it.")
        return
    value = None if new else feed.key(ctx.secrets)
    if value is None:
        value = feed.new_key(ctx.secrets)
    hours = ctx.config.feed
    out.print("Put this after the address of the web interface (http://<host>:8765):")
    out.print(escape(feed.address(value)))
    out.print(f"Each stay runs from {hours.check_in:%H:%M} on its arrival day to "
              f"{hours.check_out:%H:%M} on its departure day ({ctx.config.property_timezone}).")
    if ctx.config.property_timezone == "UTC":
        out.print("[yellow]property_timezone is UTC: if the house is elsewhere, set it in the "
                  "config, or the hours are wrong.[/yellow]")


@web_app.command("serve")
@guarded
def web_serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8765, "--port"),
    sync_every: int = typer.Option(0, "--sync-every", metavar="MINUTES",
                                   help="Also run the full sync on this interval (0 = off)."),
    sync_days: int = typer.Option(30, "--sync-days", metavar="DAYS", help=DAYS_HELP),
    sync_ahead: int = typer.Option(messages.AHEAD_DAYS, "--sync-ahead", metavar="DAYS",
                                   help=AHEAD_HELP),
) -> None:
    """Run the web interface (and optionally the scheduled sync) in one process.

    --sync-days and --sync-ahead say which conversations that sync reads, and the "Sync
    now" button with it.
    """
    web = _web_module()
    web.serve(host=host, port=port, sync_every_minutes=sync_every, sync_days=sync_days,
              sync_ahead=sync_ahead)


if __name__ == "__main__":
    app()
