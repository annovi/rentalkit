"""The page Cleaning: the rule, reading a file into the text box, saving, the check, the
download and removing. The recogniser of pictures is replaced by fixed text."""

from __future__ import annotations

import html
import re
import tempfile
from datetime import date

import pytest
from fastapi.testclient import TestClient

from rentalkit.config import Config
from rentalkit.secrets import MemorySecrets
from rentalkit.services import cleaning, documents, idscan
from rentalkit.web import WebState, create_app, set_password
from tests.fakes import JPG, FakeBackend, make_reservation

PASSWORD = "correct horse battery"
TODAY = date(2026, 12, 15)
SHEET = "3/11 - 60+15\n8/11 - 60+30\n14/11 - 60+15\n---------\n180+60 = 240 €\n"
HOSTILE = '<script>alert("x")</script>'
RULE = {"base": 60, "included_guests": 0, "per_extra_guest": 15}


def make(tmp_path, monkeypatch, rule: dict | None = None):
    monkeypatch.setattr(Config, "today", lambda self: TODAY)
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"},
                    cleaning=RULE if rule is None else rule)
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    state = WebState(config, secrets, FakeBackend())
    store = state.open_store()
    store.upsert_reservations([
        make_reservation("1", "HMSYNTH001", arrival=date(2026, 10, 30),
                         departure=date(2026, 11, 3), adults=1),
        make_reservation("2", "HMSYNTH002", arrival=date(2026, 11, 4),
                         departure=date(2026, 11, 8), adults=2),
        make_reservation("3", "HMSYNTH003", arrival=date(2026, 11, 10),
                         departure=date(2026, 11, 14), adults=2),
        make_reservation("4", "HMSYNTH004", arrival=date(2026, 11, 20),
                         departure=date(2026, 11, 24), adults=3),
    ])
    store.close()
    return TestClient(create_app(state), follow_redirects=False), state


@pytest.fixture
def page(tmp_path, monkeypatch):
    """(client, state, csrf token) of an owner who is logged in."""
    client, state = make(tmp_path, monkeypatch)
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)
    assert client.post("/login", data={"csrf": token, "password": PASSWORD}).status_code == 303
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/cleaning").text).group(1)
    return client, state, csrf


def stored(state):
    store = state.open_store()
    try:
        return store.cleaning_statements(), store.audit_log()
    finally:
        store.close()


