"""Export files for authorities and other outside systems, described by profiles.

A profile is a TOML file in the exports folder. It says which records to write (one per
group of guests with the same origin, or one per guest), in which format (JSON, CSV or
fixed-width text) and how each field is built: which value, how a date is written, which
code table translates it. Nothing in this module is specific to one country: the profile
and its code tables are, and they live outside the package.

An export holds what its profile asks for and nothing else. A per-guest file contains
personal data: it is written with owner-only permissions and should be deleted after use.

A profile is installed from a bundle or uploaded in the browser, so it is checked when it
is loaded: it describes a file and can do nothing else. It names its code tables and its
output by file name only, its patterns can only name a value, and whatever goes wrong
while it is read or used is reported in one line that names it.
"""

from __future__ import annotations

import calendar
import codecs
import csv
import errno
import io
import json
import os
import re
import stat
import string
import tempfile
import tomllib
import unicodedata
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path, PurePosixPath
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
MAX_WIDTH = 10_000
# A bundle is limited in bytes where it is taken in, but what it costs is counted in rows
# and in lines: each row of a code table is kept in memory at every export, and each
# profile is read in full every time the profiles are listed. Both limits are far above
# what a real table (the towns of a country) or a real profile needs.
MAX_TABLE_ROWS = 500_000
MAX_PROFILE_BYTES = 1_000_000
# The same cost comes in numbers, so each limit has one for the whole. A profile may read
# one file under several table names, and each name keeps its own copy of the rows: the
# tables of a profile have a limit together (two of the largest size fit). And one bundle
# can bring sixty profiles near the size limit, which would take seconds and more than a
# gigabyte each time the profiles are listed: a listing reads the profiles up to a limit
# together (a thousand of the usual few kilobytes fit). And when a bundle is checked,
# every profile reads its tables by itself, so two hundred small profiles over one large
# table took minutes to install: one install reads up to a limit of rows over all the
# profiles it checks (ten tables of the largest size).
MAX_ROWS_TOGETHER = 1_000_000
MAX_FOLDER_BYTES = 5_000_000
MAX_ROWS_CHECKED = 5_000_000
MAX_FILENAME_LENGTH = 120
# What the name of an export file may end in. `export run` writes into the folder it is
# run from, often the checkout: these are the endings that git ignores there, and no
# other file of a project has to fear for its name (README.md, pyproject.toml).
FILENAME_ENDINGS = (".json", ".csv", ".txt")
MAX_INSTRUCTIONS_LENGTH = 2000
# The longest description, and the longest name a profile gives a value, a field or a table.
MAX_NAME_LENGTH = 200
# What a profile or a code table can raise while it is read or used. The fault is in a
# file somebody wrote, so it is reported as that file's, never as a stack trace.
PROFILE_FAULTS = (LookupError, csv.Error, TypeError, AttributeError, ValueError, RecursionError)


def _why(exc: BaseException) -> str:
    """One of the PROFILE_FAULTS in words."""
    if isinstance(exc, RecursionError):
        return "it is nested too deeply"
    text = str(exc)
    if text and isinstance(exc, (ValueError, csv.Error)):
        return text
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _is_control(char: str) -> bool:
    return unicodedata.category(char) == "Cc"


def _why_not(exc: OSError) -> str:
    """The reason the system gives for a file it refused, and nothing else of the error
    (its text also holds the whole path)."""
    return exc.strerror or type(exc).__name__


def _kind(path: Path) -> str:
    """What is at `path`: "file", "folder", or "" for nothing or anything else.

    Raises OSError when that cannot be found out, as in a folder that may not be
    entered. `Path.is_file` hides that case on some Python versions and raises on
    others, so the question is put to the system here.
    """
    try:
        mode = os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError as exc:
        # A link that points at itself is not there, and neither is a file whose name is
        # longer than the system allows: that says nothing about the folder.
        if exc.errno in (errno.ELOOP, errno.ENAMETOOLONG):
            return ""
        raise
    return "folder" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else ""


def _printable(text: str) -> str:
    """A text that never passed a validator, as it can be shown: its control characters
    (an escape sequence would act on the terminal, a line break would split the line) are
    replaced."""
    return "".join("?" if _is_control(char) else char for char in text)


def _is_plain(text: str) -> bool:
    """Short and without control characters: what a profile calls something is printed
    on the terminal as it is, in the list of profiles and in the "to do" lines."""
    return len(text) <= MAX_NAME_LENGTH and not any(_is_control(char) for char in text)


def _plain_name(value: str) -> str:
    if not _is_plain(value):
        raise ValueError(f"a name of at most {MAX_NAME_LENGTH} characters, without control "
                         "characters")
    return value


def _plain_names(value: dict[str, Any]) -> dict[str, Any]:
    for name in value:
        _plain_name(name)
    return value


def _placeholders(pattern: str) -> list[str]:
    """The names a pattern refers to, as in "{name} {district}".

    A placeholder may only name a value. Everything else a format string can do (reach
    into the value with a dot or an index, convert it, pad it) is refused.
    """
    try:
        parts = list(string.Formatter().parse(pattern))
    except ValueError as exc:
        raise ValueError(f"{pattern!r} is not a usable pattern: {exc}") from None
    names = []
    for _, name, spec, conversion in parts:
        if name is None:
            continue
        if (not name or name.isdigit() or spec or conversion
                or any(char in name for char in ".[]{}")):
            raise ValueError(f"{pattern!r}: a placeholder is a plain name in braces, such as "
                             "{name}, and nothing more")
        names.append(name)
    return names


