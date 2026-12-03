"""Settings, paths, guard rails and backend selection."""

from __future__ import annotations

import os
import re
import tomllib
from datetime import date, datetime
from decimal import Decimal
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

BackendName = Literal["beds24", "hospitable", "smoobu"]
BACKENDS: tuple[str, ...] = ("beds24", "hospitable", "smoobu")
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
backend = "beds24"            # beds24 | hospitable | smoobu
property_timezone = "UTC"     # IANA name of the property's timezone, e.g. Europe/Paris
currency = "EUR"
docs_dir = "~/RentalDocs"
db_path = "~/.local/share/rentalkit/rentalkit.db"
retention_days = 0            # 0 = never purge automatically
home_country = ""             # the property's country (ISO code, e.g. FR): guests from it
                              # are counted by residence region in statistics exports
exports_dir = "~/.config/rentalkit/exports"   # export profiles (see README, "Export files")

[assistant]
provider = "off"              # off | local | anthropic  (see README, "Reply assistant")
model = ""                    # local: a model of your server; anthropic: empty = default
base_url = "http://127.0.0.1:11434/v1"   # the local server (Ollama's default address)

[prices]
min_price = 50
max_price = 500

[beds24]
property_id = 0
room_id = 0
price_slot = "price1"

[hospitable]
property_uuid = ""

[smoobu]
apartment_id = 0
"""


def _to_decimal(value: Any) -> Any:
    # TOML floats would otherwise carry binary noise into Decimal.
    return Decimal(str(value)) if isinstance(value, int | float) else value


class PriceGuards(BaseModel):
    min_price: Decimal = Decimal("50")
    max_price: Decimal = Decimal("500")

    _dec = field_validator("min_price", "max_price", mode="before")(_to_decimal)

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
    # Guest documents and the guest register are never sent to either.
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
    # Folder for an optional recogniser model for passports and ID cards.
    ocr_data_dir: Path = Path("~/.local/share/rentalkit/tessdata")
    ocr_language: str = "eng"
    home_country: str = ""  # ISO 3166-1 alpha-3 of the property's country
    retention_days: int = Field(default=0, ge=0)
    assistant: AssistantConfig = Field(default_factory=AssistantConfig)
    prices: PriceGuards = Field(default_factory=PriceGuards)
    beds24: Beds24Config = Field(default_factory=Beds24Config)
    hospitable: HospitableConfig = Field(default_factory=HospitableConfig)
    smoobu: SmoobuConfig = Field(default_factory=SmoobuConfig)

    @field_validator("docs_dir", "db_path", "templates_dir", "exports_dir", "ocr_data_dir")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        return Path(value).expanduser()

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
