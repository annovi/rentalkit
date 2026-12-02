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
    retention_days: int = Field(default=0, ge=0)
    prices: PriceGuards = Field(default_factory=PriceGuards)
    beds24: Beds24Config = Field(default_factory=Beds24Config)
    hospitable: HospitableConfig = Field(default_factory=HospitableConfig)
    smoobu: SmoobuConfig = Field(default_factory=SmoobuConfig)

    @field_validator("docs_dir", "db_path", "templates_dir")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        return Path(value).expanduser()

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