def _codec(value: str) -> str:
    """A plain codec name that Python knows as a text encoding."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("an encoding is a codec name such as utf-8 or latin-1")
    try:
        codecs.lookup(value)
        "".encode(value)
        b"".decode(value)
    except (LookupError, ValueError, TypeError):
        raise ValueError(f"unknown text encoding {value!r}") from None
    return value


def _delimiter(value: str) -> str:
    if len(value) != 1 or value in '"\r\n\x00':
        raise ValueError("a delimiter is exactly one character, and not a quote or a line "
                         "break")
    try:
        csv.writer(io.StringIO(), delimiter=value, lineterminator="\n")
    except (TypeError, ValueError, csv.Error) as exc:
        raise ValueError(f"not a usable delimiter: {exc}") from None
    return value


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

    _known_encoding = field_validator("encoding")(_codec)
    _one_character = field_validator("delimiter")(_delimiter)

    @field_validator("file")
    @classmethod
    def _beside_the_profile(cls, value: str) -> str:
        if Path(value).name != value or value in ("", ".", ".."):
            raise ValueError("a code table is a file name, next to the profile (no folders)")
        return _plain_name(value)

    @field_validator("keys")
    @classmethod
    def _columns_only(cls, value: list[str]) -> list[str]:
        for pattern in value:
            _placeholders(pattern)
        return value


class FieldSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str = ""
    value: str | None = None  # a named value, see COMMON_VALUES and the others
    text: str | None = None  # or a fixed text
    fallback: str | None = None  # another named value, used when `value` is empty
    width: int | None = Field(default=None, ge=1, le=MAX_WIDTH)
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

    _plain = field_validator("name")(_plain_name)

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
    # What the owner does with the file once it is written: where it is uploaded, by
    # when, what comes back. Plain text, shown as it is and never as a link.
    instructions: str = ""
    values: dict[str, str | int] = Field(default_factory=dict)  # constants, e.g. a property code
    tables: dict[str, TableSpec] = Field(default_factory=dict)
    fields: list[FieldSpec] = Field(min_length=1)

    _known_encoding = field_validator("encoding")(_codec)
    _one_character = field_validator("delimiter")(_delimiter)
    _plain = field_validator("values", "tables")(_plain_names)

    @field_validator("description")
    @classmethod
    def _one_line(cls, value: str) -> str:
        if not _is_plain(value):
            raise ValueError(f"one line of at most {MAX_NAME_LENGTH} characters, without "
                             "control characters")
        return value

    @field_validator("home_country")
    @classmethod
    def _home(cls, value: str) -> str:
        return to_alpha3(value)

    @field_validator("filename")
    @classmethod
    def _a_name_not_a_path(cls, value: str) -> str:
        if any(name != "period" for name in _placeholders(value)):
            raise ValueError("the only placeholder a file name may hold is {period}")
        if "/" in value or "\\" in value or value.startswith("."):
            raise ValueError("a file name, not a path: no folder and no leading dot")
        if len(value) > MAX_FILENAME_LENGTH or any(_is_control(char) for char in value):
            raise ValueError(f"a file name of at most {MAX_FILENAME_LENGTH} characters, "
                             "without control characters")
        if value and not value.endswith(FILENAME_ENDINGS):
            raise ValueError("a file name ends in .json, .csv or .txt")
        return value

    @field_validator("instructions")
    @classmethod
    def _plain_text(cls, value: str) -> str:
        value = value.replace("\r\n", "\n").strip()
        if len(value) > MAX_INSTRUCTIONS_LENGTH:
            raise ValueError(f"at most {MAX_INSTRUCTIONS_LENGTH} characters")
        if any(_is_control(char) and char != "\n" for char in value):
            raise ValueError("plain text only: line breaks are the only control characters "
                             "it may hold")
        return value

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


def _parse_profile(text: str, path: Path) -> Profile:
    """The profile written in `text`, as if it were the file at `path`."""
    try:
        data = tomllib.loads(text)
        profile = Profile.model_validate({**data, "name": path.stem, "directory": path.parent})
        profile.check()
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"cannot read export profile {path}: {_printable(str(exc))}") from exc
    except ValidationError as exc:
        # The line quotes names that passed no rule (a setting the tool does not know, a
        # name that is refused), so it is made printable here.
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors())
        raise ConfigError(f"invalid export profile {path}: {_printable(problems)}") from exc
    except PROFILE_FAULTS as exc:
        raise ConfigError(f"invalid export profile {path}: {_printable(_why(exc))}") from exc
    return profile


def _profile_text(path: Path) -> str:
    """The text of a profile file, which is not read when it is larger than a profile
    may be. Raises ConfigError for that, and OSError and UnicodeDecodeError."""
    if path.stat().st_size > MAX_PROFILE_BYTES:
        raise ConfigError(f"export profile {path} is larger than "
                          f"{MAX_PROFILE_BYTES // 1_000_000} MB, the limit for a profile")
    return path.read_text(encoding="utf-8")


def load_profile(path: Path) -> Profile:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", path.stem):
        raise ConfigError(
            f"{_printable(path.name)}: a profile name uses only letters, digits, - and _")
    try:
        text = _profile_text(path)
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read export profile {path}: {exc}") from exc
    return _parse_profile(text, path)


@contextmanager
def _using(profile: Profile) -> Iterator[None]:
    """Whatever a profile or its tables raise while they are used is reported as the
    profile's fault, in one line."""
    try:
        yield
    except PROFILE_FAULTS as exc:
        raise ConfigError(
            f"export profile {profile.name} cannot be used: {_why(exc)}") from exc


def empty_values(profile: Profile) -> list[str]:
    """Constants under [values] that a field needs and that are still empty: the profile
    cannot write a file until its owner fills them in (a property code, an account
    number...)."""
    needed = {named
              for top in profile.fields for spec in top.every() if not spec.optional
              for named in (spec.value, spec.fallback) if named}
    return [name for name, value in profile.values.items() if value == "" and name in needed]