def shown(response) -> str:
    """The page as a reader sees it: tags taken out, entities resolved, one line."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", response.text)).split())


def box(response) -> str:
    """What the text box holds."""
    return html.unescape(re.search(r"<textarea[^>]*>(.*?)</textarea>", response.text, re.S)[1])


def field(response, name: str) -> str:
    return re.search(rf'name="{name}" value="([^"]*)"', response.text)[1]


def save(client, csrf: str, text: str = SHEET, **more: str):
    return client.post("/cleaning/save", data={"csrf": csrf, "text": text, **more})


def recognised(monkeypatch, text: str) -> list:
    calls: list = []

    class Page:
        def rotate(self, angle: int, expand: bool = False) -> Page:
            return self

    def recognise(image, *, language):
        calls.append(language)
        return text

    monkeypatch.setattr(idscan, "availability", lambda: None)
    monkeypatch.setattr(idscan, "pages", lambda data, ext: [Page()])
    monkeypatch.setattr(idscan, "prepare", lambda image: image)
    monkeypatch.setattr(idscan, "recognise", recognise)
    return calls


# ------------------------------------------------------------------------- the page


def test_the_page_needs_a_login_and_has_its_place_in_the_navigation(tmp_path, monkeypatch) -> None:
    client, _ = make(tmp_path, monkeypatch)
    for path in ("/cleaning", "/cleaning/check.csv"):
        response = client.get(path)
        assert response.status_code == 303 and response.headers["location"] == "/login"


def test_the_page_shows_the_rule_the_form_and_who_reads_a_picture(page) -> None:
    client, _, _ = page
    response = client.get("/cleaning")
    text = shown(response)
    assert response.status_code == 200
    assert '<a href="/cleaning" class="on" aria-current="page">Cleaning</a>' in response.text
    assert '<a href="/cleaning">Cleaning</a>' in client.get("/").text
    assert "One cleaning costs 60.00 plus 15.00 for each guest, in EUR." in text
    assert "Statement of a month" in text and "No statement is stored yet." in text
    assert "A picture is read on this machine and is not kept" in text
    assert "replace the statement stored for this month" in text
    assert ('<form method="post" action="/cleaning/save" enctype="multipart/form-data">'
            in response.text), "a form that can carry a file"
    assert 'formaction="/cleaning/read">Read the file</button>' in response.text
    assert '<button type="submit">Save and check</button>' in response.text
    assert 'type="file" name="statement_file"' in response.text
    assert "Check of" not in text and "Download the check" not in text
    assert box(response) == "" and field(response, "source") == "typed"


def test_without_a_rule_the_page_says_how_to_set_one(tmp_path, monkeypatch) -> None:
    client, _ = make(tmp_path, monkeypatch, rule={})
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)
    client.post("/login", data={"csrf": token, "password": PASSWORD})
    assert ("No fee is set. Write what was agreed under [cleaning] in the config file, for "
            'example base = 50 and per_extra_guest = 10 (README, "Cleaning statement").'
            ) in shown(client.get("/cleaning"))


# ------------------------------------------------------------- reading a file


def test_a_csv_file_is_read_into_the_text_box_and_nothing_is_stored(page) -> None:
    client, state, csrf = page
    lines = "date;amount;note\n03/11/2026;75,00;towels & <b>soap</b>\n08/11/2026;soon;\n"
    response = client.post(
        "/cleaning/read", data={"csrf": csrf, "replace": "true"},
        files={"statement_file": ("november.csv", lines.encode(), "text/csv")})
    text = shown(response)
    assert response.status_code == 200
    assert box(response) == lines and field(response, "source") == "csv"
    assert "towels &amp; &lt;b&gt;soap&lt;/b&gt;" in response.text, "escaped in the box"
    assert "1 line(s) of 2026-11, 75.00 EUR in all." in text
    assert 'Cannot be read yet, line 3: "soon" is not an amount' in text
    assert "The lines of the file are in the text box. Nothing is stored yet: look them " \
           "over, then press Save and check." in text
    assert 'name="replace" value="true" checked' in response.text, "the tick box is kept"
    assert stored(state) == ([], [])


def test_a_picture_is_read_into_the_text_box_as_a_proposal(page, monkeypatch) -> None:
    client, state, csrf = page
    calls = recognised(monkeypatch, f"Cleaning, November\n{SHEET}{HOSTILE}\n")
    response = client.post("/cleaning/read", data={"csrf": csrf},
                           files={"statement_file": ("sheet.jpg", JPG, "image/jpeg")})
    text = shown(response)
    assert response.status_code == 200 and calls == ["eng"]
    assert box(response) == ("date,amount,guests,note\n2026-11-03,60+15,,\n2026-11-08,60+30,,\n"
                             "2026-11-14,60+15,,\ntotal,240.00,,\n")
    assert field(response, "source") == "picture" and field(response, "month") == "2026-11"
    assert "The picture was read on this machine. It is not kept." in text
    assert "3 line(s) of 2026-11, 240.00 EUR in all." in text
    assert "The lines add up to the statement's own total of 240.00 EUR." in text
    assert "A reading can miss a line or mistake a digit: check every line against the " \
           "picture before you press Save and check. Nothing is stored yet." in text
    assert f"Not understood in the picture: Cleaning, November {HOSTILE}" in text
    assert HOSTILE not in response.text and "&lt;script&gt;" in response.text
    assert stored(state) == ([], []), "a reading is a proposal"

    # Looked over and saved, it is a statement that came from a picture.
    saved = save(client, csrf, box(response), source="picture", month="2026-11")
    assert saved.status_code == 303
    [statement], [record] = stored(state)
    assert statement.source == "picture" and record["detail"] == {
        "month": "2026-11", "lines": 3, "replaced": False, "source": "picture"}


def test_the_page_points_out_the_lines_whose_amount_is_not_clear(page, monkeypatch) -> None:
    client, state, csrf = page
    recognised(monkeypatch, "3/11 - 60 15\n8/11 - 60+30\n14/11 - 60+15\n")
    response = client.post("/cleaning/read", data={"csrf": csrf},
                           files={"statement_file": ("sheet.jpg", JPG, "image/jpeg")})
    assert response.status_code == 200
    assert box(response).splitlines()[1] == "2026-11-03,15.00,,60"
    assert ("More than one number could be the amount in the line(s) of 2026-11-03: the last "
            "one was taken.") in shown(response)
    assert stored(state) == ([], [])

    # Of many pieces that were not understood the first twenty are listed.
    recognised(monkeypatch, SHEET + "".join(f"smudge {number}\n" for number in range(1, 26)))
    response = client.post("/cleaning/read", data={"csrf": csrf},
                           files={"statement_file": ("sheet.jpg", JPG, "image/jpeg")})
    text = shown(response)
    assert "Not understood in the picture: smudge 1 smudge 2 " in text
    assert "smudge 20 and 5 more Month" in text and "smudge 21" not in text


def test_a_picture_without_a_line_and_a_machine_without_a_recogniser(page, monkeypatch) -> None:
    client, state, csrf = page
    files = {"statement_file": ("sheet.jpg", JPG, "image/jpeg")}
    missing = client.post("/cleaning/read", data={"csrf": csrf, "text": "3/11 75"}, files=files)
    assert missing.status_code == 400
    assert "a picture cannot be read on this machine: no recogniser in the tests. The lines " \
           "can be typed or pasted instead" in shown(missing)
    assert box(missing) == "3/11 75", "what was typed stays in the box"
    recognised(monkeypatch, "see you in spring\n")
    empty = client.post("/cleaning/read", data={"csrf": csrf}, files=files)
    assert empty.status_code == 200 and box(empty) == ""
    assert "No line of a statement was found in the picture. Type the lines into the text " \
           "box instead" in shown(empty)
    assert "Not understood in the picture: see you in spring" in shown(empty)
    assert stored(state) == ([], [])


def test_what_cannot_be_read_as_a_file_is_a_sentence_on_the_page(page, monkeypatch) -> None:
    client, _, csrf = page

    def read(data: bytes | None):
        files = {} if data is None else {"statement_file": ("f", data, "text/plain")}
        return client.post("/cleaning/read", data={"csrf": csrf, "month": "2026-11"},
                           files=files or None)

    for data, said in (
            (None, "choose a file first: the lines as CSV, or a picture or a PDF"),
            (b"", "choose a file first"),
            (b"PK\x03\x04\x14\x00\x06\x00", "this is a workbook (.xlsx, .xls or .ods), not "
                                             'text: in the spreadsheet, save the sheet as "CSV '
                                             'UTF-8", or copy its lines and paste them'),
            (b"3/11;75\x00\x00\x01", "this is not a text file: give the lines as CSV saved as "
                                     "UTF-8, a picture or a PDF of the statement, or paste "
                                     "the lines"),
            (b"x" * 200_001, "the file is larger than 200 kB"),
            (b"name;amount\nthe week;50\n", "is taken as the header, because its first cell "
                                             "is not a date"),
    ):
        response = read(data)
        assert response.status_code == 400 and said in shown(response), said
        assert "Statement of a month" in shown(response), "still the page, with its form"
        assert "Traceback" not in response.text and field(response, "month") == "2026-11"
    assert box(response) == "name;amount\nthe week;50\n", "in the box, to be corrected"
    # A text whose rows cannot be read yet goes into the box all the same, with what is wrong.
    response = read(b"3/11 75\nnext week\n")
    assert response.status_code == 200 and box(response) == "3/11 75\nnext week\n"
    assert "Cannot be read yet, line 2: gives no date, and is not the total of the " \
           "statement: if it is a title or a remark, take the line out" in shown(response)
    # A file as a spreadsheet saves a plain "CSV" is read, and the guess is said as a
    # warning: an accented letter of a note may be wrong, a date and an amount are not.
    response = read("03/11/2026;50;;caf\xe9".encode("cp1252"))
    assert response.status_code == 200 and box(response) == "03/11/2026;50;;caf\xe9"
    assert ('<p class="flash warn">The file is not UTF-8: it was read as Windows-1252, as a '
            "spreadsheet saves it.") in response.text
    # A title and nothing under it is no statement.
    response = read(b"just a word\n")
    assert response.status_code == 400 and "the text holds no line" in shown(response)
    # Larger than an upload may be: a picture, and a text that is cut off at the limit.
    monkeypatch.setattr(documents, "MAX_UPLOAD_BYTES", 1000)
    for data in (JPG + b"x" * 1000, b"3/11 75\n" + b" " * 1000):
        response = read(data)
        assert response.status_code == 400
        assert "the file is larger than 0 MB" in shown(response)


def test_no_more_of_an_upload_is_taken_than_one_byte_past_what_it_may_be(
        page, monkeypatch) -> None:
    """A file of any size can be sent: what is taken of it into memory has a bound."""
    client, _, csrf = page
    taken: list[int] = []
    read = tempfile.SpooledTemporaryFile.read

    def counted(self, *size: int) -> bytes:
        data = read(self, *size)
        taken.append(len(data))
        return data

    monkeypatch.setattr(tempfile.SpooledTemporaryFile, "read", counted)
    monkeypatch.setattr(documents, "MAX_UPLOAD_BYTES", 1000)
    response = client.post(
        "/cleaning/read", data={"csrf": csrf},
        files={"statement_file": ("f", JPG + b"x" * 50_000, "image/jpeg")})
    assert response.status_code == 400 and "the file is larger than 0 MB" in shown(response)
    assert taken == [1001]


def test_a_picture_handed_to_the_page_is_never_put_into_a_file(page, monkeypatch) -> None:
    """A picture is handled in memory only. The form reader of the web server moves an
    upload of more than 1 MB into a temporary file on disk; the two forms of this page
    are read by one that does not, and this holds it to that when the web server
    changes. The README says so under Security and privacy."""
    client, _, csrf = page
    written: list[int] = []
    monkeypatch.setattr(tempfile.SpooledTemporaryFile, "rollover",
                        lambda self: written.append(self.tell()))
    for size in (1024 * 1024, 1024 * 1024 + 1, 6_000_000, documents.MAX_UPLOAD_BYTES):
        response = client.post(
            "/cleaning/read", data={"csrf": csrf},
            files={"statement_file": ("f", JPG + b"x" * (size - len(JPG)), "image/jpeg")})
        assert "a picture cannot be read on this machine" in shown(response), "it got there"
    response = client.post(
        "/cleaning/save", data={"csrf": csrf, "text": SHEET},
        files={"statement_file": ("f", JPG + b"x" * 3_000_000, "image/jpeg")})
    assert response.status_code == 303, "the other form of the page, with a file beside the text"
    assert written == [], "no upload was moved from memory to disk"


def test_the_form_reader_of_the_other_pages_is_the_usual_one(page, monkeypatch) -> None:
    """The test above would pass for the wrong reason if no upload were ever moved to a
    file in these tests: the same picture sent to another page is."""
    client, _, csrf = page
    written: list[int] = []
    rollover = tempfile.SpooledTemporaryFile.rollover

    def counted(self) -> None:
        written.append(self.tell())
        rollover(self)

    monkeypatch.setattr(tempfile.SpooledTemporaryFile, "rollover", counted)
    client.post("/guests/HMSYNTH001/upload", data={"csrf": csrf},
                files={"files": ("f.jpg", JPG + b"x" * 1_100_000, "image/jpeg")})
    assert len(written) == 1


# ------------------------------------------- before anything of a request is read


def asked(client, method: str, path: str, headers: dict[str, str], *,
          wait: float = 30) -> tuple[int | None, dict, int]:
    """One request given to the application as a server gives it, with a body that is
    never handed over: (status, headers, how often the body was asked for). The status
    is None when no answer came within `wait` seconds: the route waits for the body."""
    import anyio

    reads = 0
    sent: list[dict] = []
    cookie = "; ".join(f"{name}={value}" for name, value in client.cookies.items())
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": method, "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "server": ("testserver", 80), "client": ("testclient", 50000),
        "headers": [(b"host", b"testserver"), (b"cookie", cookie.encode()),
                    *((name.encode(), value.encode()) for name, value in headers.items())],
    }

    async def receive() -> dict:
        nonlocal reads
        reads += 1
        await anyio.sleep_forever()
        return {}

    async def send(message: dict) -> None:
        sent.append(message)

    async def call() -> None:
        with anyio.move_on_after(wait):
            await client.app(scope, receive, send)

    anyio.run(call)
    start = next((message for message in sent if message["type"] == "http.response.start"),
                 None)
    if start is None:
        return None, {}, reads
    return (start["status"],
            {name.decode(): value.decode() for name, value in start["headers"]}, reads)


FORM = {"content-type": "multipart/form-data; boundary=x"}


@pytest.mark.parametrize("path", [
    "/cleaning/read", "/cleaning/save", "/cleaning/remove", "/exports/install",
    "/guests/HMSYNTH001/upload", "/prices/preview", "/sync"])
def test_without_a_login_nothing_of_a_request_is_read(tmp_path, monkeypatch, path: str) -> None:
    """A form was read whole, into a temporary file, before the login was looked at:
    whoever reached the port could fill the disk. Now the answer comes from the headers."""
    client, _ = make(tmp_path, monkeypatch)
    status, headers, reads = asked(client, "POST", path,
                                   {**FORM, "content-length": "120000000"})
    assert (status, headers["location"], reads) == (303, "/login", 0)


def test_a_body_larger_than_the_page_takes_is_refused_before_it_is_read(page) -> None:
    client, _, _ = page
    cap = documents.MAX_UPLOAD_BYTES + cleaning.MAX_TEXT_BYTES + 100_000
    for path in ("/cleaning/read", "/cleaning/save"):
        assert asked(client, "POST", path, {**FORM, "content-length": str(cap + 1)})[::2] \
            == (413, 0)
    # What the page takes at most is let through to the route, which then asks for it.
    status, _, reads = asked(client, "POST", "/cleaning/read",
                             {**FORM, "content-length": str(cap)}, wait=2)
    assert status is None and reads > 0
    for path, most in (("/cleaning/remove", 1_000_000), ("/login", 10_000),
                       ("/prices/preview", 300_000)):
        assert asked(client, "POST", path, {**FORM, "content-length": str(most + 1)})[::2] \
            == (413, 0), path
    # A body sent in pieces gives no length to judge it by, also with a length beside it.
    for headers in ({"transfer-encoding": "chunked"},
                    {"transfer-encoding": "chunked", "content-length": "10"}):
        assert asked(client, "POST", "/cleaning/read", {**FORM, **headers})[::2] == (411, 0)
    assert asked(client, "POST", "/cleaning/read", {**FORM, "content-length": "1e3"})[::2] \
        == (400, 0)


def test_the_refusal_of_a_large_body_is_a_sentence_on_a_page(page) -> None:
    client, _, csrf = page
    big = b"x" * (documents.MAX_UPLOAD_BYTES + cleaning.MAX_TEXT_BYTES + 200_000)
    response = client.post("/cleaning/read", data={"csrf": csrf},
                           files={"statement_file": ("f.jpg", big, "image/jpeg")})
    assert response.status_code == 413
    assert ("what was sent is larger than this page takes (25 MB at most), so nothing of it "
            "was read. Choose a smaller file") in shown(response)
    # Reading a page and logging in are as before.
    assert client.get("/cleaning").status_code == 200


# --------------------------------------------------------------- saving and the check


def test_saving_stores_the_lines_and_shows_the_check(page, monkeypatch) -> None:
    client, state, csrf = page
    monkeypatch.setattr("rentalkit.store._now", lambda: "2026-11-30T23:30:00+00:00")
    monkeypatch.setattr(state, "config", state.config.model_copy(
        update={"property_timezone": "Etc/GMT-2"}))
    response = save(client, csrf)
    assert response.status_code == 303
    assert response.headers["location"] == "/cleaning?month=2026-11"
    check = client.get(response.headers["location"])
    text = shown(check)
    assert check.status_code == 200
    assert "Stored the statement of 2026-11: 3 line(s), 240.00 EUR in all." in text
    assert "2026-11 3 240.00 EUR 240.00 typed 2026-12-01 01:30 Check" in text, (
        "the stored statements, with when in the time of the property")
    assert '<a href="/cleaning?month=2026-11">Check</a>' in check.text
    assert "Check of 2026-11" in text
    # What is compared stands first; the stays follow, each on two lines.
    assert "Day Amount Status Expected Difference Stay Next to arrive 2026-11-03" in text
    assert "2026-11-03 75.00 (60+15) ok 75.00 0.00 HMSYNTH001, 1 guest(s) 2026-10-30 to " \
           "2026-11-03 HMSYNTH002, 2 guest(s) 2026-11-04" in text
    assert "2026-11-14 75.00 (60+15) differs 90.00 -15.00 HMSYNTH003, 2 guest(s) 2026-11-10 " \
           "to 2026-11-14 HMSYNTH004, 3 guest(s) 2026-11-20 75.00 is the fee for 1 guest; " \
           "the booking has 2" in text
    assert '<span class="badge yes">ok</span>' in check.text
    assert '<span class="badge no">differs</span>' in check.text
    # Two sums over two sets of lines, each named: all lines, and those that were compared.
    assert "All lines 240.00 what the 3 line(s) charge Compared 240.00 255.00 -15.00 the 3 " \
           "line(s) with an expected fee" in text
    assert "Stays that ended in 2026-11 and have no line" in text
    assert "HMSYNTH004, 3 guest(s) 2026-11-20 to 2026-11-24 105.00" in text
    assert "3 line(s) charge 240.00 EUR; 4 stay(s) ended in 2026-11." in text
    assert "The 3 line(s) with an expected fee charge 240.00 EUR, where 255.00 EUR were " \
           "expected: 1 line(s) differ, 1 charges 15.00 EUR less; in all, 15.00 EUR less " \
           "than expected." in text
    assert "The lines add up to the statement's own total of 240.00 EUR." in text
    assert '<a href="/cleaning/check.csv?month=2026-11">Download the check as CSV</a>' \
        in check.text
    [statement], [record] = stored(state)
    assert statement.source == "typed" and len(statement.lines) == 3
    assert record["action"] == "cleaning.import" and record["detail"] == {
        "month": "2026-11", "lines": 3, "replaced": False, "source": "typed"}
    # The page without a month shows the check of the latest statement.
    assert "Check of 2026-11" in shown(client.get("/cleaning"))


def test_saving_says_what_the_reader_noticed_and_knows_its_three_sources(page) -> None:
    client, state, csrf = page
    response = save(client, csrf, "date;hours;amount\n03/11/2026;3;75\n", source="fax")
    assert response.status_code == 303
    assert 'Not used: the column "hours".' in shown(client.get(response.headers["location"]))
    [statement], _ = stored(state)
    assert statement.source == "typed", "a source the form does not have is a typed one"


def test_the_check_on_the_page_shows_what_the_statement_says_and_what_is_to_be_said(
        page) -> None:
    client, state, csrf = page
    # Every stay has its line, and one line gives its own number of guests.
    save(client, csrf, "3/11 - 60+15\n8/11 - 60+30\n14/11 - 90 - 2 guests\n24/11 - 105\n")
    check = client.get("/cleaning")
    text = shown(check)
    assert "2026-11-14 90.00 ok 90.00 0.00 HMSYNTH003, 2 guest(s) 2026-11-10 to 2026-11-14 " \
           "HMSYNTH004, 3 guest(s) 2026-11-20 On the statement: 2 guest(s) 2026-11-24" in text
    assert "Every stay that ended in 2026-11 has its line." in text
    assert "have no line" not in text

    # A stay that ended in the last days of the month and has no line carries its remark.
    store = state.open_store()
    store.upsert_reservations([make_reservation(
        "5", "HMSYNTH005", arrival=date(2026, 11, 25), departure=date(2026, 11, 29), adults=2)])
    store.close()
    text = shown(client.get("/cleaning"))
    assert "Every stay" not in text
    assert ("HMSYNTH005, 2 guest(s) 2026-11-25 to 2026-11-29 90.00 it ended in the last days "
            "of the month: its cleaning may be on the next statement") in text

    # What is to be said about a check as a whole stands above its table.
    save(client, csrf, "3/3 - 60+15\n", month="2026-03")
    text = shown(client.get("/cleaning?month=2026-03"))
    assert ('Check of 2026-03 No confirmed stay is stored for the days of these lines. Read '
            'the reservations first: `rentalkit reservations sync`, or "Sync now" on the '
            "Overview page. Day Amount") in text


def test_the_table_of_the_check_keeps_its_sentences_out_of_the_columns(page) -> None:
    """Notes and remarks are sentences of any length. As columns they pushed Expected and
    Difference out of the page; now they stand under their line, over its width, and the
    table has seven columns whose content never wraps."""
    client, _, csrf = page
    note = "the key is with the neighbour " * 6
    save(client, csrf, f"3/11 - 60+15 - 1 guest - {note}\n14/11 - 60+15\n")
    check = client.get("/cleaning").text
    table = check[check.index("<h2>Check of 2026-11</h2>"):]
    table = table[:table.index("</table>")]
    assert re.findall(r"<th[^>]*>([^<]+)</th>", table) == [
        "Day", "Amount", "Status", "Expected", "Difference", "Stay", "Next to arrive"]
    assert (f'<tr class="remark"><td></td><td colspan="6" class="wrap">On the statement: '
            f"1 guest(s); note: {note.strip()}</td></tr>") in table
    assert ('<tr class="remark"><td></td><td colspan="6" class="wrap">75.00 is the fee for 1 '
            "guest; the booking has 2</td></tr>") in table
    # No row is wider than the header: each has seven cells, counting what a cell spans.
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S):
        cells = re.findall(r"<t[dh]([^>]*)>", row)
        spans = [int(m[1]) if (m := re.search(r'colspan="(\d+)"', cell)) else 1 for cell in cells]
        assert sum(spans) == 7, row


def test_a_stored_statement_is_put_into_the_text_box_to_be_corrected(page) -> None:
    """One wrong line of a stored month meant the command line, or typing the month
    again: the page had no way back from a stored statement to its lines."""
    client, state, csrf = page
    save(client, csrf)
    listed = client.get("/cleaning")
    assert '<a href="/cleaning?edit=2026-11">Edit</a>' in listed.text
    assert ("Edit puts the stored lines of a month into the text box above, to be corrected "
            "and saved in their place.") in shown(listed)
    edit = client.get("/cleaning?edit=2026-11")
    assert edit.status_code == 200
    assert box(edit) == ("date,amount,guests,note\n2026-11-03,60+15,,\n2026-11-08,60+30,,\n"
                         "2026-11-14,60+15,,\ntotal,240.00,,\n")
    assert field(edit, "month") == "2026-11" and field(edit, "source") == "typed"
    assert '<input type="checkbox" name="replace" value="true" checked>' in edit.text
    assert ("The 3 line(s) stored for 2026-11 are in the text box. Correct them, then press "
            "Save and check: they take the place of the stored statement. Nothing is changed "
            "before that.") in shown(edit)
    assert len(stored(state)[0][0].lines) == 3 and len(stored(state)[1]) == 1, "only shown"
    # Corrected and saved from that form, the lines take the place of the stored ones.
    corrected = box(edit).replace("2026-11-14,60+15,,", "2026-11-14,60+30,,")
    saved = save(client, csrf, corrected, month="2026-11", replace="true", source="typed")
    assert saved.status_code == 303
    [statement], _ = stored(state)
    assert [line.parts for line in statement.lines] == ["60+15", "60+30", "60+30"]
    # A month that is not stored, or no month at all, is a sentence.
    for asked_for in ("2026-09", "soon"):
        response = client.get(f"/cleaning?edit={asked_for}")
        assert response.status_code in (400, 404) and "Traceback" not in response.text


def test_what_is_wrong_is_marked_as_a_warning_and_what_is_done_is_not(
        page, monkeypatch) -> None:
    """Every sentence above the form had the look of a success: the green frame stood
    around "cannot be read yet" and around a total that does not add up."""
    client, _, csrf = page

    def read(data: bytes):
        return client.post("/cleaning/read", data={"csrf": csrf},
                           files={"statement_file": ("f.csv", data, "text/csv")})

    def kinds(response) -> dict[str, str]:
        return {" ".join(html.unescape(text).split()): kind for kind, text in re.findall(
            r'<p class="flash ?(\w*)">(.*?)</p>', response.text, re.S)}

    told = kinds(read(b"3/11 75\n8/11 90\nnext week\ntotal 200\n"))
    assert told["2 line(s) of 2026-11, 165.00 EUR in all."] == "ok"
    assert told["The lines add up to 165.00 EUR, but the statement's own total is 200.00 "
                "EUR: a line may have been lost or misread."] == "warn"
    [unread] = [kind for line, kind in told.items() if line.startswith("Cannot be read yet")]
    assert unread == "warn"
    told = kinds(read(b"3/11 75\n8/11 90\ntotal 165\n"))
    assert told["The lines add up to the statement's own total of 165.00 EUR."] == "ok"
    assert set(told.values()) == {"ok"}


def test_a_stored_month_is_replaced_only_with_the_tick_box(page) -> None:
    client, state, csrf = page
    save(client, csrf)
    refused = save(client, csrf, "3/11 - 60+15\n", month="2026-11")
    assert refused.status_code == 400
    assert 'a statement of 2026-11 is stored already (3 line(s)), so nothing was stored. To ' \
           'put these lines in its place, import them with --replace, or tick "replace the ' \
           'statement stored for this month" on the Cleaning page.' in shown(refused)
    assert box(refused) == "3/11 - 60+15\n" and field(refused, "month") == "2026-11"
    assert len(stored(state)[0][0].lines) == 3
    replaced = save(client, csrf, "3/11 - 60+15\n", month="2026-11", replace="true")
    assert replaced.status_code == 303
    assert "Stored the statement of 2026-11, in the place of the one that was stored: 1 " \
           "line(s), 75.00 EUR in all." in shown(client.get("/cleaning"))
    assert len(stored(state)[0][0].lines) == 1


def test_an_error_is_shown_as_sentences_and_the_text_stays_in_the_box(page) -> None:
    client, state, csrf = page
    text = "3/11 - 60+15\nnext week\n4/11\n"
    response = save(client, csrf, text)
    assert response.status_code == 400 and box(response) == text
    assert "2 line(s) of the statement cannot be read, so nothing was taken:" in shown(response)
    assert ("line 2: gives no date, and is not the total of the statement: if it is a title "
            "or a remark, take the line out<br>") in response.text
    assert 'line 3: gives a date ("4/11") and no amount' in shown(response)
    assert "Traceback" not in response.text and stored(state) == ([], [])
    assert "the text holds no line" in shown(save(client, csrf, "  \n"))
    unseen = client.post("/cleaning/save", data={"csrf": csrf, "text": ""},
                         files={"statement_file": ("sheet.jpg", JPG, "image/jpeg")})
    assert unseen.status_code == 400
    assert "the text box is empty. Press Read the file first: the lines of a file are looked " \
           "over before they are stored" in shown(unseen)
    assert "is not a month written as YYYY-MM" in shown(save(client, csrf, month="soon"))
    assert stored(state) == ([], [])


def test_a_month_that_is_not_stored_is_a_sentence_on_the_page(page) -> None:
    client, _, csrf = page
    save(client, csrf)
    response = client.get("/cleaning?month=2026-09")
    assert response.status_code == 400
    assert "no cleaning statement is stored for 2026-09. Import one with `rentalkit cleaning " \
           "import FILE --month 2026-09`, or on the Cleaning page. Stored: 2026-11." \
        in shown(response)
    assert "Statement of a month" in shown(response) and "Check of" not in shown(response)
    assert client.get("/cleaning?month=x").status_code == 400


def test_the_check_is_downloaded_as_a_csv_file(page) -> None:
    client, state, csrf = page
    nothing = client.get("/cleaning/check.csv")
    assert nothing.status_code == 400
    assert "no cleaning statement is stored yet: there is no check to download" in shown(nothing)
    assert '<a href="/cleaning">Back to Cleaning</a>' in nothing.text
    save(client, csrf)
    for path in ("/cleaning/check.csv?month=2026-11", "/cleaning/check.csv"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/csv")
        assert response.headers["content-disposition"] == (
            'attachment; filename="cleaning-check-2026-11.csv"')
        store = state.open_store()
        assert response.text == cleaning.check_csv(
            cleaning.check(store, state.config, "2026-11", today=TODAY))
        store.close()
    assert response.text.splitlines()[1].startswith("2026-11-03,75.00,60+15,,,ok,HMSYNTH001,")
    assert client.get("/cleaning/check.csv?month=2026-01").status_code == 400


def test_removing_a_statement(page) -> None:
    client, state, csrf = page
    save(client, csrf)
    # With the button of the page: where its form posts to, and what it carries.
    forms = re.findall(r'<form class="inline" method="post" action="([^"]+)">(.*?)</form>',
                       client.get("/cleaning").text, re.S)
    [(action, inside)] = [found for found in forms if "Remove</button>" in found[1]]
    carried = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', inside))
    assert carried == {"csrf": csrf, "month": "2026-11"}
    response = client.post(action, data=carried)
    assert response.status_code == 303 and response.headers["location"] == "/cleaning"
    text = shown(client.get("/cleaning"))
    assert "Removed the statement of 2026-11: 3 line(s)." in text
    assert "No statement is stored yet." in text and "Check of" not in text
    statements, records = stored(state)
    assert statements == [] and records[0]["action"] == "cleaning.remove"
    assert records[0]["detail"] == {"month": "2026-11"}
    again = client.post("/cleaning/remove", data={"csrf": csrf, "month": "2026-11"})
    assert again.status_code == 400
    assert "no cleaning statement is stored for 2026-11" in shown(again)
    assert '<a href="/cleaning">Back to Cleaning</a>' in again.text


def test_what_a_file_or_the_cleaner_wrote_is_escaped_and_the_page_keeps_the_policy(page) -> None:
    client, _, csrf = page
    lines = f"date;amount;guests;note\n03/11/2026;75;1;{HOSTILE}\n08/11/2026;90;;=HYPERLINK(1)\n"
    assert save(client, csrf, lines).status_code == 303
    pages = [client.get("/cleaning?month=2026-11"), save(client, csrf, lines),
             client.post("/cleaning/read", data={"csrf": csrf}, files={
                 "statement_file": ("n.csv", lines.encode(), "text/csv")})]
    assert [found.status_code for found in pages] == [200, 400, 200]
    for found in pages:
        text = found.text
        assert HOSTILE not in text and "&lt;script&gt;alert" in text
        assert "<script" not in text.lower() and "javascript:" not in text.lower()
        assert not re.search(r"\sstyle\s*=", text), "no inline style"
        assert not re.search(r"\son[a-z]+\s*=", text), "no inline handler"
        posts = [form for form in re.findall(r"<form\b.*?</form>", text, re.S)
                 if 'method="post"' in form.split(">", 1)[0]]
        assert len(posts) >= 2 and all(
            '<input type="hidden" name="csrf" value="' in form for form in posts)
        assert "default-src 'none'" in found.headers["content-security-policy"]
    download = client.get("/cleaning/check.csv?month=2026-11").text
    assert ",'=HYPERLINK(1)," in download, "no cell of the download begins a formula"


@pytest.mark.parametrize("path", ["/cleaning/read", "/cleaning/save", "/cleaning/remove"])
def test_a_change_needs_the_csrf_token(page, path: str) -> None:
    client, state, _ = page
    assert client.post(path, data={"text": SHEET, "month": "2026-11"}).status_code == 403
    assert client.post(path, data={"csrf": "guessed", "text": SHEET}).status_code == 403
    assert stored(state) == ([], [])
