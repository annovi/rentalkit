"""Export files for authorities and other outside systems, described by profiles.

A profile is a TOML file in the exports folder. It says which records to write (one per
group of guests with the same origin, or one per guest), in which format (JSON, CSV or
fixed-width text) and how each field is built: which value, how a date is written, which
code table translates it. Nothing in this module is specific to one country: the profile
and its code tables are, and they live outside the package.

An export holds what its profile asks for and nothing else. A per-guest file contains
personal data: it is written with owner-only permissions and should be deleted after use.
"""

from __future__ import annotations

import calendar
import csv
import io
import json
import os
import re
import tomllib
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..countries import to_alpha3
from ..errors import ConfigError, RentalkitError
from ..store import Store
from . import guests as guest_service
from .documents import Vault
from .guests import Stay

FLAGS = ("domestic", "foreign", "lead", "member", "domestic_birth", "foreign_birth",
         "domestic_document", "foreign_document")
COMMON_VALUES = ("arrival", "departure", "nights", "reservation")
ORIGIN_VALUES = ("origin", "origin_country", "origin_region", "persons")
GUEST_VALUES = ("role", "surname", "given_names", "sex", "birth_date", "birth_country",
                "birth_place", "nationality", "residence_region", "document_type",
                "document_number", "document_country", "document_place", "document_expiry")
PARTIES = ("family", "group")


# ------------------------------------------------------------------------ profile


class TableSpec(BaseModel):
    """A code table: a CSV file with a header row, next to the profile."""

    model_config = ConfigDict(extra="forbid")

    file: str
    delimiter: str = ","
    encoding: str = "utf-8-sig"
    # What a value may be looked up by, as patterns over the column names, for example
    # "{name}" and "{name} {region}". Matching ignores case, accents and punctuation.
    keys: list[str] = Field(min_length=1)
    value: str  # the column that is written out
    # Among rows found under the same key, prefer the one where this column is empty
    # (for instance an "end of validity" date).
    prefer_empty: str | None = None


class FieldSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str = ""
    value: str | None = None  # a named value, see COMMON_VALUES and the others
    text: str | None = None  # or a fixed text
    fallback: str | None = None  # another named value, used when `value` is empty
    width: int | None = Field(default=None, ge=1)
    date_format: str = "%Y-%m-%d"
    map: dict[str, str] | None = None  # translate these values, keep any other
    table: str | None = None  # then look the result up in this code table
    column: str | None = None  # the table column to write, when not the table's own
    when: list[str] = Field(default_factory=list)  # all of these FLAGS must hold
    otherwise: FieldSpec | None = Field(default=None, alias="else")
    optional: bool = False  # an empty value is fine
    upper: bool = False
    ascii: bool = False  # write without accents
    truncate: bool = False  # cut a value longer than `width` instead of refusing it
    max: int | None = None  # numbers above this are written as this
    zero_pad: bool = False  # fill up to `width` with leading zeros instead of spaces

    @field_validator("when", mode="before")
    @classmethod
    def _when(cls, value: Any) -> Any:
        return [value] if isinstance(value, str) else value

    @field_validator("when")
    @classmethod
    def _flags(cls, value: list[str]) -> list[str]:
        unknown = [flag for flag in value if flag not in FLAGS]
        if unknown:
            raise ValueError(f"unknown condition {unknown[0]!r}; known: {', '.join(FLAGS)}")
        return value

    def every(self) -> list[FieldSpec]:
        return [self, *(self.otherwise.every() if self.otherwise else [])]


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    directory: Path
    description: str = ""
    records: Literal["origin", "guest"]
    format: Literal["json", "csv", "fixed"]
    period: Literal["month", "day"] = "month"  # what the file usually covers
    # The country this profile is written for (ISO code). It stands in for the config's
    # home_country, so the file does not depend on a setting somebody may forget.
    home_country: str = ""
    encoding: str = "utf-8"
    line_ending: str = "\n"
    final_line_ending: bool = True
    delimiter: str = ";"
    header: bool = False
    numbers_as_text: bool = False
    require_confirmed: bool = True  # per-guest files: every guest must have been reviewed
    replace_fields: list[str] = Field(default_factory=list)
    filename: str = ""
    values: dict[str, str | int] = Field(default_factory=dict)  # constants, e.g. a property code
    tables: dict[str, TableSpec] = Field(default_factory=dict)
    fields: list[FieldSpec] = Field(min_length=1)

    @field_validator("home_country")
    @classmethod
    def _home(cls, value: str) -> str:
        return to_alpha3(value)

    def check(self) -> None:
        """Everything the profile refers to exists. Raises ValueError."""
        known = set(COMMON_VALUES) | set(self.values)
        known |= set(ORIGIN_VALUES if self.records == "origin" else GUEST_VALUES)
        names = [spec.name for spec in self.fields]
        if not all(names) or len(set(names)) != len(names):
            raise ValueError("every field needs its own name")
        for top in self.fields:
            for spec in top.every():
                label = top.name
                if (spec.value is None) == (spec.text is None):
                    raise ValueError(f"field {label}: give exactly one of value or text")
                for named in (spec.value, spec.fallback):
                    if named is not None and named not in known:
                        raise ValueError(f"field {label}: unknown value {named!r}; known: "
                                         f"{', '.join(sorted(known))}")
                if spec.fallback is not None and spec.value is None:
                    raise ValueError(f"field {label}: fallback needs a value to stand in for")
                if spec.table is not None and spec.table not in self.tables:
                    raise ValueError(f"field {label}: unknown table {spec.table!r}")
                if self.format == "fixed" and spec.width is None:
                    raise ValueError(f"field {label}: a fixed-width file needs a width")
        if self.replace_fields:
            if self.format != "json":
                raise ValueError("replace_fields only works with format = \"json\"")
            missing = [name for name in self.replace_fields if name not in names]
            if missing:
                raise ValueError(f"replace_fields: no field named {missing[0]!r}")