def missing_tables(profile: Profile) -> list[str]:
    """The code tables a profile names (file names) that are not next to it. A name the
    system cannot hold (too long for a file) is one of them, like any file that is not
    there: it must never cost the page that lists the profiles."""
    return sorted({spec.file for spec in profile.tables.values()
                   if _kind(profile.directory / spec.file) != "file"})


def table_problems(profile: Profile) -> list[str]:
    """One sentence for each code table that is missing."""
    return [f"code table {name} is missing: install the bundle again, or copy the file next "
            "to the profile" for name in missing_tables(profile)]


def require_tables(profile: Profile) -> None:
    """Refuse, in the words the Exports page uses, a profile whose tables are not there."""
    problems = table_problems(profile)
    if problems:
        raise ConfigError(f"profile {profile.name}: {'; '.join(problems)}")


def _reading_cost(path: Path) -> int:
    """The bytes a listing reads of this file: its size, or nothing when it is larger
    than a profile may be (it is refused unread) or cannot be looked at."""
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    return size if size <= MAX_PROFILE_BYTES else 0


def find_profiles(directory: Path) -> tuple[list[Profile], list[str]]:
    """The usable profiles of the exports folder, and one line for each file there that is
    not one.

    A stray or broken file never hides the good profiles. Names that start with a dot
    (the copies some systems leave next to a file) are skipped without a word. The
    profiles are read in the order of their names up to MAX_FOLDER_BYTES together; the
    files past that are counted in one line.
    """
    good: list[Profile] = []
    problems: list[str] = []
    try:
        paths = []
        if directory.is_dir():
            # Listed once by hand: `glob` says nothing about a folder it may not read,
            # and the page would show "no profile installed".
            os.scandir(directory).close()
            paths = sorted(directory.glob("*.toml"))
    except OSError as exc:
        return good, [f"cannot read the exports folder {directory}: {exc}"]
    room = MAX_FOLDER_BYTES
    unread = 0
    for path in paths:
        if path.name.startswith("."):
            continue
        room -= _reading_cost(path)
        if room < 0:
            unread += 1
            continue
        try:
            good.append(load_profile(path))
        except ConfigError as exc:
            problems.append(str(exc))
    if unread:
        problems.append(
            f"{unread} more file(s) in {directory} were not read: the profiles there are "
            f"larger than {MAX_FOLDER_BYTES // 1_000_000} MB together. Move the ones you do "
            "not use out of that folder")
    return good, problems


def list_profiles(directory: Path) -> list[Profile]:
    """The usable profiles of the exports folder."""
    return find_profiles(directory)[0]


def home_country(directory: Path) -> str:
    """The country the installed profiles are written for (ISO alpha-3): the one that
    those which name a country agree on. "" when none names one or when they disagree."""
    named = {profile.home_country for profile in find_profiles(directory)[0]
             if profile.home_country}
    return named.pop() if len(named) == 1 else ""


def get_profile(directory: Path, name: str) -> Profile:
    path = directory / f"{name}.toml"
    try:
        found = bool(re.fullmatch(r"[A-Za-z0-9_-]+", name)) and _kind(path) == "file"
    except OSError as exc:
        raise RentalkitError(
            f"cannot look into the exports folder {directory}: {_why_not(exc)}. Check that "
            "the user rentalkit runs as may read and write that folder.") from exc
    if not found:
        available = ", ".join(profile.name for profile in find_profiles(directory)[0])
        hint = (f"available: {available}" if available else
                "none is installed: `rentalkit export install <folder or zip>` installs a "
                "profile bundle")
        raise RentalkitError(f"no export profile named {name!r} in {directory} ({hint})")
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
    def __init__(self, name: str, spec: TableSpec, directory: Path,
                 room: int | None = None) -> None:
        """Read and index the table. `room` is how many rows it may add to those the
        other tables of its profile hold (see MAX_ROWS_TOGETHER)."""
        self.name = name
        self.spec = spec
        path = directory / spec.file
        try:
            with path.open(encoding=spec.encoding, newline="") as handle:
                rows = []
                # Row by row, so that a table beyond the limit is given up at the limit
                # and not after all of it was read into memory.
                for row in csv.DictReader(handle, delimiter=spec.delimiter):
                    if len(rows) >= MAX_TABLE_ROWS:
                        raise ConfigError(f"code table {path} has more than "
                                          f"{MAX_TABLE_ROWS:,} rows, the limit for a code table")
                    if room is not None and len(rows) >= room:
                        raise ConfigError(
                            f"code table {path} brings the tables of this profile above "
                            f"{MAX_ROWS_TOGETHER:,} rows together, the limit for one profile")
                    rows.append(row)
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read code table {path}: {exc}") from exc
        except PROFILE_FAULTS as exc:
            raise ConfigError(f"cannot read code table {path}: {_why(exc)}") from exc
        self.rows = len(rows)
        self.index: dict[str, list[dict[str, str]]] = {}
        for row in rows:
            try:
                clean = {key: (value or "").strip() for key, value in row.items() if key}
                keys = {_norm(pattern.format(**clean)) for pattern in spec.keys}
            except (KeyError, IndexError) as exc:
                raise ConfigError(f"code table {path} has no column {exc}") from exc
            except PROFILE_FAULTS as exc:
                raise ConfigError(f"code table {path} cannot be used: {_why(exc)}") from exc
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
        if guest.anonymous and entry.erased:
            raise _Problem(f"{number}: the personal data was already erased")
        if guest.anonymous:
            # Never erased: somebody of whom only the origin was entered.
            raise _Problem(f"{number} is a head count: this file needs the guest's own data")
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
    arrivals: int = 0  # reservations of the period that were looked at
    registered: int = 0  # guests in the register for those reservations
    # Reservations written with more guests registered than booked. Somebody may be there
    # twice (a head count and a document read later), or a baby the booking does not
    # count was registered: the owner is told, and the stay is written all the same.
    more_than_booked: list[str] = field(default_factory=list)
    # Reservations left out because nobody is registered for them. Looking at the guests
    # of such a stay shows nothing: it needs somebody registered, and for a file by origin
    # a head count is enough. The caller says so.
    unregistered: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.problems


