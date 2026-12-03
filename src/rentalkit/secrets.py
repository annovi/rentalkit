"""Credential storage.

On a workstation everything secret lives in the OS keychain. On a headless host (Docker
on a NAS) there is no keychain, so an encrypted file unlocked by an external master key
is used instead. Secrets never go into the config file, the repository or SQLite.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
from typing import Protocol

from cryptography.fernet import Fernet, InvalidToken

from .errors import ConfigError

SERVICE = "rentalkit"

BEDS24_REFRESH = "beds24.refresh_token"
BEDS24_TOKEN = "beds24.token"
HOSPITABLE_PAT = "hospitable.pat"
SMOOBU_KEY = "smoobu.api_key"
SMOOBU_SECRET = "smoobu.api_secret"
HOSTEX_TOKEN = "hostex.access_token"
DOCUMENTS_KEY = "documents.key"
ANTHROPIC_KEY = "anthropic.api_key"


class SecretStore(Protocol):
    def get(self, name: str) -> str | None: ...
    def set(self, name: str, value: str) -> None: ...
    def delete(self, name: str) -> None: ...


class KeyringSecrets:
    """OS keychain through `keyring` (macOS Keychain, Secret Service, ...)."""

    def get(self, name: str) -> str | None:
        import keyring
        from keyring.errors import KeyringError

        try:
            return keyring.get_password(SERVICE, name)
        except KeyringError as exc:
            raise ConfigError(f"cannot read from the OS keychain ({type(exc).__name__})") from exc

    def set(self, name: str, value: str) -> None:
        import keyring
        from keyring.errors import KeyringError

        try:
            keyring.set_password(SERVICE, name, value)
        except KeyringError as exc:
            raise ConfigError(f"cannot write to the OS keychain ({type(exc).__name__})") from exc

    def delete(self, name: str) -> None:
        import keyring
        from keyring.errors import KeyringError

        with contextlib.suppress(KeyringError):
            keyring.delete_password(SERVICE, name)


class MemorySecrets:
    """In-memory store for tests."""

    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self.data: dict[str, str] = dict(initial or {})

    def get(self, name: str) -> str | None:
        return self.data.get(name)

    def set(self, name: str, value: str) -> None:
        self.data[name] = value

    def delete(self, name: str) -> None:
        self.data.pop(name, None)


class FileSecrets:
    """Encrypted secrets file for hosts without an OS keychain (a container on a NAS).

    The file holds a Fernet token; its key is derived with scrypt from a master key that
    is supplied from outside (a Docker secret or an environment variable), so the file
    alone is useless. Anyone with root on the host can still read both.
    """

    def __init__(self, path: Path, master_key: str) -> None:
        if not master_key:
            raise ConfigError("the master key for the secrets file is empty")
        self._path = path
        self._master = master_key.encode()
        self._fernet: Fernet | None = None
        self._salt: bytes | None = None

    def _cipher(self, salt: bytes) -> Fernet:
        if self._fernet is None or self._salt != salt:
            derived = hashlib.scrypt(self._master, salt=salt, n=2**15, r=8, p=1, dklen=32,
                                     maxmem=2**27)
            self._fernet = Fernet(base64.urlsafe_b64encode(derived))
            self._salt = salt
        return self._fernet

    def _load(self) -> tuple[bytes, dict[str, str]]:
        if not self._path.exists():
            return os.urandom(16), {}
        try:
            wrapper = json.loads(self._path.read_text(encoding="utf-8"))
            salt = base64.b64decode(wrapper["salt"])
            plain = self._cipher(salt).decrypt(wrapper["data"].encode())
            return salt, json.loads(plain)
        except InvalidToken as exc:
            raise ConfigError(
                f"cannot decrypt {self._path}: the master key does not match"
            ) from exc
        except (OSError, ValueError, KeyError) as exc:
            raise ConfigError(f"cannot read the secrets file {self._path}") from exc

    def _save(self, salt: bytes, data: dict[str, str]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        token = self._cipher(salt).encrypt(json.dumps(data).encode()).decode()
        wrapper = json.dumps({"salt": base64.b64encode(salt).decode(), "data": token})
        temp = self._path.with_suffix(self._path.suffix + ".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(wrapper)
        os.replace(temp, self._path)

    def get(self, name: str) -> str | None:
        return self._load()[1].get(name)

    def set(self, name: str, value: str) -> None:
        salt, data = self._load()
        data[name] = value
        self._save(salt, data)

    def delete(self, name: str) -> None:
        salt, data = self._load()
        if data.pop(name, None) is not None:
            self._save(salt, data)


def default_secrets() -> SecretStore:
    """OS keychain, unless RENTALKIT_SECRETS_FILE selects the encrypted file store."""
    path = os.environ.get("RENTALKIT_SECRETS_FILE")
    if not path:
        return KeyringSecrets()
    master = os.environ.get("RENTALKIT_MASTER_KEY", "")
    key_file = os.environ.get("RENTALKIT_MASTER_KEY_FILE")
    if not master and key_file:
        try:
            master = Path(key_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError(f"cannot read the master key file {key_file}") from exc
    if not master:
        raise ConfigError(
            "RENTALKIT_SECRETS_FILE is set but no master key was given "
            "(RENTALKIT_MASTER_KEY_FILE or RENTALKIT_MASTER_KEY)"
        )
    return FileSecrets(Path(path).expanduser(), master)
