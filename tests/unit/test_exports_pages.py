"""The Exports page, its check page and the export commands, as the owner meets them.

One form per profile, the month a monthly file is usually made for, what to do with the
file once it is written, and plain sentences when a profile cannot be used. All data here
is synthetic.
"""

from __future__ import annotations

import html
import io
import json
import re
import shutil
import struct
import zipfile
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.config import DEFAULT_CONFIG_TOML, Config, load_config
from rentalkit.secrets import MemorySecrets
from rentalkit.services import exports, idscan
from rentalkit.services import guests as guest_service
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import FakeBackend, make_reservation

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "docs" / "examples" / "exports"
PASSWORD = "correct horse battery"
GENERIC = ("Your browser saved the file, usually in Downloads. Upload it on the site of the "
           "office that asked for it: rentalkit sends nothing.")
MISSING_TOWNS = ("code table towns-example.csv is missing: install the bundle again, or copy "
                 "the file next to the profile")
NEVER = "No file was written from this profile on this machine yet."
NEEDED = "the booking is from FRA, so the residence region is needed"
# Text a profile could carry to see whether a page or a terminal would act on it.
HOSTILE = ('Upload it at https://office.example/upload <script>alert("x")</script>\n'
           '<a href="https://elsewhere.example">here</a> & keep the receipt.')
# A head count of one day, without instructions and without boxes to tick.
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


def last_month_arrival(config: Config):
    """The 10th of the last complete month at the property."""
    last = exports.last_complete_month(config.today())
    return exports.month_window(last)[0] + timedelta(days=9)


@pytest.fixture
def web(tmp_path, monkeypatch):
    """A logged-out browser, and one booking of three that arrived last month."""
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = FakeBackend()
    arrival = last_month_arrival(config)
    backend.reservations = [
        make_reservation("1", "HMSYNTH001", arrival=arrival, departure=arrival + timedelta(days=4),
                         adults=2, children=1)
    ]
    state = WebState(config, secrets, backend)
    client = TestClient(create_app(state), follow_redirects=False)
    return client, state, backend, arrival


@pytest.fixture
def env(tmp_path, monkeypatch):
    """The command line with a config in a temp folder, run from an empty folder so that
    an export file never lands in the checkout."""
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "beds24"\ndocs_dir = "{tmp_path}/docs"\ndb_path = "{tmp_path}/db/r.db"\n'
        f'templates_dir = "{tmp_path}/templates"\nexports_dir = "{tmp_path}/exports"\n'
    )
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "200")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    backend = FakeBackend()
    arrival = last_month_arrival(load_config())
    backend.reservations = [
        make_reservation("1", "HMSYNTH001", arrival=arrival, departure=arrival + timedelta(days=4),
                         adults=2, children=1)
    ]
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: secrets)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    return backend, tmp_path, arrival


def token(client: TestClient, page: str = "/login") -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', client.get(page).text)
    assert match, f"no CSRF field on {page}"
    return match.group(1)


def synced(web):
    """Logged in, the booking fetched, the example profiles and a daily count installed."""
    client, state, backend, arrival = web
    response = client.post("/login", data={"csrf": token(client), "password": PASSWORD})
    assert response.status_code == 303
    csrf = token(client, "/")
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    install(state.config.exports_dir)
    return client, state, arrival, csrf


def install(folder: Path) -> None:
    shutil.copytree(EXAMPLES, folder, dirs_exist_ok=True)
    (folder / "daily-count.toml").write_text(DAILY_COUNT)


def name_country(folder: Path, profile: str, code: str) -> None:
    """Make a profile say which country it is written for."""
    path = folder / f"{profile}.toml"
    lines = [line for line in path.read_text().splitlines()
             if not line.startswith("home_country")]
    path.write_text(f'home_country = "{code}"\n' + "\n".join(lines) + "\n")