def month_window(text: str) -> tuple[date, date]:
    """'2027-03' -> first and last day of that month."""
    match = re.fullmatch(r"(\d{4})-(\d{2})", text.strip())
    if not match or not 1 <= int(match.group(2)) <= 12 or int(match.group(1)) < 1:
        raise RentalkitError(f"{text!r} is not a month written as YYYY-MM")
    year, month = int(match.group(1)), int(match.group(2))
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _month_ending_before(day: date) -> str:
    try:
        last = day.replace(day=1) - timedelta(days=1)
    except OverflowError:
        return ""
    return f"{last.year:04d}-{last.month:02d}"


def last_complete_month(today: date) -> str:
    """The month that ended most recently, as YYYY-MM: the one a monthly file is usually
    made for."""
    return _month_ending_before(today)


def month_before(text: str) -> str:
    """'2027-03' -> '2027-02'. "" when there is none."""
    return _month_ending_before(month_window(text)[0])


def _period_label(start: date, end: date) -> str:
    if start == end:
        return start.isoformat()
    month = f"{start.year:04d}-{start.month:02d}"  # %Y is not padded everywhere
    if (start, end) == month_window(month):
        return month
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
            f"profile {profile.name}: the export cannot be written as {profile.encoding}: "
            f"{type(exc).__name__}. Set ascii = true on its text fields, or choose another "
            "encoding."
        ) from exc


def load_tables(profile: Profile) -> dict[str, Table]:
    """The code tables of a profile, read and indexed. Refuses, naming the profile, when
    one is missing or cannot be used."""
    require_tables(profile)
    tables: dict[str, Table] = {}
    room = MAX_ROWS_TOGETHER
    for name, spec in profile.tables.items():
        try:
            tables[name] = Table(name, spec, profile.directory, room)
        except ConfigError as exc:
            raise ConfigError(f"profile {profile.name}: {exc}") from exc
        room -= tables[name].rows
    return tables


def _file_name(profile: Profile, period: str) -> str:
    extension = {"json": "json", "csv": "csv", "fixed": "txt"}[profile.format]
    # A file name, never a path: a profile does not decide where the file is written.
    name = Path(profile.filename.format(period=period)).name
    return name or f"{profile.name}_{period}.{extension}"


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
    caller decides whether a partial file is acceptable. A profile that cannot work (a
    code table is missing or unreadable) is refused before any reservation is looked at.
    """
    if party not in PARTIES:
        raise RentalkitError(f"party must be one of: {', '.join(PARTIES)}")
    if replace and not profile.replace_fields:
        raise RentalkitError(f"profile {profile.name} does not describe replacement records")
    home_country = profile.home_country or home_country
    tables = load_tables(profile)
    period = _period_label(start, end)
    result = ExportResult(profile=profile, period=period, content=b"", filename="", records=0)
    records: list[dict[str, Any]] = []
    stays = [stay for stay in guest_service.stays(store, vault, start, end, home_country)
             if res_key is None or stay.reservation.key == res_key]
    result.arrivals = len(stays)
    result.registered = sum(len(stay.entries) for stay in stays)
    with _using(profile):
        for stay in stays:
            key = stay.reservation.key
            try:
                if profile.records == "origin":
                    rows = _origin_records(profile, stay, home_country, tables)
                else:
                    rows = _guest_records(profile, stay, home_country, party, tables)
            except _Problem as exc:
                result.problems.append((key, str(exc)))
                # With nobody registered, a file by origin still takes the country of the
                # booking: such a stay is left out for want of a guest only when that
                # gave a problem, and otherwise for something in its record.
                if not stay.entries and (profile.records == "guest" or stay.problems):
                    result.unregistered.append(key)
                continue
            records.extend(rows)
            result.included.append(key)
            if 0 < stay.expected < len(stay.entries):
                result.more_than_booked.append(key)
            result.assumed += stay.assumed if profile.records == "origin" else 0
        result.records = len(records)
        if replace:
            # Before the first record of each group, one that carries only the group's
            # key: the receiving system reads it as "drop what you hold for this key".
            seen: set[tuple[Any, ...]] = set()
            with_markers: list[dict[str, Any]] = []
            for record in records:
                marker = tuple(record[name] for name in profile.replace_fields)
                if marker not in seen:
                    seen.add(marker)
                    with_markers.append(
                        {name: record[name] for name in profile.replace_fields})
                with_markers.append(record)
            records = with_markers
        result.content = _serialise(profile, records)
        result.filename = _file_name(profile, period)
    return result


def write_export(result: ExportResult, path: Path, store: Store) -> Path:
    """Write the file with owner-only permissions and note the fact (counts only)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(result.content)
    os.chmod(path, 0o600)
    record_export(result, store)
    return path


EXPORT_ACTION = "export.run"


def record_export(result: ExportResult, store: Store) -> None:
    store.audit("", EXPORT_ACTION, {
        "profile": result.profile.name, "period": result.period, "records": result.records,
        "reservations": len(result.included), "left_out": len(result.problems),
    })


@dataclass
class Written:
    """The newest file written from a profile, as the audit log remembers it."""

    period: str
    day: date  # at the property
    records: int

    @property
    def text(self) -> str:
        return (f"{self.period}, on {self.day.isoformat()}, {self.records} "
                f"record{'' if self.records == 1 else 's'}")


