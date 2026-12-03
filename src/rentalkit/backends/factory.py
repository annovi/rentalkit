"""Build the configured backend. The only place that names the adapter modules."""

from __future__ import annotations

from ..config import BACKENDS, Config
from ..errors import ConfigError
from ..secrets import SecretStore
from .base import RentalBackend


def build_backend(config: Config, secrets: SecretStore, name: str | None = None) -> RentalBackend:
    name = name or config.backend
    if name == "beds24":
        from .beds24 import Beds24Backend

        return Beds24Backend(config.beds24, currency=config.currency, secrets=secrets)
    if name == "hospitable":
        from .hospitable import HospitableBackend

        return HospitableBackend(config.hospitable, currency=config.currency, secrets=secrets,
                                 today=config.today)
    if name == "hostex":
        from .hostex import HostexBackend

        return HostexBackend(config.hostex, currency=config.currency, secrets=secrets,
                             today=config.today)
    if name == "smoobu":
        from .smoobu import SmoobuBackend

        return SmoobuBackend(config.smoobu, currency=config.currency, secrets=secrets)
    raise ConfigError(f"unknown backend {name!r}; choose one of {', '.join(BACKENDS)}")