def give_instructions(folder: Path, text: str) -> None:
    """Replace the instructions of the statistics example."""
    path = folder / "statistics-example.toml"
    body = path.read_text()
    start = body.index('instructions = """')
    end = body.index('"""', start + len('instructions = """')) + 3
    path.write_text(body[:start] + f"instructions = {json.dumps(text)}" + body[end:])
    assert exports.load_profile(path).instructions == text


def panel(page: str, name: str) -> str:
    """The part of the Exports page that belongs to one profile."""
    for part in page.split('<div class="panel">'):
        if f"<h2>{name}</h2>" in part:
            return part
    raise AssertionError(f"the page has no panel for {name}")


def forms(page: str) -> list[str]:
    return re.findall(r"<form\b.*?</form>", page, re.S)


def hidden(form: str) -> dict[str, str]:
    return dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form))


def flat(text: str) -> str:
    """Text as one line, however the page or the terminal broke it."""
    return " ".join(text.split())


def check(client: TestClient, csrf: str, profile: str, **period: str):
    return client.post("/exports/preview", data={"csrf": csrf, "profile": profile, **period})


def run(*args: str):
    return runner.invoke(cli.app, list(args))


# ------------------------------------------------------------------ the Exports page


def test_each_profile_has_its_own_form_with_only_what_it_takes(web) -> None:
    client, state, _, _ = synced(web)
    today = state.config.today()
    last = exports.last_complete_month(today)
    page = client.get("/exports").text

    monthly = panel(page, "statistics-example")
    assert monthly.count("<form") == 1 and 'action="/exports/preview"' in monthly
    field = re.search(r'<input id="month-statistics-example"[^>]*>', monthly).group(0)
    assert 'type="month"' in field and 'name="month"' in field and "required" in field
    assert f'value="{last}"' in field, "filled in with the last complete month"
    assert 'placeholder="YYYY-MM"' in field
    pattern = re.search(r'pattern="([^"]+)"', field).group(1)
    assert re.fullmatch(pattern, last) and re.fullmatch(pattern, "2027-12")
    assert not any(re.fullmatch(pattern, typed) for typed in ("11/2026", "2026-13", "2026-1"))
    assert "Arrivals of the month (YYYY-MM)" in monthly and 'name="day"' not in monthly
    assert (f"The month is filled in with the last complete month (today at the property is "
            f"{today}). You can type another month, as YYYY-MM.") in flat(monthly)
    assert "correction (replace what was sent before)" in monthly
    assert "the party is a group" not in monthly, "a head count has no family and no group"

    daily = panel(page, "register-example")
    assert daily.count("<form") == 1
    field = re.search(r'<input id="day-register-example"[^>]*>', daily).group(0)
    assert 'type="date"' in field and 'name="day"' in field and f'value="{today}"' in field
    assert 'name="month"' not in daily
    assert f"The day is filled in with today at the property ({today})." in daily
    assert "the party is a group, not a family" in daily
    assert "correction" not in daily, "this profile describes no replacement records"

    plain = panel(page, "daily-count")
    assert 'name="day"' in plain and 'name="month"' not in plain
    assert 'type="checkbox"' not in plain, "nothing to tick for this profile"
    assert page.count('action="/exports/preview"') == 3, "one form per profile"


