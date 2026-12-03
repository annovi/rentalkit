"""A browser and a command line for the export tests, with the bookings already stored.

Plain functions instead of fixtures: each test file builds its own fixture from them, with
the bookings and the guests it needs. The bookings go straight into the store, so no test
depends on the day it is run. All data here is synthetic.
"""

from __future__ import annotations

import html
import re
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from fastapi.testclient import TestClient
from httpx import Response
from typer.testing import CliRunner, Result

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.models import Guest, Reservation
from rentalkit.secrets import MemorySecrets, SecretStore
from rentalkit.services import guests as guest_service
from rentalkit.services import idscan
from rentalkit.services.documents import Vault
from rentalkit.store import Store
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import FakeBackend

EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples" / "exports"
PASSWORD = "correct horse battery"
# A head count of one day that names no country, as CSV: "origin;persons".
DAILY_COUNT = '''description = "Head count of one day"
records = "origin"
format = "csv"
period = "day"

[[fields]]
name = "origin"
value = "origin"

[[fields]]
name = "persons"
value = "persons"
'''

runner = CliRunner()


def example_files() -> dict[str, bytes]:
    """The shipped example bundle, as file name -> content."""
    return {path.name: path.read_bytes() for path in sorted(EXAMPLES.iterdir())}


def zipped(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


def flat(text: str) -> str:
    """Text as one line, however the page or the terminal broke it."""
    return " ".join(text.split())


def name_country(folder: Path, profile: str, code: str) -> None:
    """Make an installed profile say which country it is written for."""
    path = folder / f"{profile}.toml"
    lines = [line for line in path.read_text().splitlines()
             if not line.startswith("home_country")]
    path.write_text(f'home_country = "{code}"\n' + "\n".join(lines) + "\n")


def fill(config: Config, secrets: SecretStore, reservations: Iterable[Reservation] = (),
         guests: Iterable[tuple[str, Guest]] = (), *, confirmed: bool = True) -> None:
    """Put bookings, and guests as (reservation key, guest) pairs, into the store. A guest
    that is not confirmed is one a document reading proposed and nobody reviewed yet."""
    store = Store(config.db_path)
    try:
        store.upsert_reservations(list(reservations))
        vault = Vault(config.docs_dir, secrets)
        for key, guest in guests:
            guest_service.save_guest(store, vault, key, guest, confirmed=confirmed)
    finally:
        store.close()


@dataclass
class Browser:
    """A logged-in browser: the client, the state behind it and its CSRF token."""

    client: TestClient
    state: WebState
    csrf: str

    @property
    def folder(self) -> Path:
        return self.state.config.exports_dir

    def post(self, path: str, **data: str) -> Response:
        return self.client.post(path, data={"csrf": self.csrf, **data})

    def check(self, profile: str, **period: str) -> Response:
        return self.post("/exports/preview", profile=profile, **period)

    def download(self, profile: str, **period: str) -> Response:
        return self.post("/exports/download", profile=profile, **period)

    def install(self, files: dict[str, bytes], *, replace: bool = False) -> Response:
        """Hand these files over on the Exports page."""
        data = {"csrf": self.csrf, **({"replace": "true"} if replace else {})}
        parts = [("files", (name, content, "application/octet-stream"))
                 for name, content in files.items()]
        return self.client.post("/exports/install", data=data, files=parts)

    def notices(self) -> list[str]:
        """Every notice the Exports page now shows (what the last action answered and the
        page's own warnings), as text, one line each."""
        page = self.client.get("/exports").text
        return [flat(html.unescape(re.sub(r"<[^>]+>", "", text)))
                for text in re.findall(r'<p class="flash [a-z]+(?: spaced)?">(.*?)</p>', page,
                                       re.S)]


def browser(tmp_path: Path, monkeypatch, reservations: Iterable[Reservation] = (),
            guests: Iterable[tuple[str, Guest]] = ()) -> Browser:
    """A logged-in browser over a store that holds these bookings and guests. No export
    profile is installed yet."""
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    fill(config, secrets, reservations, guests)
    state = WebState(config, secrets, FakeBackend())
    client = TestClient(create_app(state), follow_redirects=False,
                        raise_server_exceptions=False)

    def token(page: str) -> str:
        found = re.search(r'name="csrf" value="([^"]+)"', client.get(page).text)
        assert found, f"no CSRF field on {page}"
        return found.group(1)

    login = client.post("/login", data={"csrf": token("/login"), "password": PASSWORD})
    assert login.status_code == 303
    return Browser(client=client, state=state, csrf=token("/"))


def command_line(tmp_path: Path, monkeypatch, reservations: Iterable[Reservation] = (),
                 guests: Iterable[tuple[str, Guest]] = ()) -> Path:
    """The command line with its configuration in `tmp_path`, run from the empty folder
    `tmp_path / "work"` so that an export file never lands in the checkout. Returns
    `tmp_path`: the profiles go into its "exports" folder."""
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\nexports_dir = "{tmp_path}/exports"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "200")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    backend = FakeBackend()
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    fill(load_config(), secrets, reservations, guests)
    return tmp_path


def run(*args: str) -> Result:
    """One command, as typed after `rentalkit`."""
    return runner.invoke(cli.app, list(args))