def load_profile(path: Path) -> Profile:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", path.stem):
        raise ConfigError(f"{path.name}: a profile name uses only letters, digits, - and _")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        profile = Profile.model_validate({**data, "name": path.stem, "directory": path.parent})
        profile.check()
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read export profile {path}: {exc}") from exc
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors())
        raise ConfigError(f"invalid export profile {path}: {problems}") from exc
    except ValueError as exc:
        raise ConfigError(f"invalid export profile {path}: {exc}") from exc
    return profile


def list_profiles(directory: Path) -> list[Profile]:
    if not directory.is_dir():
        return []
    return [load_profile(path) for path in sorted(directory.glob("*.toml"))]


def get_profile(directory: Path, name: str) -> Profile:
    path = directory / f"{name}.toml"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or not path.is_file():
        available = ", ".join(p.stem for p in sorted(directory.glob("*.toml"))) or "none"
        raise RentalkitError(f"no export profile named {name!r} in {directory} "
                             f"(available: {available})")
    return load_profile(path)


# ------------------------------------------------------------------------- tables


class _Problem(Exception):
    """Something in the data stops a record from being written."""


def _norm(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", plain.casefold()).split())


_ASCII_EXTRA = str.maketrans({"ß": "ss", "Æ": "AE", "æ": "ae", "Ø": "O", "ø": "o", "Œ": "OE",
                              "œ": "oe", "Ł": "L", "ł": "l", "Đ": "D", "đ": "d", "Þ": "TH",
                              "þ": "th"})


def _ascii(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text.translate(_ASCII_EXTRA))
    return plain.encode("ascii", "ignore").decode()


class Table:
    def __init__(self, name: str, spec: TableSpec, directory: Path) -> None:
        self.name = name
        self.spec = spec
        path = directory / spec.file
        try:
            with path.open(encoding=spec.encoding, newline="") as handle:
                rows = list(csv.DictReader(handle, delimiter=spec.delimiter))
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read code table {path}: {exc}") from exc
        self.index: dict[str, list[dict[str, str]]] = {}
        for row in rows:
            clean = {key: (value or "").strip() for key, value in row.items() if key}
            try:
                keys = {_norm(pattern.format(**clean)) for pattern in spec.keys}
            except (KeyError, IndexError) as exc:
                raise ConfigError(f"code table {path} has no column {exc}") from exc
            if spec.value not in clean:
                raise ConfigError(f"code table {path} has no column {spec.value!r}")
            for key in keys:
                if key:
                    self.index.setdefault(key, []).append(clean)

    def lookup(self, value: str, column: str | None) -> str:
        rows = self.index.get(_norm(value), [])
        prefer = self.spec.prefer_empty
        if prefer and any(not row.get(prefer) for row in rows):
            rows = [row for row in rows if not row.get(prefer)]
        column = column or self.spec.value
        found = {row.get(column, "") for row in rows}
        if not found:
            raise _Problem(f"{value!r} is not in the {self.name} table")
        if len(found) > 1:
            raise _Problem(f"{value!r} matches several rows of the {self.name} table: "
                           "write it more precisely")
        return found.pop()


# ------------------------------------------------------------------------ records


def _field(spec: FieldSpec, label: str, values: dict[str, Any], flags: set[str],
           tables: dict[str, Table]) -> Any:
    """The value of one field for one record."""
    if not all(flag in flags for flag in spec.when):
        if spec.otherwise is not None:
            return _field(spec.otherwise, label, values, flags, tables)
        return ""
    raw = spec.text if spec.text is not None else values.get(spec.value or "")
    if raw in (None, "") and spec.fallback is not None:
        raw = values.get(spec.fallback)
    if raw in (None, ""):
        if spec.optional:
            return ""
        raise _Problem(f"{label} is missing")
    if isinstance(raw, date):
        raw = raw.strftime(spec.date_format)
    if isinstance(raw, int) and spec.max is not None:
        raw = min(raw, spec.max)
    number = isinstance(raw, int) and spec.map is None and spec.table is None
    text = str(raw)
    if spec.map is not None:
        text = spec.map.get(text, text)
    if spec.table is not None:
        text = tables[spec.table].lookup(text, spec.column)
    if spec.upper:
        text = text.upper()
    if spec.ascii:
        text = _ascii(text)
    if spec.width is not None and len(text) > spec.width:
        if not spec.truncate:
            raise _Problem(f"{label} is longer than {spec.width} characters")
        text = text[:spec.width]
    if spec.zero_pad and spec.width is not None:
        return text.zfill(spec.width)
    return int(text) if number else text


def _record(profile: Profile, values: dict[str, Any], flags: set[str],
            tables: dict[str, Table]) -> dict[str, Any]:
    return {spec.name: _field(spec, spec.name, values, flags, tables)
            for spec in profile.fields}


def _common(profile: Profile, stay: Stay) -> dict[str, Any]:
    reservation = stay.reservation
    return {**profile.values, "arrival": reservation.arrival, "departure": reservation.departure,
            "nights": reservation.nights, "reservation": reservation.key}


def _origin_records(profile: Profile, stay: Stay, home: str,
                    tables: dict[str, Table]) -> list[dict[str, Any]]:
    if stay.problems:
        raise _Problem("; ".join(stay.problems))
    if not stay.origins:
        raise _Problem("no guests")
    records = []
    for group in stay.origins:
        values = {**_common(profile, stay), "origin": group.code,
                  "origin_country": group.country, "origin_region": group.region,
                  "persons": group.persons}
        flags = {"domestic" if home and group.country == home else "foreign"}
        records.append(_record(profile, values, flags, tables))
    return records


def _guest_records(profile: Profile, stay: Stay, home: str, party: str,
                   tables: dict[str, Table]) -> list[dict[str, Any]]:
    people = stay.entries
    if not people:
        raise _Problem("no guest registered")
    if len(people) < stay.expected:
        raise _Problem(f"only {len(people)} of {stay.expected} guests registered")
    records = []
    for index, entry in enumerate(people):
        guest = entry.guest
        number = f"guest {index + 1}"
        if guest.anonymous:
            raise _Problem(f"{number}: the personal data was already erased")
        if profile.require_confirmed and not entry.confirmed:
            raise _Problem(f"{number} was read from a document and not reviewed yet")
        if len(people) == 1:
            role = "single"
        else:
            role = f"{party}_head" if index == 0 else f"{party}_member"
        values = {**_common(profile, stay), **guest.model_dump(), "role": role}
        flags = {
            "lead" if index == 0 else "member",
            "domestic" if home and guest.nationality == home else "foreign",
            "domestic_birth" if home and guest.birth_country == home else "foreign_birth",
            "domestic_document" if home and guest.document_country == home
            else "foreign_document",
        }
        try:
            records.append(_record(profile, values, flags, tables))
        except _Problem as exc:
            raise _Problem(f"{number}: {exc}") from None
    return records


# ---------------------------------------------------------------------------- run


@dataclass
class ExportResult:
    profile: Profile
    period: str
    content: bytes
    filename: str
    records: int
    included: list[str] = field(default_factory=list)  # reservation keys written
    problems: list[tuple[str, str]] = field(default_factory=list)  # (reservation, why not)
    assumed: int = 0  # persons whose origin was inferred

    @property
    def complete(self) -> bool:
        return not self.problems


def month_window(text: str) -> tuple[date, date]:
    """'2027-03' -> first and last day of that month."""
    match = re.fullmatch(r"(\d{4})-(\d{2})", text.strip())
    if not match or not 1 <= int(match.group(2)) <= 12:
        raise RentalkitError(f"{text!r} is not a month written as YYYY-MM")
    year, month = int(match.group(1)), int(match.group(2))
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _period_label(start: date, end: date) -> str:
    if start == end:
        return start.isoformat()
    if (start, end) == month_window(f"{start:%Y-%m}"):
        return f"{start:%Y-%m}"
    return f"{start}_{end}"


def _serialise(profile: Profile, records: list[dict[str, Any]]) -> bytes:
    if profile.format == "json":
        if profile.numbers_as_text:
            records = [{k: str(v) if isinstance(v, int) else v for k, v in r.items()}
                       for r in records]
        text = json.dumps(records, ensure_ascii=False, indent=2) + "\n"
    else:
        lines = []
        if profile.format == "csv":
            buffer = io.StringIO()
            writer = csv.writer(buffer, delimiter=profile.delimiter, lineterminator="\n")
            if profile.header:
                writer.writerow([spec.name for spec in profile.fields])
            writer.writerows([list(record.values()) for record in records])
            lines = buffer.getvalue().splitlines()
        else:
            for record in records:
                lines.append("".join(
                    str(record[spec.name]).ljust(spec.width or 0) for spec in profile.fields))
        text = profile.line_ending.join(lines)
        if lines and profile.final_line_ending:
            text += profile.line_ending
    try:
        return text.encode(profile.encoding)
    except (UnicodeEncodeError, LookupError) as exc:
        raise RentalkitError(
            f"the export cannot be written as {profile.encoding}: {type(exc).__name__}. "
            "Set ascii = true on its text fields, or choose another encoding."
        ) from exc


def run_export(
    profile: Profile,
    store: Store,
    vault: Vault,
    *,
    start: date,
    end: date,
    home_country: str = "",
    res_key: str | None = None,
    party: str = "family",
    replace: bool = False,
) -> ExportResult:
    """Build the file for the confirmed reservations arriving in [start, end].

    A reservation whose data is incomplete is left out and listed under `problems`; the
    caller decides whether a partial file is acceptable.
    """
    if party not in PARTIES:
        raise RentalkitError(f"party must be one of: {', '.join(PARTIES)}")
    if replace and not profile.replace_fields:
        raise RentalkitError(f"profile {profile.name} does not describe replacement records")
    home_country = profile.home_country or home_country
    tables = {name: Table(name, spec, profile.directory)
              for name, spec in profile.tables.items()}
    period = _period_label(start, end)
    result = ExportResult(profile=profile, period=period, content=b"", filename="", records=0)
    records: list[dict[str, Any]] = []
    for stay in guest_service.stays(store, vault, start, end, home_country):
        key = stay.reservation.key
        if res_key is not None and key != res_key:
            continue
        try:
            if profile.records == "origin":
                rows = _origin_records(profile, stay, home_country, tables)
            else:
                rows = _guest_records(profile, stay, home_country, party, tables)
        except _Problem as exc:
            result.problems.append((key, str(exc)))
            continue
        records.extend(rows)
        result.included.append(key)
        result.assumed += stay.assumed if profile.records == "origin" else 0
    result.records = len(records)
    if replace:
        # Before the first record of each group, one that carries only the group's key:
        # the receiving system reads it as "drop what you hold for this key".
        seen: set[tuple[Any, ...]] = set()
        with_markers: list[dict[str, Any]] = []
        for record in records:
            marker = tuple(record[name] for name in profile.replace_fields)
            if marker not in seen:
                seen.add(marker)
                with_markers.append({name: record[name] for name in profile.replace_fields})
            with_markers.append(record)
        records = with_markers
    result.content = _serialise(profile, records)
    extension = {"json": "json", "csv": "csv", "fixed": "txt"}[profile.format]
    try:
        result.filename = (profile.filename.format(period=period)
                           or f"{profile.name}_{period}.{extension}")
    except (KeyError, IndexError) as exc:
        raise ConfigError(f"profile {profile.name}: filename may only use {{period}}") from exc
    return result


def write_export(result: ExportResult, path: Path, store: Store) -> Path:
    """Write the file with owner-only permissions and note the fact (counts only)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(result.content)
    os.chmod(path, 0o600)
    record_export(result, store)
    return path


def record_export(result: ExportResult, store: Store) -> None:
    store.audit("", "export.run", {
        "profile": result.profile.name, "period": result.period, "records": result.records,
        "reservations": len(result.included), "left_out": len(result.problems),
    })