def test_an_empty_month_offers_the_month_before_in_one_click(web) -> None:
    client, state, arrival, csrf = synced(web)
    today = state.config.today()
    this_month, last = f"{today:%Y-%m}", f"{arrival:%Y-%m}"

    empty = check(client, csrf, "statistics-example", month=this_month)
    assert empty.status_code == 200
    assert f"Nothing to export for {this_month}." in empty.text
    assert f"No confirmed reservation arrives in {this_month}." in empty.text
    offer = next(form for form in forms(empty.text) if "Check the month before" in form)
    assert f">Check the month before, {last}</button>" in offer
    assert 'method="post"' in offer and 'action="/exports/preview"' in offer
    fields = hidden(offer)
    assert {name: value for name, value in fields.items() if name != "csrf"} == {
        "profile": "statistics-example", "month": last}
    before = client.post("/exports/preview", data=fields)
    assert before.status_code == 200, "the form works as it is"
    assert "1 record(s) for 1 reservation(s): HMSYNTH001" in before.text
    assert f"Download arrivals_{last}.json" in before.text
    assert "Check the month before" not in before.text

    correction = check(client, csrf, "statistics-example", month=this_month, replace="true")
    offer = next(form for form in forms(correction.text) if "Check the month before" in form)
    assert hidden(offer)["replace"] == "true", "what was ticked is carried along"

    not_ready = check(client, csrf, "register-example", month=last)
    assert "1 reservation(s) are not ready and would be left out" in not_ready.text
    assert f"Nothing to export for {last}." in not_ready.text
    offer = next(form for form in forms(not_ready.text) if "Check the month before" in form)
    assert hidden(offer)["month"] == exports.month_before(last)
    assert "No confirmed reservation arrives" not in not_ready.text, "one does, and is not ready"

    one_day = check(client, csrf, "register-example", day=str(today))
    assert f"Nothing to export for {today}." in one_day.text
    assert "Check the month before" not in one_day.text, "a day was asked for, not a month"
    first = check(client, csrf, "statistics-example", month="0001-01")
    assert first.status_code == 200 and "Nothing to export for 0001-01." in first.text
    assert "Check the month before" not in first.text, "there is no month before that one"


def test_instructions_are_shown_as_plain_text_and_never_as_links(web) -> None:
    client, state, arrival, csrf = synced(web)
    last = f"{arrival:%Y-%m}"
    page = client.get("/exports").text
    shown = panel(page, "statistics-example")
    assert "What to do with the file, as this profile says:" in shown
    assert "This is an example: no office accepts this file.\nA real profile says here" in shown
    for name in ("register-example", "daily-count"):
        assert "What to do with the file" not in panel(page, name), "it gives no instructions"

    give_instructions(state.config.exports_dir, HOSTILE)
    page = client.get("/exports").text
    shown = panel(page, "statistics-example")
    assert '<p class="note">' in shown and HOSTILE in html.unescape(shown), \
        "every character is there, line break included"
    assert "&lt;script&gt;" in shown and "&lt;a href=" in shown and "&amp; keep" in shown
    preview = check(client, csrf, "statistics-example", month=last)
    assert "After the download, as this profile says:" in preview.text
    assert HOSTILE in html.unescape(preview.text) and GENERIC not in preview.text
    for text in (page, preview.text):
        assert "<script" not in text and "elsewhere.example\">" not in text
        assert 'href="http' not in text, "an address in the instructions is text, not a link"

    plain = check(client, csrf, "daily-count", day=str(arrival))
    assert plain.status_code == 200 and "Download daily-count_" in plain.text
    assert "After the download:" in plain.text and GENERIC in plain.text
    assert "as this profile says" not in plain.text


def test_the_page_says_when_a_file_was_last_written(web) -> None:
    client, state, arrival, csrf = synced(web)
    last = f"{arrival:%Y-%m}"
    assert client.get("/exports").text.count(NEVER) == 3
    assert check(client, csrf, "statistics-example", month=last).status_code == 200
    assert client.get("/exports").text.count(NEVER) == 3, "a check writes nothing"

    download = client.post("/exports/download", data={
        "csrf": csrf, "profile": "statistics-example", "month": last})
    assert download.status_code == 200
    page = client.get("/exports").text
    assert f"Last written: {last}, on {state.config.today()}, 1 record." in panel(
        page, "statistics-example")
    assert NEVER in panel(page, "register-example") and page.count(NEVER) == 2


