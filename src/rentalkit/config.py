"""Settings, paths, guard rails and backend selection."""

from __future__ import annotations

import os
import re
import tomllib
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from .countries import to_alpha3
from .errors import ConfigError
from .models import PRICE_FILE_FIELDS

BackendName = Literal["beds24", "hospitable", "hostex", "smoobu"]
BACKENDS: tuple[str, ...] = ("beds24", "hospitable", "hostex", "smoobu")
DEFAULT_CONFIG_PATH = "~/.config/rentalkit/config.toml"

# Folders that are (or are commonly) synced to a cloud service on macOS.
_CLOUD_HINTS = (
    "Library/Mobile Documents",
    "Library/CloudStorage",
    "iCloud",
    "Dropbox",
    "Google Drive",
    "GoogleDrive",
    "OneDrive",
    "Box Sync",
)

DEFAULT_CONFIG_TOML = """\
backend = "beds24"            # beds24 | hospitable | hostex | smoobu
property_timezone = "UTC"     # IANA name of the property's timezone, e.g. Europe/Paris
currency = "EUR"
docs_dir = "~/RentalDocs"
db_path = "~/.local/share/rentalkit/rentalkit.db"
retention_days = 0            # 0 = never purge automatically
home_country = ""             # the property's country (ISO code, e.g. FR): guests from it
                              # are counted by residence region in statistics exports
exports_dir = "~/.config/rentalkit/exports"   # export profiles (see README, "Export files")
# airbnb_earnings_csv = "~/Downloads/airbnb.csv"  # paid earnings export for the ledger

[assistant]
provider = "off"              # off | local | anthropic  (see README, "Reply assistant")
model = ""                    # local: a model of your server; anthropic: empty = default
base_url = "http://127.0.0.1:11434/v1"   # the local server (Ollama's default address)

[prices]
min_price = 50
max_price = 500
# [prices.columns]            # other header names of a price file (see README, "Prices from CSV")
# price = ["nightly_rate", "price"]

[cleaning]                    # the cleaner's monthly statement (see README, "Cleaning statement")
# The agreed fee of one cleaning. Without it the statement is still checked, against the
# fee charged most often. Take the "#" away from the lines that describe your agreement:
# base = 50                   # for up to included_guests guests
# included_guests = 2         # 0: base plus per_extra_guest for every guest
# per_extra_guest = 10        # added for each guest beyond them
counts = "departing"          # departing | arriving: whose number of guests sets the fee
infants = false               # whether infants count as guests
tolerance = 0                 # a difference up to this amount is not reported
day_first = true              # 03/11/2026 is the 3rd of November; false: the 11th of March
reader = "ocr"                # who reads a picture of a statement: ocr = this machine;
                              # assistant = the model of [assistant], and the picture is
                              # sent to it (see README, "Cleaning statement")
# Or a fee for each size of party, "up to N guests", instead of base:
# [cleaning.by_guests]
# 2 = 50
# 4 = 60

[feed]                        # the stays as a calendar for another program, such as a
                              # thermostat (see README, "Stays calendar")
check_in = "16:00"            # when guests may arrive, at the property
check_out = "10:00"           # when they leave

[beds24]
property_id = 0
room_id = 0
price_slot = "price1"

[hospitable]
property_uuid = ""

[hostex]
property_id = 0
channel = "airbnb"            # the channel whose listing of the property holds the calendar
                              # that is read and written (as Hostex names it: airbnb,
                              # booking.com, vrbo, ...)
listing_id = ""               # only when the property has several listings on that channel

[smoobu]
apartment_id = 0
"""

# The largest party a fee can be agreed for, and the largest a statement can name.
MAX_PARTY = 50


def _to_decimal(value: Any) -> Any:
    # TOML floats would otherwise carry binary noise into Decimal.
    return Decimal(str(value)) if isinstance(value, int | float) else value