def last_written(store: Store, tz: tzinfo) -> dict[str, Written]:
    """For each profile name, the last file written from it on this machine (by the
    command line or as a download), from the audit records that every export leaves."""
    found: dict[str, Written] = {}
    for entry in store.audit_actions(EXPORT_ACTION):
        detail = entry["detail"]
        name = detail.get("profile") if isinstance(detail, dict) else None
        if not isinstance(name, str) or name in found:
            continue
        try:
            day = datetime.fromisoformat(entry["ts"]).astimezone(tz).date()
            found[name] = Written(period=str(detail["period"]), day=day,
                                  records=int(detail["records"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return found


# ------------------------------------------------------------- install and settings

BUNDLE_SUFFIXES = (".toml", ".csv")
MAX_BUNDLE_FILES = 200
MAX_BUNDLE_FILE_BYTES = 20_000_000
MAX_BUNDLE_BYTES = 60_000_000
MAX_VALUE_LENGTH = 200
# How much profile text a replacement reads again to carry values over, in characters.
# Each value is put into the new profile by itself and the whole profile is read again to
# check it, so a profile of a megabyte with thousands of values would take hours. Past
# this the values are named as not carried over. No real profile comes near it: one of
# 10 kB carries a thousand values over.
MAX_CARRY_OVER = 10_000_000
_BUNDLE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.(toml|csv)")


@dataclass
class InstallReport:
    """What `install_profiles` did. Names only."""

    target: Path
    installed: list[str] = field(default_factory=list)  # new profiles
    replaced: list[str] = field(default_factory=list)  # profiles overwritten on request
    kept: list[str] = field(default_factory=list)  # already there and different: left alone
    unchanged: list[str] = field(default_factory=list)  # already there and identical
    tables: list[str] = field(default_factory=list)  # code tables written
    todo: dict[str, list[str]] = field(default_factory=dict)  # profile -> values still empty
    # profile -> values the owner had set that could not be put into the new profile
    lost: dict[str, list[str]] = field(default_factory=dict)
    # profile -> values of the old profile that the new one has no place for: nothing
    # can be set again under that name
    gone: dict[str, list[str]] = field(default_factory=dict)
    # profile -> values that kept what the old profile held although the bundle brings
    # another value: the owner's own code, or a constant the bundle's author changed
    kept_values: dict[str, list[str]] = field(default_factory=dict)
    # code table -> installed profiles outside the bundle that read it, and so use its
    # new content from now on
    shared: dict[str, list[str]] = field(default_factory=dict)


def _checked(name: str, data: bytes, total: int) -> int:
    if len(name) > MAX_NAME_LENGTH:
        # A zip file or an upload can name a file as it likes; a folder could not hold it.
        raise RentalkitError(
            f"{name[:MAX_NAME_LENGTH]!r}...: the file name of a profile or a code table has "
            f"at most {MAX_NAME_LENGTH} characters")
    if not _BUNDLE_NAME.fullmatch(name):
        raise RentalkitError(f"{name!r} is not a usable file name for a profile or a code table")
    if len(data) > MAX_BUNDLE_FILE_BYTES:
        raise RentalkitError(f"{name} is larger than {MAX_BUNDLE_FILE_BYTES // 1_000_000} MB")
    total += len(data)
    if total > MAX_BUNDLE_BYTES:
        raise RentalkitError(f"the bundle is larger than {MAX_BUNDLE_BYTES // 1_000_000} MB")
    return total


def _add(files: dict[str, bytes], name: str, data: bytes) -> None:
    if name in files:
        raise RentalkitError(f"the bundle holds two files named {name}")
    if len(files) >= MAX_BUNDLE_FILES:
        raise RentalkitError(f"the bundle holds more than {MAX_BUNDLE_FILES} files")
    files[name] = data


def _folder_files(source: Path) -> dict[str, bytes]:
    folder = source / "exports" if (source / "exports").is_dir() else source
    files: dict[str, bytes] = {}
    total = 0
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in BUNDLE_SUFFIXES or path.name.startswith("."):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        if path.stat().st_size > MAX_BUNDLE_FILE_BYTES:
            raise RentalkitError(
                f"{path.name} is larger than {MAX_BUNDLE_FILE_BYTES // 1_000_000} MB")
        data = path.read_bytes()
        total = _checked(path.name, data, total)
        _add(files, path.name, data)
    return files


def _zip_files(source: Path | io.BytesIO, label: str) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    total = 0
    try:
        with zipfile.ZipFile(source) as archive:
            wanted = []
            for info in archive.infolist():
                path = PurePosixPath(info.filename.replace("\\", "/"))
                link = (info.external_attr >> 16) & 0o170000 == 0o120000
                if (info.is_dir() or link or path.suffix.lower() not in BUNDLE_SUFFIXES
                        or path.name.startswith(".") or "__MACOSX" in path.parts):
                    continue
                wanted.append((path, info))
            # The profiles are in the bundle's "exports" folder when it has one, otherwise
            # next to its first profile; other folders (notes, scripts) are not looked at.
            # A zip file without a profile is one that refreshes code tables: the tables
            # nearest to its top are taken.
            inside = [(path, info) for path, info in wanted if "exports" in path.parts[:-1]]
            if not inside:
                tomls = [path for path, _ in wanted if path.suffix.lower() == ".toml"]
                first = tomls or [path for path, _ in wanted]
                top = min(first, key=lambda path: len(path.parts)).parent if first else None
                inside = [(path, info) for path, info in wanted if path.parent == top]
            for path, info in inside:
                with archive.open(info) as member:
                    data = member.read(MAX_BUNDLE_FILE_BYTES + 1)
                total = _checked(path.name, data, total)
                _add(files, path.name, data)
    except RentalkitError:
        raise
    except Exception as exc:  # a damaged archive raises whatever its decompressor raises
        raise RentalkitError(f"cannot read the zip file {label}: {exc}") from exc
    return files


def _source_files(source: Path) -> dict[str, bytes]:
    """The files of a bundle as they are on the disk. Raises OSError."""
    if source.is_dir():
        return _folder_files(source)
    if source.is_file() and zipfile.is_zipfile(source):
        return _zip_files(source, source.name)
    if source.is_file() and source.suffix.lower() in BUNDLE_SUFFIXES:
        data = source.read_bytes()
        _checked(source.name, data, 0)
        return {source.name: data}
    raise RentalkitError(f"{source} is not a folder, a zip file, a profile or a code table")


def bundle_files(source: Path) -> dict[str, bytes]:
    """The profiles (.toml) and code tables (.csv) of a bundle: a folder or a zip file."""
    try:
        files = _source_files(source)
    except OSError as exc:
        # A file of the bundle that may not be read, or a folder that may not be entered.
        # The file is named when the system says that it was a profile or a code table.
        named = exc.filename
        inside = Path(named).name if isinstance(named, str | os.PathLike) else ""
        is_file = inside != source.name and inside.lower().endswith(BUNDLE_SUFFIXES)
        which = f"{_printable(inside)} in " if is_file else ""
        raise RentalkitError(
            f"cannot read {which}the bundle {source}: {_why_not(exc)}. Nothing was installed. "
            "Check that the user rentalkit runs as may read the bundle, then install "
            "again.") from exc
    if not files:
        raise RentalkitError(f"no profile (.toml) or code table (.csv) found in {source}")
    return files


def uploaded_files(uploads: list[tuple[str, bytes]]) -> dict[str, bytes]:
    """The same, from files handed over one by one (a web upload): zip files are opened,
    profiles and code tables are taken as they are."""
    files: dict[str, bytes] = {}
    total = 0
    for filename, data in uploads:
        name = PurePosixPath(filename.replace("\\", "/")).name
        # A zip file begins with PK, and so can the text of a code table (a column named
        # PK): a file that is named as a profile or a table is never opened as a zip.
        named = PurePosixPath(name).suffix.lower() in BUNDLE_SUFFIXES
        if data.startswith(b"PK") and not named:
            for inner, content in _zip_files(io.BytesIO(data), name or "upload").items():
                total = _checked(inner, content, total)
                _add(files, inner, content)
        else:
            total = _checked(name, data, total)
            _add(files, name, data)
    if not files:
        raise RentalkitError("no profile (.toml) or code table (.csv) was found in the upload")
    return files


def _write_private(path: Path, data: bytes) -> None:
    """Write for the owner only, replacing the file in one step. A write that fails
    leaves the file as it was and no temporary file next to it. Raises OSError."""
    temporary = path.with_name(f".{path.name}.new")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError:
        with suppress(OSError):
            temporary.unlink()
        raise


WRITE_ADVICE = "Check that the user rentalkit runs as may write to that folder"


def _look_ahead(names: list[str], target: Path) -> None:
    """Refuse what can be seen to fail before anything is checked or written: a file
    where the exports folder should be, a folder that may not be entered, a folder where
    a file of the bundle should go."""
    try:
        if _kind(target) == "file":
            raise RentalkitError(
                f"cannot create the exports folder {target}: a file of that name is in the "
                "way. Nothing was installed. Move the file away, or name another folder as "
                "exports_dir in the config.")
        blocked = [name for name in names if _kind(target / name) == "folder"]
    except OSError as exc:
        raise RentalkitError(
            f"cannot look into the exports folder {target}: {_why_not(exc)}. Nothing was "
            "installed. Check that the user rentalkit runs as may read and write that "
            "folder, then install again.") from exc
    if blocked:
        raise RentalkitError(
            f"cannot write {blocked[0]} into the exports folder {target}: a folder of that "
            "name is in the way. Nothing was installed. Move the folder away, then install "
            "again.")


def _create_folder(target: Path) -> None:
    """Create the exports folder, for its owner only, when it is not there."""
    try:
        if not target.is_dir():
            target.mkdir(parents=True, mode=0o700)
            os.chmod(target, 0o700)
    except OSError as exc:
        raise RentalkitError(
            f"cannot create the exports folder {target}: {_why_not(exc)}. Nothing was "
            "installed. Check exports_dir in the config, and that the user rentalkit runs "
            "as may write there.") from exc


def _own_values(path: Path) -> tuple[dict[str, str | int], list[str]] | None:
    """The constants an installed profile holds under [values] that are not empty: what
    its owner may have filled in. With them come the names of the values that are of a
    kind no profile can hold (a date, a list), which nothing can carry over.

    A profile that loads gives its values as it used them (5.0 as 5). One that is refused
    as a whole, by a rule that is newer than the profile, has its [values] table read by
    itself. None when the file cannot be read.
    """
    try:
        loaded = load_profile(path).values
    except ConfigError:
        pass
    else:
        return {key: value for key, value in loaded.items() if value != ""}, []
    try:
        values = tomllib.loads(_profile_text(path)).get("values", {})
    except (OSError, ValueError, RecursionError, ConfigError):
        return None
    if not isinstance(values, dict):
        return {}, []
    usable = {key: value for key, value in values.items()
              if isinstance(value, str | int) and not isinstance(value, bool) and value != ""}
    return usable, [key for key, value in values.items() if key not in usable and value != ""]


def _shown(name: str) -> str:
    """A name from a file that was never checked as a whole, as a report can hold it:
    printable, and no longer than a name may be."""
    cut = name if len(name) <= MAX_NAME_LENGTH else name[:MAX_NAME_LENGTH] + "..."
    return _printable(cut)


def _carried_over(text: str, path: Path, report: InstallReport) -> str:
    """The text of a new profile with the values of the installed one it replaces.

    A value that was there wins over the bundle's, because it may be the owner's. The
    tool cannot tell the owner's own code from a constant of the bundle, so the report
    names every value that was kept against the bundle, every value that could not be
    put into the new text and every value the new profile has no place for. Nothing is
    written.
    """
    fresh = _parse_profile(text, path).values
    found = _own_values(path)
    if found is None:
        # Nothing of the old file can be read: every value may have been the owner's.
        if fresh:
            report.lost[path.stem] = list(fresh)
        return text
    mine, other_kind = found
    stem = path.stem
    room = MAX_CARRY_OVER
    for key, value in mine.items():
        if key not in fresh:
            report.gone.setdefault(stem, []).append(_shown(key))
        elif fresh[key] != value:
            room -= len(text)
            carried = None
            if room >= 0:
                with suppress(RentalkitError):
                    carried = _with_value(text, path, key, str(value))
            if carried is None:
                report.lost.setdefault(stem, []).append(key)
                continue
            text = carried
            # Told only when the bundle really has something else: not for the empty
            # place the owner filled in, nor for 5 that became "5".
            if str(fresh[key]) not in ("", str(value)):
                report.kept_values.setdefault(stem, []).append(key)
    for key in other_kind:
        if key in fresh:
            report.lost.setdefault(stem, []).append(key)
        else:
            report.gone.setdefault(stem, []).append(_shown(key))
    return text


def _holds(path: Path, data: bytes) -> bool:
    """Whether the file at `path` is there and holds exactly `data`."""
    try:
        return path.is_file() and path.read_bytes() == data
    except OSError:
        return False


class _RowsChecked:
    """The rows of code tables one install may still read while it checks a bundle: over
    the profiles of the bundle and over the installed profiles that read its tables (see
    MAX_ROWS_CHECKED)."""

    def __init__(self) -> None:
        self.left = MAX_ROWS_CHECKED

    def read(self, name: str, spec: TableSpec, stage: Path, room: int) -> int:
        """Read one table of the bundle for one profile and return its number of rows.
        Raises ConfigError when the profile cannot use the table, and RentalkitError when
        the install has read more than it may."""
        rows = Table(name, spec, stage, room).rows
        self.left -= rows
        if self.left < 0:
            raise RentalkitError(
                f"checking this bundle means reading more than {MAX_ROWS_CHECKED:,} rows of "
                "code tables, because every profile reads its tables by itself. Nothing was "
                "installed. Install the bundle in parts: the code tables with a few of the "
                "profiles first, then the others. If very many installed profiles read one "
                "of its tables, move those you do not use out of the exports folder first.")
        return rows


def _other_readers(files: dict[str, bytes], target: Path, stage: Path, replace: bool,
                   checked: _RowsChecked) -> dict[str, list[str]]:
    """Check the bundle's code tables against the installed profiles that stay as they
    are. Returns, for each table, the profiles outside the bundle that read it.

    Code tables lie next to each other in the exports folder, so a table of the bundle
    takes the place of one with the same file name, whoever reads it: a profile of
    another bundle, or the owner's version of a profile that is kept. Such a profile
    would write the new codes without a word, or stop working at its next export. So the
    first is reported, and the second is refused here, before anything is written.
    Raises ConfigError.
    """
    shared: dict[str, list[str]] = {}
    for profile in find_profiles(target)[0]:
        bundled = files.get(f"{profile.name}.toml")
        if bundled is not None and (replace or _holds(target / f"{profile.name}.toml", bundled)):
            continue  # it is, or becomes, the bundle's own profile, which was checked
        room = MAX_ROWS_TOGETHER
        for table_name, spec in profile.tables.items():
            if spec.file not in files or _holds(target / spec.file, files[spec.file]):
                continue
            try:
                room -= checked.read(table_name, spec, stage, room)
            except ConfigError as exc:
                if bundled is not None:
                    raise ConfigError(
                        f"profile {profile.name} is installed in another version than the "
                        "bundle's, and that version cannot use the bundle's code table "
                        f"{spec.file}: {exc}. Nothing was installed. Install again and have "
                        "the profiles you already have replaced: the values you filled in "
                        "are carried over.") from None
                raise ConfigError(
                    f"the bundle's code table {spec.file} would replace the one that the "
                    f"installed profile {profile.name} reads, and {profile.name} cannot use "
                    f"it: {exc}. Nothing was installed. If these are two different tables, "
                    "give one of them another file name and change the `file` line of its "
                    "profile.") from None
            readers = shared.setdefault(spec.file, [])
            if bundled is None and profile.name not in readers:
                readers.append(profile.name)
    return {table: readers for table, readers in shared.items() if readers}


def _no_staging(exc: OSError, folder: str = "") -> RentalkitError:
    where = f" {folder}" if folder else ""
    return RentalkitError(
        f"cannot check the bundle: the folder for temporary files{where} cannot be written "
        f"({_why_not(exc)}). Nothing was installed. Make room there, or name another folder "
        "in the environment variable TMPDIR, then install again.")


@contextmanager
def _staged(files: dict[str, bytes]) -> Iterator[Path]:
    """A temporary folder that holds the files of a bundle, where they are checked before
    anything is installed. It is removed afterwards."""
    try:
        staging = tempfile.TemporaryDirectory(prefix="rentalkit-exports-")
    except OSError as exc:
        raise _no_staging(exc) from exc
    with staging as folder:
        stage = Path(folder)
        try:
            for name, data in files.items():
                (stage / name).write_bytes(data)
        except OSError as exc:
            raise _no_staging(exc, str(stage.parent)) from exc
        yield stage


def install_files(files: dict[str, bytes], target: Path, *, replace: bool = False
                  ) -> InstallReport:
    """Put profiles and code tables into the exports folder.

    Everything is checked first: one invalid file and nothing is written. A code table is
    always refreshed. A profile that is already there and differs is left alone, because
    it holds the owner's settings; with `replace` it is overwritten and the values the
    owner had filled in are carried over.
    """
    _look_ahead(sorted(files), target)
    profiles = sorted(name for name in files if name.endswith(".toml"))
    with _staged(files) as stage:
        checked = _RowsChecked()
        try:
            for name in profiles:
                profile = load_profile(stage / name)
                room = MAX_ROWS_TOGETHER
                for table_name, spec in profile.tables.items():
                    if spec.file in files:
                        try:
                            room -= checked.read(table_name, spec, stage, room)
                        except ConfigError as exc:
                            raise ConfigError(f"profile {profile.name}: {exc}") from None
                    elif _kind(target / spec.file) != "file":
                        raise RentalkitError(
                            f"profile {profile.name} needs the code table {spec.file}, which "
                            f"is neither in the bundle nor in {target}")
            shared = _other_readers(files, target, stage, replace, checked)
        except ConfigError as exc:
            raise ConfigError(str(exc).replace(f"{stage}{os.sep}", "")) from None

    _create_folder(target)
    report = InstallReport(target=target, shared=shared)
    for name, data in sorted(files.items()):
        try:
            _install_file(name, data, target, replace, report)
        except OSError as exc:
            written = len(report.tables) + len(report.installed) + len(report.replaced)
            so_far = (f"{written} file(s) of the bundle were written before that" if written
                      else "Nothing was installed")
            raise RentalkitError(
                f"cannot write {name} into the exports folder {target}: {_why_not(exc)}. "
                f"{so_far}. {WRITE_ADVICE}, then install again.") from exc
    for profile in find_profiles(target)[0]:
        missing = empty_values(profile)
        if missing:
            report.todo[profile.name] = missing
    return report


def _install_file(name: str, data: bytes, target: Path, replace: bool,
                  report: InstallReport) -> None:
    """Put one checked file of a bundle into the exports folder and note what was done
    with it. Raises OSError."""
    destination = target / name
    if name.endswith(".csv"):
        _write_private(destination, data)
        report.tables.append(name)
        return
    stem = name[: -len(".toml")]
    if not destination.exists():
        _write_private(destination, data)
        report.installed.append(stem)
    elif destination.read_bytes() == data:
        report.unchanged.append(stem)
    elif not replace:
        report.kept.append(stem)
    else:
        # The owner's values go into the new text before anything is written, so a
        # value that cannot be carried over never costs the profile that held it.
        text = _carried_over(data.decode("utf-8"), destination, report)
        _write_private(destination, text.encode("utf-8"))
        report.replaced.append(stem)


def install_profiles(source: Path, target: Path, *, replace: bool = False) -> InstallReport:
    """Install a profile bundle (a folder, a zip file or a single file)."""
    return install_files(bundle_files(source), target, replace=replace)


# The heading of a section, such as "[values]  # yours". No two parts of the pattern can
# match the same characters (the name takes the blanks around it and is stripped
# afterwards), so a line that opens a bracket and never closes it is read in one pass,
# and not in a number of tries that grows with the cube of its length.
_SECTION = re.compile(r"\s*\[([^\]]+)\]\s*(#.*)?")


def _with_value(text: str, path: Path, name: str, value: str) -> str:
    """The text of a profile with one constant under [values] changed, and everything
    else, comments included, as it was. Nothing is written."""
    profile = _parse_profile(text, path)
    if name not in profile.values:
        known = ", ".join(sorted(profile.values)) or "none"
        raise RentalkitError(
            f"profile {profile.name} has no value named {name!r} (it has: {known})")
    value = value.strip()
    if len(value) > MAX_VALUE_LENGTH or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise RentalkitError(f"{name}: a value is one line of at most {MAX_VALUE_LENGTH} "
                             "characters")
    wanted: str | int
    if isinstance(profile.values[name], int):
        if not re.fullmatch(r"-?\d+", value):
            raise RentalkitError(f"{name} is a number in profile {profile.name}")
        wanted, literal = int(value), str(int(value))
    else:
        wanted, literal = value, json.dumps(value, ensure_ascii=False)
    # The line that sets the value: its name, "=", then a text in quotes or anything else,
    # up to a comment. Like _SECTION it reads a line in one pass, however long the line.
    entry = re.compile(
        r"(?P<indent>\s*)" + re.escape(name)
        + r"""\s*=\s*(?P<old>(?:"(?:[^"\\]|\\.)*"|'[^']*')\s*|[^#]*)(?P<comment>#.*)?""")
    lines = text.splitlines(keepends=True)
    in_values = done = False
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        section = _SECTION.fullmatch(body)
        if section:
            in_values = section.group(1).strip() == "values"
            continue
        found = entry.fullmatch(body) if in_values and not done else None
        if found:
            # A comment at the end of the line stays, with the blanks in front of it.
            comment = found["comment"] or ""
            blanks = found["old"][len(found["old"].rstrip()):]
            tail = blanks + comment if comment else ""
            lines[index] = f"{found['indent']}{name} = {literal}{tail}{line[len(body):]}"
            done = True
    changed = "".join(lines)
    if done:
        # The edit is kept only when the new text is the old profile with this one value
        # changed: a line that merely looks like the value (under another heading, inside
        # a longer text) is never rewritten without a word.
        meant = profile.model_copy(update={"values": {**profile.values, name: wanted}})
        try:
            done = _parse_profile(changed, path).model_dump() == meant.model_dump()
        except ConfigError:
            done = False
    if not done:
        raise RentalkitError(
            f"cannot set {name} in {path.name} automatically: open the file and write it "
            "under [values] by hand")
    return changed


def set_value(path: Path, name: str, value: str) -> Profile:
    """Fill in one constant under [values] of a profile, leaving the rest of the file,
    comments included, as it is."""
    try:
        text = _profile_text(path)
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read the profile {path}: {exc}") from exc
    changed = _with_value(text, path, name, value).encode("utf-8")
    try:
        _write_private(path, changed)
    except OSError as exc:
        raise RentalkitError(
            f"cannot write {path.name} into the exports folder {path.parent}: "
            f"{_why_not(exc)}. The value was not saved. {WRITE_ADVICE}.") from exc
    return load_profile(path)