def test_a_period_with_nobody_registered_says_that_a_head_count_is_enough(web) -> None:
    client, state, arrival, csrf = synced(web)
    last = f"{arrival:%Y-%m}"

    counts = flat(check(client, csrf, "statistics-example", month=last).text)
    assert f"No guest is registered for any arrival of {last}." in counts
    assert (f'A head count is enough for a statistics file: <a href="/guests?month={last}">'
            "Guests</a> &gt; the reservation &gt; Add a guest &gt; the nationality and how "
            "many.") in counts
    assert f"Download arrivals_{last}.json" in counts, "the booking's country still stands in"

    register = flat(check(client, csrf, "register-example", day=str(arrival)).text)
    assert f"No guest is registered for any arrival of {arrival}." in register
    assert (f'This file needs every guest with their own data: <a href="/guests?month={last}">'
            "Guests</a> &gt; the reservation. A head count is enough only for a statistics "
            "file.") in register

    added = client.post("/guests/HMSYNTH001/add", data={
        "csrf": csrf, "nationality": "FRA", "count": "3"})
    assert added.status_code == 303
    counted = check(client, csrf, "statistics-example", month=last).text
    assert "No guest is registered" not in counted
    assert "1 record(s) for 1 reservation(s): HMSYNTH001" in counted
    nothing = check(client, csrf, "statistics-example", month=f"{state.config.today():%Y-%m}")
    assert "No guest is registered" not in nothing.text, "nothing arrives: nobody to register"


def test_a_missing_code_table_is_named_and_nothing_is_looked_at(web, monkeypatch) -> None:
    client, state, arrival, csrf = synced(web)
    (state.config.exports_dir / "towns-example.csv").unlink()
    page = client.get("/exports")
    assert page.status_code == 200
    register = panel(page.text, "register-example")
    assert f"Not ready: {MISSING_TOWNS}." in register
    assert "<form" not in register, "nothing to check until the table is back"
    assert 'action="/exports/preview"' in panel(page.text, "statistics-example")

    def looked(*args, **kwargs):
        raise AssertionError("a reservation was looked at")

    monkeypatch.setattr(guest_service, "stays", looked)
    for action in ("/exports/preview", "/exports/download"):
        refused = client.post(action, data={
            "csrf": csrf, "profile": "register-example", "day": str(arrival)})
        assert refused.status_code == 400, action
        assert f"profile register-example: {MISSING_TOWNS}" in refused.text
        assert "Traceback" not in refused.text
        assert '<a href="/exports">Back to Exports</a>' in refused.text


def test_a_problem_leads_back_to_the_page_it_came_from(web) -> None:
    client, _, _, csrf = synced(web)
    typed = check(client, csrf, "statistics-example", month="11/2026")
    assert typed.status_code == 400 and "is not a month written as YYYY-MM" in typed.text
    assert '<a href="/exports">Back to Exports</a> · <a href="/">Back to the overview</a>' in \
        typed.text
    guests = client.get("/guests?month=2027-13")
    assert guests.status_code == 400
    assert '<a href="/guests">Back to Guests</a> · <a href="/">Back to the overview</a>' in \
        guests.text
    elsewhere = client.get("/messages/NO-SUCH-BOOKING")
    assert elsewhere.status_code == 400 and "Back to the overview" in elsewhere.text
    assert "Back to Exports" not in elsewhere.text and "Back to Guests" not in elsewhere.text


def test_a_stray_or_broken_file_does_not_break_the_page(web) -> None:
    client, state, _, _ = synced(web)
    folder = state.config.exports_dir
    (folder / "broken.toml").write_text('records = "nonsense"\n')
    (folder / "._statistics-example.toml").write_bytes(b"\x00\x05\x16\x07junk")
    page = client.get("/exports")
    assert page.status_code == 200
    for name in ("statistics-example", "register-example", "daily-count"):
        assert f"<h2>{name}</h2>" in page.text
    assert page.text.count('<p class="flash error">') == 1
    assert "invalid export profile" in page.text and "broken.toml" in page.text
    assert "._statistics-example" not in page.text, "a dot file is skipped without a word"

    for path in folder.glob("*-*.toml"):
        path.unlink()
    only = client.get("/exports")
    assert only.status_code == 200 and "<h2>broken</h2>" not in only.text
    assert only.text.count('<p class="flash error">') == 1
    assert "No export profile is installed yet" not in only.text, "one is there, and broken"
    assert 'action="/exports/install"' in only.text