def _fee(value: Any) -> Any:
    """An amount of the `[cleaning]` section as TOML gives it: a number, or a number
    written as text. A float goes through its text, as in `_to_decimal`. What is not a
    number is refused here in words; left to `Decimal` it would end the program with a
    stack trace instead of the line that names the key."""
    if value is None or isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError("must be an amount, for example 50 or 47.50")
    try:
        fee = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError("must be an amount, for example 50 or 47.50") from None
    if not fee.is_finite():
        raise ValueError("must be an amount, for example 50 or 47.50")
    return fee


class PriceGuards(BaseModel):
    min_price: Decimal = Decimal("50")
    max_price: Decimal = Decimal("500")
    # [prices.columns]: other header names of a price file, for each field one name or a
    # list of names. The first one a file has is read, before the built-in names.
    columns: dict[str, list[str]] = Field(default_factory=dict)

    _dec = field_validator("min_price", "max_price", mode="before")(_to_decimal)

    @field_validator("columns", mode="before")
    @classmethod
    def _columns(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            raise ValueError("must be a table: field = \"header name\" or a list of names")
        unknown = sorted(str(key) for key in value if key not in PRICE_FILE_FIELDS)
        if unknown:
            raise ValueError(
                f"unknown field(s) {', '.join(unknown)}; a price file has the fields "
                f"{', '.join(PRICE_FILE_FIELDS)}")
        found: dict[str, list[str]] = {}
        for field, names in value.items():
            names = [names] if isinstance(names, str) else names
            if (not isinstance(names, list) or not names
                    or not all(isinstance(name, str) and name.strip() for name in names)):
                raise ValueError(f"{field} must be a header name or a list of header names")
            found[field] = [name.strip() for name in names]
        return found

    @model_validator(mode="after")
    def _ordered(self) -> PriceGuards:
        if self.min_price <= 0 or self.max_price < self.min_price:
            raise ValueError("need 0 < min_price <= max_price")
        return self


class Beds24Config(BaseModel):
    property_id: int = 0
    room_id: int = 0
    price_slot: str = "price1"
    base_url: str = "https://api.beds24.com/v2"

    @field_validator("price_slot")
    @classmethod
    def _slot(cls, value: str) -> str:
        if not re.fullmatch(r"price([1-9]|1[0-6])", value):
            raise ValueError("price_slot must be price1 .. price16")
        return value


class HospitableConfig(BaseModel):
    property_uuid: str = ""
    base_url: str = "https://public.api.hospitable.com/v2"


class HostexConfig(BaseModel):
    property_id: int = 0
    # Hostex keeps a calendar for each listing of a property on a channel, not for the
    # property: this names the one that is read and written.
    channel: str = "airbnb"
    listing_id: str = ""  # only when the property has several listings on that channel
    base_url: str = "https://api.hostex.io/v3"

    @field_validator("channel")
    @classmethod
    def _channel(cls, value: str) -> str:
        value = value.strip().lower()
        if not value:
            raise ValueError("channel must name a channel, for example airbnb")
        return value


class SmoobuConfig(BaseModel):
    apartment_id: int = 0
    base_url: str = "https://login.smoobu.com"


class AssistantConfig(BaseModel):
    """Reply suggestions from a language model. Off unless a provider is chosen.

    A suggestion is only ever a draft in the reply box: nothing in rentalkit sends a
    message without the owner pressing send.
    """

    model_config = ConfigDict(validate_default=True, extra="forbid")

    # "local": an OpenAI-compatible server on this machine or network (Ollama, LM Studio,
    # llama.cpp). Nothing leaves it. "anthropic": the Claude API; the conversation, the
    # house information and the past answers used as examples are sent to Anthropic.
    # Guest documents and the guest register are never sent to either. A picture of a
    # cleaner's statement is, when `reader = "assistant"` is written under [cleaning].
    provider: Literal["off", "local", "anthropic"] = "off"
    model: str = ""  # empty = the provider's default
    base_url: str = "http://127.0.0.1:11434/v1"  # the local server
    # Facts about the property the model may use (check-in time, parking, house rules).
    house_info: Path = Path("~/.config/rentalkit/house_info.md")
    language: str = ""  # reply language; empty = the language the guest wrote in
    effort: Literal["low", "medium", "high"] = "low"  # Claude only: how hard it thinks
    examples: int = Field(default=4, ge=0, le=10)  # past answers shown to the model
    timeout_seconds: int = Field(default=120, ge=5, le=600)
    # Model of the local server that turns text into vectors, for the knowledge base
    # (for example "bge-m3"). Empty = keyword search only.
    embeddings_model: str = ""

    @field_validator("house_info")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        return Path(value).expanduser()

    @field_validator("base_url")
    @classmethod
    def _url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http:// or https://")
        return value


class FeedConfig(BaseModel):
    """The calendar of the stays for another program (see services.feed): the hours a
    stay begins and ends on its first and last day, at the property."""

    check_in: time = time(16, 0)
    check_out: time = time(10, 0)

    @field_validator("check_in", "check_out", mode="before")
    @classmethod
    def _hour(cls, value: Any) -> Any:
        if isinstance(value, time):
            return value
        if not isinstance(value, str) or not re.fullmatch(r"\d{1,2}:\d{2}", value.strip()):
            raise ValueError("must be an hour, for example \"16:00\"")
        hours, minutes = (int(part) for part in value.strip().split(":"))
        if hours > 23 or minutes > 59:
            raise ValueError("must be an hour, for example \"16:00\"")
        return time(hours, minutes)


class CleaningConfig(BaseModel):
    """What was agreed with the cleaner, and how the monthly statement is read.

    Every key is optional. Without `base` and without `by_guests` no rule is set: a
    statement is then compared with the fee charged most often, not with an agreed one.
    """

    model_config = ConfigDict(validate_default=True, extra="forbid")

    base: Decimal | None = Field(default=None, ge=0)  # one cleaning, up to included_guests
    # 0 is the form "a fixed part plus an amount for every guest".
    included_guests: int = Field(default=2, ge=0, le=MAX_PARTY)
    per_extra_guest: Decimal = Field(default=Decimal("0"), ge=0)  # for each guest beyond them
    # Tiers "up to N guests": {2: 50, 4: 60}. They win over `base`.
    by_guests: dict[int, Decimal] = Field(default_factory=dict)
    # Whose number sets the fee: the guests who left, or the next to arrive.
    counts: Literal["departing", "arriving"] = "departing"
    infants: bool = False  # whether infants count as guests
    tolerance: Decimal = Field(default=Decimal("0"), ge=0)  # a difference up to this: not reported
    day_first: bool = True  # 03/11/2026 is the 3rd of November; False: the 11th of March
    # Who reads a picture of a statement. "ocr": the text recogniser of this machine.
    # "assistant": the model of the [assistant] section, and the picture is sent to it:
    # to the local model server, or to Anthropic. Only when this line is written.
    reader: Literal["ocr", "assistant"] = "ocr"

    _dec = field_validator("base", "per_extra_guest", "tolerance", mode="before")(_fee)

    @field_validator("by_guests", mode="before")
    @classmethod
    def _tiers(cls, value: Any) -> Any:
        """The table as TOML gives it: a key is a text there, also when it is written as
        a number."""
        if not isinstance(value, dict):
            raise ValueError("must be a table: a number of guests = the fee up to that number")
        tiers: dict[int, Decimal] = {}
        for key, amount in value.items():
            text = str(key).strip()
            if isinstance(key, bool) or not re.fullmatch(r"[0-9]{1,3}", text) \
                    or not 1 <= int(text) <= MAX_PARTY:
                raise ValueError(f"{key!r} is not a number of guests: use a whole number "
                                 f"from 1 to {MAX_PARTY}")
            if int(text) in tiers:
                raise ValueError(f"{int(text)} guests are given twice")
            try:
                fee = _fee(amount)
            except ValueError:
                fee = None
            if fee is None:
                raise ValueError(f"the fee for {int(text)} guests must be an amount, for "
                                 "example 50 or 47.50")
            if fee < 0:
                raise ValueError(f"the fee for {int(text)} guests is negative")
            tiers[int(text)] = fee
        return tiers

    @property
    def has_rule(self) -> bool:
        """Whether a fee was agreed at all."""
        return self.base is not None or bool(self.by_guests)

    def fee(self, guests: int) -> Decimal | None:
        """The agreed fee of one cleaning for this many guests.

        None when no rule is set, and for a booking that gives no number of guests:
        nothing can be expected of either.
        """
        return self.by_rule(guests) if guests >= 1 else None

    def by_rule(self, guests: int) -> Decimal | None:
        """What the rule itself gives for a number of guests, 0 included: with a fixed
        part and an amount for every guest, the fee "for 0 guests" is the fixed part
        alone. That is how an amount on a statement is recognised as the fee for another
        number than the booking's. None when no rule is set."""
        if self.by_guests:
            for number in sorted(self.by_guests):
                if number >= guests:
                    return self.by_guests[number]
            largest = max(self.by_guests)
            return self.by_guests[largest] + self.per_extra_guest * (guests - largest)
        if self.base is None:
            return None
        return self.base + self.per_extra_guest * max(guests - self.included_guests, 0)


class Config(BaseModel):
    # Defaults go through the validators too, so "~" is expanded even when a path is
    # not in the config file.
    model_config = ConfigDict(validate_default=True)

    backend: BackendName = "beds24"
    property_timezone: str = "UTC"
    currency: str = "EUR"
    docs_dir: Path = Path("~/RentalDocs")
    db_path: Path = Path("~/.local/share/rentalkit/rentalkit.db")
    templates_dir: Path = Path("~/.config/rentalkit/templates")
    exports_dir: Path = Path("~/.config/rentalkit/exports")
    airbnb_earnings_csv: Path | None = None
    # Folder for an optional recogniser model for passports and ID cards.
    ocr_data_dir: Path = Path("~/.local/share/rentalkit/tessdata")
    ocr_language: str = "eng"
    home_country: str = ""  # ISO 3166-1 alpha-3 of the property's country
    retention_days: int = Field(default=0, ge=0)
    assistant: AssistantConfig = Field(default_factory=AssistantConfig)
    prices: PriceGuards = Field(default_factory=PriceGuards)
    cleaning: CleaningConfig = Field(default_factory=CleaningConfig)
    feed: FeedConfig = Field(default_factory=FeedConfig)
    beds24: Beds24Config = Field(default_factory=Beds24Config)
    hospitable: HospitableConfig = Field(default_factory=HospitableConfig)
    hostex: HostexConfig = Field(default_factory=HostexConfig)
    smoobu: SmoobuConfig = Field(default_factory=SmoobuConfig)

    @field_validator("docs_dir", "db_path", "templates_dir", "exports_dir", "ocr_data_dir",
                     "airbnb_earnings_csv")
    @classmethod
    def _expand(cls, value: Path | None) -> Path | None:
        return value.expanduser() if value is not None else None

    @field_validator("home_country")
    @classmethod
    def _home(cls, value: str) -> str:
        try:
            return to_alpha3(value)
        except ValueError as exc:
            raise ValueError(f"{exc}; use an ISO country code such as FR or FRA") from exc

    @field_validator("property_timezone")
    @classmethod
    def _tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.property_timezone)

    def today(self) -> date:
        """Today at the property. Never the machine's local date."""
        return datetime.now(self.tz).date()

    def docs_dir_warnings(self) -> list[str]:
        text = str(self.docs_dir.resolve() if self.docs_dir.exists() else self.docs_dir)
        hits = [hint for hint in _CLOUD_HINTS if hint.lower() in text.lower()]
        if hits:
            return [
                f"docs_dir ({self.docs_dir}) looks like a cloud-synced folder ({hits[0]}). "
                "Guest ID documents should stay on local disk only."
            ]
        return []


def config_path() -> Path:
    return Path(os.environ.get("RENTALKIT_CONFIG") or DEFAULT_CONFIG_PATH).expanduser()


def load_config(path: Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        return Config()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        raise ConfigError(f"invalid config {path}: {problems}") from exc


def write_default_config(path: Path | None = None) -> Path:
    path = path or config_path()
    if path.exists():
        raise ConfigError(f"{path} already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DEFAULT_CONFIG_TOML, encoding="utf-8")
    return path