def test_the_guest_pages_take_the_country_from_the_profiles(web) -> None:
    client, state, backend, arrival = web
    backend.reservations.append(
        make_reservation("2", "HMSYNTH002", arrival=arrival, departure=arrival + timedelta(days=2),
                         adults=2, country="FR", name="Bea Example"))
    client, state, arrival, _ = synced(web)
    folder = state.config.exports_dir
    listing_url = f"/guests?month={arrival:%Y-%m}"

    listing = client.get(listing_url).text
    assert NEEDED not in listing and "FRA ×2" in listing, "no profile names a country"
    assert "Residence region</label>" in client.get("/guests/HMSYNTH002").text

    name_country(folder, "statistics-example", "fr")
    listing = client.get(listing_url).text
    assert NEEDED in listing and "FRA ×2" not in listing, \
        "the list asks for what the export will need"
    assert "and for guests from FRA their residence region" in listing
    page = client.get("/guests/HMSYNTH002").text
    assert "Residence region (FRA only)</label>" in page
    assert "(and the residence region for guests from FRA)" in page

    name_country(folder, "register-example", "de")
    listing = client.get(listing_url).text
    assert NEEDED not in listing and "their residence region" not in listing, \
        "the profiles disagree, so nobody decides"
    assert "Residence region</label>" in client.get("/guests/HMSYNTH002").text

    state.config = state.config.model_copy(update={"home_country": "DEU"})
    listing = client.get(listing_url).text
    assert "the booking is from DEU, so the residence region is needed" in listing, \
        "a country in the configuration wins"
    (folder / "register-example.toml").unlink()
    assert "Residence region (DEU only)</label>" in client.get("/guests/HMSYNTH002").text


def damaged_zip() -> bytes:
    """A zip file whose one member cannot be unpacked."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("bundle/exports/codes.csv", b"code,name\n" + b"A1,Example\n" * 5000)
    data = bytearray(buffer.getvalue())
    name_length, extra_length = struct.unpack("<HH", data[26:30])
    start = 30 + name_length + extra_length
    data[start:start + 4] = b"\xff\xff\xff\xff"
    return bytes(data)


def test_a_profile_that_reaches_outside_is_refused_at_upload(web) -> None:
    client, state, _, _ = web
    response = client.post("/login", data={"csrf": token(client), "password": PASSWORD})
    assert response.status_code == 303
    csrf = token(client, "/")
    good = (EXAMPLES / "statistics-example.toml").read_text()
    table = ("files", ("origins-example.csv", (EXAMPLES / "origins-example.csv").read_bytes(),
                       "text/csv"))
    for old, new, why in (
        ('"arrivals_{period}.json"', '"../../arrivals_{period}.json"', "a file name, not a path"),
        ('"arrivals_{period}.json"', '"{period.__class__}.json"',
         "a placeholder is a plain name in braces"),
        ('format = "json"', 'format = "json"\nencoding = "hex"', "unknown text encoding"),
        ('keys = ["{code}"]', 'keys = ["{code.__class__}"]',
         "a placeholder is a plain name in braces"),
        ('instructions = """', 'instructions = """\\u001b[31m', "plain text only"),
        ('instructions = """', 'instructions = """' + "x" * 2001, "at most 2000 characters"),
    ):
        assert old in good
        refused = client.post("/exports/install", data={"csrf": csrf}, files=[
            ("files", ("statistics-example.toml", good.replace(old, new).encode(),
                       "text/plain")), table])
        assert refused.status_code == 400, new
        assert "invalid export profile statistics-example.toml" in refused.text
        assert why in refused.text and "Traceback" not in refused.text
    broken = client.post("/exports/install", data={"csrf": csrf}, files=[
        ("files", ("bundle.zip", damaged_zip(), "application/zip"))])
    assert broken.status_code == 400 and "cannot read the zip file bundle.zip" in broken.text
    assert not state.config.exports_dir.exists(), "nothing was installed"

    accepted = client.post("/exports/install", data={"csrf": csrf}, files=[
        ("files", ("statistics-example.toml", good.encode(), "text/plain")), table])
    assert accepted.status_code == 303
    assert "<h2>statistics-example</h2>" in client.get("/exports").text


def test_the_pages_keep_to_the_content_security_policy(web) -> None:
    client, state, arrival, csrf = synced(web)
    folder = state.config.exports_dir
    give_instructions(folder, HOSTILE)
    needs = folder / "needs-a-code.toml"
    needs.write_text((folder / "statistics-example.toml").read_text().replace(
        'property_code = "EXAMPLE-0001"', 'property_code = ""'))
    (folder / "towns-example.csv").unlink()
    last, this_month = f"{arrival:%Y-%m}", f"{state.config.today():%Y-%m}"
    pages = [
        client.get("/exports"),
        check(client, csrf, "statistics-example", month=last),
        check(client, csrf, "statistics-example", month=this_month),
        check(client, csrf, "daily-count", day=str(arrival)),
        check(client, csrf, "register-example", day=str(arrival)),
        check(client, csrf, "statistics-example", month="11/2026"),
    ]
    assert [page.status_code for page in pages] == [200, 200, 200, 200, 400, 400]
    assert "needs your own <strong>property_code</strong>" in pages[0].text
    for page in pages:
        text = page.text
        assert "<script" not in text.lower() and "javascript:" not in text.lower()
        assert not re.search(r"\sstyle\s*=", text), "no inline style"
        assert not re.search(r"\son[a-z]+\s*=", text), "no inline handler"
        posts = [form for form in forms(text) if 'method="post"' in form.split(">", 1)[0]]
        assert posts and all('<input type="hidden" name="csrf" value="' in form
                             for form in posts), "every POST form carries the csrf field"
        assert "default-src 'none'" in page.headers["content-security-policy"]
    assert client.post("/exports/preview", data={
        "profile": "statistics-example", "month": last}).status_code == 403, "CSRF"


# ------------------------------------------------------------------ the command line


def test_export_list_survives_a_stray_or_broken_file(env) -> None:
    _, tmp_path, _ = env
    folder = tmp_path / "exports"
    folder.mkdir()
    (folder / "broken.toml").write_text('records = "nonsense"\n')
    (folder / "._broken.toml").write_bytes(b"\x00\x05\x16\x07junk")
    only = run("export", "list")
    assert only.exit_code == 0, only.output
    text = flat(only.output)
    assert "No usable export profile in" in text
    assert "not usable: invalid export profile" in text and "broken.toml: records" in text
    assert "Correct the file, or install the bundle again" in text
    assert "._broken" not in text and "Traceback" not in text

    install(folder)
    (folder / "._statistics-example.toml").write_bytes(b"\x00\x05\x16\x07junk")
    listed = run("export", "list")
    assert listed.exit_code == 0, listed.output
    text = flat(listed.output)
    for name in ("statistics-example", "register-example", "daily-count"):
        assert name in text
    assert text.count("not usable:") == 1 and "broken.toml" in text
    assert "._statistics-example" not in text and "to do:" not in text

    (folder / "towns-example.csv").unlink()
    listed = run("export", "list")
    assert listed.exit_code == 0
    assert f"to do: profile register-example: {MISSING_TOWNS}" in flat(listed.output)


def test_a_name_a_profile_chose_is_printed_as_text(env) -> None:
    _, tmp_path, _ = env
    folder = tmp_path / "exports"
    folder.mkdir()
    (folder / "odd.toml").write_text(
        'description = "[link=https://elsewhere.example]A count[/link]"\n'
        'records = "origin"\nformat = "json"\n[values]\n"[bold]code[/bold]" = ""\n'
        '[[fields]]\nname = "code"\nvalue = "[bold]code[/bold]"\n')
    listed = run("export", "list")
    assert listed.exit_code == 0, listed.output
    text = flat(listed.output)
    assert "[link=https://elsewhere.example]A count[/link]" in text
    assert ("to do: profile odd needs your own [bold]code[/bold]: `rentalkit export set odd "
            "[bold]code[/bold] <your [bold]code[/bold]>`") in text


def test_export_run_refuses_a_missing_code_table_before_any_reservation(env) -> None:
    _, tmp_path, arrival = env
    install(tmp_path / "exports")
    (tmp_path / "exports" / "towns-example.csv").unlink()
    run("reservations", "sync")
    for options in (("--date", str(arrival)), ("--reservation", "HMSYNTH001"),
                    ("--reservation", "NO-SUCH-BOOKING"), ("--partial",), ()):
        refused = run("export", "run", "register-example", *options)
        text = flat(refused.output)
        assert refused.exit_code == 1, options
        assert f"error: profile register-example: {MISSING_TOWNS}" in text, options
        assert "left out" not in text and "NO-SUCH-BOOKING" not in text, \
            "no reservation was looked at"
        assert "Traceback" not in text
    assert not list((tmp_path / "work").iterdir()), "and no file was written"


def test_export_run_says_where_the_file_is_and_what_to_do_with_it(env) -> None:
    _, tmp_path, arrival = env
    install(tmp_path / "exports")
    run("reservations", "sync")
    month = f"{arrival:%Y-%m}"
    work = (tmp_path / "work").resolve()

    written = run("export", "run", "statistics-example", "--month", month)
    assert written.exit_code == 0, written.output
    target = work / f"arrivals_{month}.json"
    assert target.is_file() and target.is_absolute()
    assert f"Wrote 1 record(s) for 1 reservation(s) to {target}." in written.output, \
        "the whole path, although the file was written where the command was run"
    order = [written.output.index(part) for part in (
        "Wrote 1 record(s)", "What to do with the file, as this profile says:",
        "This is an example: no office accepts this file.",
        "A real profile says here where the file is uploaded")]
    assert order == sorted(order), "the instructions come after the path"
    assert "Upload that file" not in written.output

    relative = run("export", "run", "statistics-example", "--month", month, "--out", "mine.json")
    assert relative.exit_code == 0 and f"to {work / 'mine.json'}." in relative.output

    markup = ("[bold]Not bold[/bold] and [link=https://office.example]not a link[/link].\n"
              "Second line: 100% [x] :warning:")
    give_instructions(tmp_path / "exports", markup)
    literal = run("export", "run", "statistics-example", "--month", month, "--out", "more.json")
    assert literal.exit_code == 0, literal.output
    assert markup in literal.output, "printed as it is written, nothing is interpreted"

    plain = run("export", "run", "daily-count", "--date", str(arrival))
    assert plain.exit_code == 0, plain.output
    assert f"to {work / f'daily-count_{arrival}.csv'}." in plain.output
    assert ("Upload that file on the site of the office that asked for it: rentalkit sends "
            "nothing.") in flat(plain.output)
    assert "as this profile says" not in plain.output

    listed = flat(run("export", "list").output)
    today = load_config().today()
    assert f"last written: profile statistics-example: {month}, on {today}, 1 record" in listed
    assert f"last written: profile daily-count: {arrival}, on {today}, 1 record" in listed
    assert "last written: profile register-example" not in listed, "none was written from it"

    nowhere = run("export", "run", "statistics-example", "--month", month,
                  "--out", str(tmp_path / "no-such-folder" / "x.json"))
    assert nowhere.exit_code == 1 and "error: cannot write" in flat(nowhere.output)
    assert "Traceback" not in nowhere.output


def test_the_hint_for_last_month_comes_only_when_no_month_was_chosen(env) -> None:
    _, tmp_path, arrival = env
    install(tmp_path / "exports")
    run("reservations", "sync")
    today = load_config().today()
    this_month, last = f"{today:%Y-%m}", f"{arrival:%Y-%m}"

    default = run("export", "run", "statistics-example")
    text = flat(default.output)
    assert default.exit_code == 0, default.output
    assert f"No arrivals to export for {this_month}: no file was written." in text, \
        "without --month it is still the month that is running"
    assert ("A monthly file is usually made for the month that has ended. For last month: "
            f"`rentalkit export run statistics-example --month {last}`") in text

    for options in (("--month", this_month), ("--month", "2020-01"), ("--date", str(today))):
        chosen = flat(run("export", "run", "statistics-example", *options).output)
        assert "No arrivals to export for" in chosen, options
        assert "For last month" not in chosen and "--month" not in chosen, options
    daily = flat(run("export", "run", "register-example").output)
    assert f"No arrivals to export for {today}: no file was written." in daily
    assert "For last month" not in daily, "a daily file is made for today"
    assert not list((tmp_path / "work").iterdir())

    hinted = run("export", "run", "statistics-example", "--month", last)
    assert hinted.exit_code == 0 and "Wrote 1 record(s) for 1 reservation(s)" in hinted.output


def test_guests_list_takes_the_country_from_the_profiles(env) -> None:
    backend, tmp_path, arrival = env
    backend.reservations.append(
        make_reservation("2", "HMSYNTH002", arrival=arrival, departure=arrival + timedelta(days=2),
                         adults=2, country="FR", name="Bea Example"))
    run("reservations", "sync")
    folder = tmp_path / "exports"
    month = f"{arrival:%Y-%m}"

    def listed() -> str:
        result = run("guests", "list", "--month", month)
        assert result.exit_code == 0, result.output
        return flat(result.output)

    assert NEEDED not in listed() and "FRA x2 (2 assumed)" in listed()
    install(folder)
    assert NEEDED not in listed(), "no profile names a country"
    name_country(folder, "statistics-example", "fr")
    assert NEEDED in listed() and "FRA x2" not in listed()
    name_country(folder, "register-example", "de")
    assert NEEDED not in listed(), "the profiles disagree, so nobody decides"

    config = tmp_path / "config.toml"
    config.write_text(config.read_text() + 'home_country = "DE"\n')
    assert "the booking is from DEU, so the residence region is needed" in listed(), \
        "a country in the configuration wins"
    assert NEEDED not in listed()


def test_the_help_says_where_a_profile_name_comes_from(env) -> None:
    for command in ("run", "set"):
        shown = run("export", command, "--help")
        assert shown.exit_code == 0, shown.output
        text = flat(shown.output)
        assert "PROFILE" in text and "A name from `rentalkit export list`." in text, command


def test_export_files_written_in_the_checkout_are_ignored_by_git() -> None:
    lines = (ROOT / ".gitignore").read_text().splitlines()
    assert "/*.json" in lines and "/*.txt" in lines, \
        "`export run` writes into the folder it is run from"
    assert "*.csv" in lines


def test_the_texts_name_the_readme_section_as_it_is_called() -> None:
    assert "\n### Export files\n" in (ROOT / "README.md").read_text(encoding="utf-8")
    for text in (DEFAULT_CONFIG_TOML, cli.NO_PROFILE_HELP,
                 (ROOT / "deploy" / "nas" / "config.toml.example").read_text(encoding="utf-8"),
                 (ROOT / "src" / "rentalkit" / "web" / "templates" / "exports.html").read_text(
                     encoding="utf-8")):
        assert 'README, "Export files")' in text and 'README, "Exports")' not in text
