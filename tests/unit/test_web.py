"""Web interface: login, CSRF, two-step writes, escaping of guest text, document access."""

from __future__ import annotations

import html
import json
import re
import shutil
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rentalkit.config import Config
from rentalkit.models import Attachment, Guest, Message, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.services import assistant, idscan
from rentalkit.services import guests as guest_service
from rentalkit.services.idscan import Identity
from rentalkit.web import WebState, create_app, set_password
from rentalkit.web.auth import hash_password, verify_password
from tests.fakes import JPG, PNG, FakeBackend, make_reservation

PASSWORD = "correct horse battery"
HOSTILE = "<script>alert('x')</script> Here is my ID"
EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples" / "exports"
ADA = Guest(surname="EXAMPLE", given_names="ADA", sex="F", birth_date=date(1985, 5, 5),
            nationality="DEU", document_type="passport", document_number="C01X00T47",
            document_country="DEU")


@pytest.fixture
def web(tmp_path, monkeypatch):
    # Nothing outside the temp folder is read: no profiles, house information or text
    # recogniser of the machine the tests run on.
    monkeypatch.setattr(idscan, "availability", lambda: "no recogniser in the tests")
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports",
                    assistant={"house_info": tmp_path / "house_info.md"})
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = FakeBackend()
    arrival = config.today() + timedelta(days=10)
    backend.reservations = [
        make_reservation("1", "HMSYNTH001", arrival=arrival, departure=arrival + timedelta(days=4),
                         adults=2, children=1)
    ]
    backend.threads["1"] = [
        Message(backend="fake", id="m1", reservation_id="1", sender=Sender.guest,
                sent_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC), body=HOSTILE, read=False,
                attachments=[Attachment(backend="fake", message_id="m1", inline_data=PNG)]),
    ]
    state = WebState(config, secrets, backend)
    client = TestClient(create_app(state), follow_redirects=False)
    return client, state, backend, arrival


def token(client: TestClient, page: str = "/login") -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', client.get(page).text)
    assert match, f"no CSRF field on {page}"
    return match.group(1)


def login(client: TestClient) -> str:
    response = client.post("/login", data={"csrf": token(client), "password": PASSWORD})
    assert response.status_code == 303 and response.headers["location"] == "/"
    return token(client, "/")


def synced(web):
    client, state, backend, arrival = web
    csrf = login(client)
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    return client, state, backend, arrival, csrf


def talk(reservation_id: str, question: str, answer: str, day: int) -> list[Message]:
    asked = datetime(2026, 11, day, 10, 0, tzinfo=UTC)
    return [
        Message(backend="fake", id=f"q{reservation_id}", reservation_id=reservation_id,
                sender=Sender.guest, body=question, sent_at=asked),
        Message(backend="fake", id=f"a{reservation_id}", reservation_id=reservation_id,
                sender=Sender.host, body=answer, sent_at=asked + timedelta(hours=1)),
    ]


def with_history(web) -> None:
    """Two earlier guests asked about parking; the current one now asks the same."""
    _, _, backend, arrival = web
    backend.reservations += [
        make_reservation("2", "HMSYNTH002", arrival=arrival, departure=arrival + timedelta(2),
                         name="Bea Example"),
        make_reservation("3", "HMSYNTH003", arrival=arrival, departure=arrival + timedelta(2),
                         name="Cy Example"),
    ]
    backend.threads["2"] = talk("2", "Is there parking near the flat?",
                                "Hi Bea, yes: free parking in the courtyard.", 3)
    backend.threads["3"] = talk("3", "Do you have parking near the flat for our car?",
                                "Hi Cy, yes, park in the courtyard <b>behind</b> the house.", 4)
    backend.threads["1"].append(
        Message(backend="fake", id="m2", reservation_id="1", sender=Sender.guest,
                sent_at=datetime(2026, 12, 1, 11, 0, tzinfo=UTC),
                body="Where can we park our car near the flat?"))


def reply_box(page: str) -> str:
    """What the reply box holds, as the owner would read it."""
    match = re.search(r'<textarea id="text" name="text">(.*?)</textarea>', page, re.S)
    assert match, "no reply box on the page"
    return html.unescape(match.group(1))


def test_password_hashing() -> None:
    stored = hash_password(PASSWORD)
    assert PASSWORD not in stored and verify_password(PASSWORD, stored)
    assert not verify_password("wrong", stored) and not verify_password(PASSWORD, None)
    assert not verify_password(PASSWORD, "garbage")
    with pytest.raises(Exception, match="at least 10"):
        set_password(MemorySecrets(), "short")


def test_everything_needs_a_login(web) -> None:
    client = web[0]
    for page in ("/", "/reservations", "/messages", "/messages/HMSYNTH001", "/report", "/prices",
                 "/documents", "/documents/1/view", "/invoices", "/backend",
                 "/invoices/export?start=2027-01-01&end=2027-12-31", "/guests",
                 "/guests/HMSYNTH001", "/exports", "/knowledge", "/knowledge?q=parking"):
        response = client.get(page)
        assert response.status_code == 303 and response.headers["location"] == "/login", page
    assert client.get("/healthz").text == "ok"
    assert client.get("/openapi.json").status_code == 404, "no API description is exposed"


def test_login_wrong_then_right_and_lockout(web) -> None:
    client = web[0]
    csrf = token(client)
    for _ in range(5):
        wrong = client.post("/login", data={"csrf": csrf, "password": "nope"})
        assert wrong.status_code == 401 and "Wrong password" in wrong.text
    locked = client.post("/login", data={"csrf": csrf, "password": PASSWORD})
    assert locked.status_code == 429, "even the right password waits after five failures"


def test_posts_need_the_csrf_token(web) -> None:
    client = web[0]
    assert client.post("/login", data={"password": PASSWORD}).status_code == 403
    login(client)
    assert client.post("/sync", data={"csrf": "forged"}).status_code == 403
    assert client.post("/messages/HMSYNTH001/send", data={"body": "x"}).status_code == 403
    for action in ("/messages/HMSYNTH001/suggest", "/guests/scan", "/guests/HMSYNTH001/add",
                   "/guests/HMSYNTH001/confirm", "/guests/HMSYNTH001/scan",
                   "/guests/HMSYNTH001/1/save", "/guests/HMSYNTH001/1/delete",
                   "/guests/HMSYNTH001/1/lead", "/exports/preview", "/exports/download"):
        assert client.post(action, data={"profile": "x"}).status_code == 403, action
    upload = client.post("/guests/HMSYNTH001/upload",
                         files={"files": ("id.png", PNG, "image/png")})
    assert upload.status_code == 403


def test_writes_need_a_login_too(web) -> None:
    client = web[0]
    csrf = token(client)
    for action in ("/sync", "/messages/HMSYNTH001/suggest", "/messages/HMSYNTH001/send",
                   "/guests/scan", "/guests/HMSYNTH001/add", "/guests/HMSYNTH001/1/delete",
                   "/exports/download"):
        response = client.post(action, data={"csrf": csrf, "body": "x", "profile": "x"})
        assert response.status_code == 303 and response.headers["location"] == "/login", action


def test_security_headers(web) -> None:
    client = web[0]
    response = client.get("/login")
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "samesite=strict" in response.headers["set-cookie"].lower()
    assert "httponly" in response.headers["set-cookie"].lower()
    for external in ("http://", "https://", "<script"):
        assert external not in response.text, "no external assets and no scripts"


def test_sync_then_overview_and_lists(web) -> None:
    client, _, _, arrival, _ = synced(web)
    overview = client.get("/")
    assert "Sync finished" in overview.text and "documents_stored=1" in overview.text
    assert "Ada Example" in overview.text
    assert "Ada Example" in client.get("/reservations").text
    assert "1 unread" in client.get("/messages?unread=true").text
    report = client.get(f"/report?year={arrival.year}&by_country=true")
    assert report.status_code == 200 and "Arr. DE" in report.text


def test_guest_text_is_escaped(web) -> None:
    client = synced(web)[0]
    for page in ("/messages/HMSYNTH001", "/messages", "/"):
        text = client.get(page).text
        assert "<script>alert" not in text, page
        assert "&lt;script&gt;alert" in text, page


def test_reply_is_previewed_before_it_is_sent(web) -> None:
    client, _, backend, _, csrf = synced(web)
    preview = client.post("/messages/HMSYNTH001/preview",
                          data={"csrf": csrf, "template": "welcome_en"})
    assert preview.status_code == 200
    assert "nothing has been sent yet" in preview.text and "Hi Ada" in preview.text
    assert backend.sent == []
    sent = client.post("/messages/HMSYNTH001/send", data={"csrf": csrf, "body": "See you soon"})
    assert sent.status_code == 303 and backend.sent == [("1", "See you soon")]
    empty = client.post("/messages/HMSYNTH001/preview", data={"csrf": csrf, "text": "  "})
    assert empty.status_code == 400 and "write a message" in empty.text


def test_a_reply_delivered_in_the_background_is_shown_and_flagged_when_it_never_shows(
        web, monkeypatch) -> None:
    client, state, backend, _, csrf = synced(web)
    backend.delivers_later = True
    sent = client.post("/messages/HMSYNTH001/send", data={"csrf": csrf, "body": "See you soon"})
    assert sent.status_code == 303
    page = client.get("/messages/HMSYNTH001").text
    assert "Message handed to fake, which delivers it in the background" in page
    assert "handed to fake, being delivered" in page and "See you soon" in page
    assert "may not have reached the guest" not in page

    # Ten minutes on, a reading of the conversation still does not show it.
    from rentalkit import store as store_module
    moment = datetime.now(UTC) + timedelta(minutes=10)
    monkeypatch.setattr(store_module, "_now", lambda: moment.isoformat(timespec="seconds"))
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    page = client.get("/messages/HMSYNTH001").text
    assert "it may not have reached the guest" in page and "See you soon" in page
    assert "being delivered" not in page

    # The platform's copy arrives after all: one message, no warning.
    backend.threads["1"].append(Message(
        backend="fake", id="m9", reservation_id="1", sender=Sender.host, body="See you soon",
        sent_at=datetime.now(UTC)))
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    page = client.get("/messages/HMSYNTH001").text
    assert page.count("See you soon") == 1 and "may not have reached" not in page


def test_a_price_write_taken_and_not_shown_yet_is_not_called_verified(web) -> None:
    client, state, backend, arrival, csrf = synced(web)
    state.backend = backend = type(backend)(write_settle_seconds=0.02)
    start, end = arrival + timedelta(days=30), arrival + timedelta(days=33)
    backend.set_calendar(start, end, "100")
    backend.ignore_writes = True
    csv_bytes = f"start_date,end_date,price\n{start},{end},130\n".encode()
    preview = client.post("/prices/preview", data={"csrf": csrf},
                          files={"csv_file": ("prices.csv", csv_bytes, "text/csv")})
    pending = re.search(r'name="token" value="([^"]+)"', preview.text).group(1)
    done = client.post("/prices/apply", data={"csrf": csrf, "token": pending, "confirm": "apply"})
    assert done.status_code == 303
    page = client.get("/prices").text
    assert "took the 4 date(s) and applies them in the background" in page
    assert "4 did not show the new values yet. Nothing was refused." in page
    assert "written and verified" not in page
    detail = state.open_store().audit_log()[0]["detail"]
    assert (detail["verified"], detail["pending"]) == (False, True)


def test_prices_further_ahead_than_the_calendar_takes_are_refused_at_the_preview(web) -> None:
    client, state, backend, arrival, csrf = synced(web)
    state.backend = type(backend)(price_horizon_days=30)
    start = state.config.today() + timedelta(days=20)
    csv_bytes = f"start_date,end_date,price\n{start},{start + timedelta(days=20)},130\n".encode()
    preview = client.post("/prices/preview", data={"csrf": csrf},
                          files={"csv_file": ("prices.csv", csv_bytes, "text/csv")})
    assert preview.status_code == 400 and "up to 30 days ahead" in preview.text


def test_mark_read(web) -> None:
    client, _, backend, _, csrf = synced(web)
    assert client.post("/messages/HMSYNTH001/read", data={"csrf": csrf}).status_code == 303
    assert backend.read == ["m1"]
    assert "Nothing unread" in client.get("/messages?unread=true").text


def test_prices_need_a_preview_and_the_typed_word(web) -> None:
    client, state, backend, arrival, csrf = synced(web)
    start, end = arrival + timedelta(days=30), arrival + timedelta(days=33)
    backend.set_calendar(start, end, "100")
    csv_bytes = f"start_date,end_date,price,min_stay\n{start},{end},130,3\n".encode()

    def preview() -> str:
        response = client.post("/prices/preview", data={"csrf": csrf},
                               files={"csv_file": ("prices.csv", csv_bytes, "text/csv")})
        assert response.status_code == 200 and "4 of 4 date(s) would change" in response.text
        assert "+30.0%" in response.text and "nothing has been written yet" in response.text
        return re.search(r'name="token" value="([^"]+)"', response.text).group(1)

    pending = preview()
    assert backend.price_writes == []
    client.post("/prices/apply", data={"csrf": csrf, "token": pending, "confirm": "yes"})
    assert backend.price_writes == [], "a wrong confirmation word writes nothing"

    done = client.post("/prices/apply", data={"csrf": csrf, "token": pending, "confirm": "apply"})
    assert done.status_code == 303 and backend.calendar[start].price == Decimal("130")
    assert "written and verified" in client.get("/prices").text
    replay = client.post("/prices/apply", data={"csrf": csrf, "token": pending,
                                                "confirm": "apply"})
    assert replay.status_code == 400 and "expired" in replay.text, "a token works once"
    assert len(backend.price_writes) == 1
    store = state.open_store()
    assert store.audit_log()[0]["action"] == "prices.apply"


def test_price_csv_errors_are_shown(web) -> None:
    client, _, _, _, csrf = synced(web)
    bad = b"start_date,end_date,price\n2020-01-01,2020-01-05,9999\n"
    response = client.post("/prices/preview", data={"csrf": csrf},
                           files={"csv_file": ("p.csv", bad, "text/csv")})
    assert response.status_code == 400
    assert "line 2" in response.text and "in the past" in response.text


def test_live_calendar_view(web) -> None:
    client, _, backend, arrival, _ = synced(web)
    backend.set_calendar(arrival, arrival + timedelta(days=2), "111")
    page = client.get(f"/prices?start={arrival}&end={arrival + timedelta(days=2)}")
    assert page.status_code == 200 and page.text.count("111.00") == 3


def test_document_is_decrypted_only_for_a_logged_in_owner(web) -> None:
    client, state, _, _, _ = synced(web)
    listing = client.get("/documents")
    assert "/documents/1/view" in listing.text
    response = client.get("/documents/1/view")
    assert response.status_code == 200 and response.content == PNG
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "no-store"
    assert "/documents/1/view" in client.get("/messages/HMSYNTH001").text
    assert client.get("/documents/99/view").status_code == 400
    stored = next(state.config.docs_dir.rglob("*.enc"))
    assert PNG not in stored.read_bytes()
    client.cookies.clear()
    assert client.get("/documents/1/view").status_code == 303


def test_invoice_download(web) -> None:
    client, _, _, arrival, _ = synced(web)
    response = client.get(f"/invoices/export?start={arrival}&end={arrival}&fmt=csv")
    assert response.status_code == 200 and "attachment" in response.headers["content-disposition"]
    assert response.text.splitlines()[-1].endswith("total,Total,620,EUR")
    as_json = client.get(f"/invoices/export?start={arrival}&end={arrival}&fmt=json")
    assert as_json.json()[0]["total"] == "620"


def test_unsupported_features_show_a_clear_page(tmp_path) -> None:
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "r.db")
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    state = WebState(config, secrets, FakeBackend(set_prices=False, invoices=False,
                                                  attachments=False))
    client = TestClient(create_app(state), follow_redirects=False)
    csrf = login(client)
    response = client.post("/prices/preview", data={"csrf": csrf}, files={
        "csv_file": ("p.csv", b"start_date,end_date,price\n2099-01-01,2099-01-02,100\n",
                     "text/csv")})
    assert response.status_code == 501
    assert "writing prices: not supported by fake" in response.text
    assert "not supported by fake" in client.get("/prices").text
    assert "not supported by fake" in client.get("/documents").text
    export = client.get("/invoices/export?start=2027-01-01&end=2027-12-31")
    assert export.status_code == 501 and "Traceback" not in export.text
    synced_page = client.post("/sync", data={"csrf": csrf})
    assert synced_page.status_code == 303
    assert "documents skipped" in client.get("/").text


def test_backend_page(web) -> None:
    client = web[0]
    login(client)
    page = client.get("/backend")
    assert "set_prices" in page.text and "Check the credentials now" in page.text
    assert "valid" in client.get("/backend?check=true").text


def test_guest_register_by_hand(web) -> None:
    client, state, _, arrival, csrf = synced(web)
    listing = client.get(f"/guests?month={arrival:%Y-%m}")
    assert listing.status_code == 200 and "/guests/HMSYNTH001" in listing.text
    assert "Documents cannot be read automatically here: no recogniser in the tests" in \
        listing.text
    assert "DEU ×3" in listing.text and "(3 assumed)" in listing.text, \
        "with nobody registered the country on the booking is used"

    added = client.post("/guests/HMSYNTH001/add", data={
        "csrf": csrf, "surname": "<b>Example</b>", "given_names": "Ada", "sex": "F",
        "birth_date": "1985-05-05", "nationality": "de", "document_type": "passport",
        "document_number": "C01X00T47"})
    assert added.status_code == 303 and added.headers["location"] == "/guests/HMSYNTH001"
    assert client.post("/guests/HMSYNTH001/add", data={
        "csrf": csrf, "nationality": "FRA", "count": "2"}).status_code == 303
    page = client.get("/guests/HMSYNTH001")
    assert "3 of 3 guest(s) registered" in page.text and "DEU ×1, FRA ×2" in page.text
    assert "&lt;b&gt;Example&lt;/b&gt;" in page.text and "<b>Example</b>" not in page.text
    assert "lead guest" in page.text and 'value="C01X00T47"' in page.text

    saved = client.post("/guests/HMSYNTH001/1/save", data={
        "csrf": csrf, "surname": "Example", "given_names": "Ada", "sex": "F",
        "birth_date": "1985-05-05", "nationality": "DEU", "birth_place": "Springfield",
        "birth_country": "DE", "document_type": "passport", "document_number": "C01X00T47"})
    assert saved.status_code == 303
    assert client.post("/guests/HMSYNTH001/2/lead", data={"csrf": csrf}).status_code == 303
    assert client.post("/guests/HMSYNTH001/3/delete", data={"csrf": csrf}).status_code == 303
    store = state.open_store()
    listed = guest_service.entries(store, state.vault, "HMSYNTH001")
    assert [(e.id, e.guest.nationality) for e in listed] == [(2, "FRA"), (1, "DEU")]
    assert listed[1].guest.birth_place == "Springfield" and listed[1].confirmed
    raw = store._db.execute("SELECT data FROM guests").fetchall()
    assert all("Example" not in row["data"] for row in raw), "encrypted in the database"
    assert "2 of 3 guest(s) registered" in client.get("/guests/HMSYNTH001").text

    for bad in ({"sex": "X"}, {"birth_date": "yesterday"}, {"nationality": "Atlantis"},
                {"nationality": "DEU", "count": "many"}):
        refused = client.post("/guests/HMSYNTH001/add", data={"csrf": csrf, **bad})
        assert refused.status_code == 400 and "Traceback" not in refused.text, bad
    assert client.post("/guests/HMSYNTH001/99/save",
                       data={"csrf": csrf}).status_code == 400
    assert client.post("/guests/HMSYNTH001/99/delete", data={"csrf": csrf}).status_code == 400
    assert client.get("/guests/NOPE").status_code == 400
    assert client.get("/guests?month=2027-13").status_code == 400


def test_documents_become_guests_to_check(web) -> None:
    client, state, _, arrival = web
    state.reader = lambda data, ext: (
        [Identity(guest=ADA, kind="mrz", verified=True, person_key="1985-05-05")]
        if data == PNG else [])
    csrf = login(client)
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    overview = client.get("/")
    assert "documents_read=1 guests_added=1" in overview.text
    assert "EXAMPLE" not in overview.text, "the sync summary holds counts only"

    page = client.get("/guests/HMSYNTH001")
    assert "read automatically: check it" in page.text and "1 to check" in page.text
    assert 'value="EXAMPLE"' in page.text and "read: passport or ID card" in page.text
    assert "1 of 3 guest(s) registered" in page.text
    assert '<span class="badge unread">1</span>' in \
        client.get(f"/guests?month={arrival:%Y-%m}").text, "the list shows what is left to check"
    assert client.post("/guests/HMSYNTH001/confirm", data={"csrf": csrf}).status_code == 303
    checked = client.get("/guests/HMSYNTH001")
    assert "1 guest(s) marked as checked" in checked.text and "to check" not in checked.text

    upload = client.post("/guests/HMSYNTH001/upload", data={"csrf": csrf},
                         files=[("files", ("licence.jpg", JPG, "image/jpeg")),
                                ("files", ("again.png", PNG, "image/png"))])
    assert upload.status_code == 303
    after = client.get("/guests/HMSYNTH001")
    assert "1 document(s) stored encrypted, 1 already there." in after.text
    assert "Read 1 document(s): 0 guest(s) proposed" in after.text
    assert "nothing readable" in after.text
    stored = list(state.config.docs_dir.rglob("*.enc"))
    assert len(stored) == 2 and all(JPG not in f.read_bytes() for f in stored)

    assert client.post("/guests/HMSYNTH001/scan", data={"csrf": csrf}).status_code == 303
    again = client.get("/guests/HMSYNTH001")
    assert "Read 2 document(s) again: 0 guest(s) added" in again.text, \
        "a second reading does not add the same person twice"
    assert client.post("/guests/scan", data={"csrf": csrf}).status_code == 303
    assert "Read 0 document(s)" in client.get("/guests").text

    refused = client.post("/guests/HMSYNTH001/upload", data={"csrf": csrf},
                          files=[("files", ("page.html", b"<html>", "text/html"))])
    assert refused.status_code == 400 and "not a picture" in refused.text
    too_many = client.post("/guests/HMSYNTH001/upload", data={"csrf": csrf},
                           files=[("files", (f"{n}.png", PNG, "image/png")) for n in range(11)])
    assert too_many.status_code == 400 and "at most 10 files" in too_many.text


def test_reading_documents_says_what_is_missing(web) -> None:
    client, _, _, _, csrf = synced(web)
    assert "1 document(s) not read for guest data: no recogniser in the tests" in \
        client.get("/").text
    scan = client.post("/guests/scan", data={"csrf": csrf})
    assert scan.status_code == 400
    assert "documents cannot be read here: no recogniser in the tests" in scan.text
    upload = client.post("/guests/HMSYNTH001/upload", data={"csrf": csrf},
                         files=[("files", ("licence.jpg", JPG, "image/jpeg"))])
    assert upload.status_code == 303, "a document can be stored even when it cannot be read"
    page = client.get("/guests/HMSYNTH001")
    assert "1 document(s) stored encrypted." in page.text and "not read yet" in page.text
    assert "Read these documents again" not in page.text


def test_export_preview_and_download(web) -> None:
    client, state, _, arrival, csrf = synced(web)
    assert "No export profile is installed yet" in client.get("/exports").text
    shutil.copytree(EXAMPLES, state.config.exports_dir)
    (state.config.exports_dir / "broken.toml").write_text('records = "nonsense"\n')
    page = client.get("/exports")
    assert "statistics-example" in page.text and "register-example" in page.text
    assert "invalid export profile" in page.text and "broken.toml" in page.text
    month = f"{arrival:%Y-%m}"

    preview = client.post("/exports/preview", data={
        "csrf": csrf, "profile": "statistics-example", "month": month})
    assert preview.status_code == 200
    assert "1 record(s) for 1 reservation(s): HMSYNTH001" in preview.text
    assert "The origin of 3 person(s) was assumed" in preview.text
    assert f"Download arrivals_{month}.json" in preview.text
    store = state.open_store()
    assert store.audit_log() == [] or store.audit_log()[0]["action"] != "export.run", \
        "a preview is not an export"

    download = client.post("/exports/download", data={
        "csrf": csrf, "profile": "statistics-example", "month": month})
    assert download.status_code == 200
    assert download.headers["content-disposition"] == \
        f'attachment; filename="arrivals_{month}.json"'
    assert download.headers["content-type"].startswith("application/json")
    assert download.headers["cache-control"] == "no-store"
    assert json.loads(download.content) == [{
        "property": "EXAMPLE-0001", "arrival": f"{arrival:%Y%m%d}",
        "departure": f"{arrival + timedelta(days=4):%Y%m%d}", "origin": "DEU", "persons": "3"}]
    record = state.open_store().audit_log()[0]
    assert record["action"] == "export.run" and "Ada" not in str(record)

    correction = client.post("/exports/download", data={
        "csrf": csrf, "profile": "statistics-example", "month": month, "replace": "true"})
    assert [sorted(r) for r in json.loads(correction.content)] == [
        ["arrival", "property"], ["arrival", "departure", "origin", "persons", "property"]]

    not_ready = client.post("/exports/preview", data={
        "csrf": csrf, "profile": "register-example", "day": str(arrival)})
    assert not_ready.status_code == 200
    assert "1 reservation(s) are not ready and would be left out" in not_ready.text
    assert "no guest registered" in not_ready.text and "Nothing to export" in not_ready.text
    refused = client.post("/exports/download", data={
        "csrf": csrf, "profile": "register-example", "day": str(arrival)})
    assert refused.status_code == 400 and "nothing was written" in refused.text

    for _ in range(3):
        guest_service.save_guest(state.open_store(), state.vault, "HMSYNTH001",
                                 ADA.model_copy(update={"birth_country": "DEU"}))
    lines = client.post("/exports/download", data={
        "csrf": csrf, "profile": "register-example", "day": str(arrival), "group": "true"})
    assert lines.status_code == 200 and lines.headers["content-type"].startswith("text/plain")
    rows = lines.content.split(b"\r\n")
    assert [len(row) for row in rows] == [111, 111, 111]
    assert [row[:2] for row in rows] == [b"GH", b"GM", b"GM"], "a group: head, then members"

    for bad in ({"profile": "nope", "month": month}, {"profile": "../config", "month": month},
                {"profile": "statistics-example"},
                {"profile": "statistics-example", "month": "2027-13"},
                {"profile": "register-example", "month": month, "replace": "true"}):
        response = client.post("/exports/preview", data={"csrf": csrf, **bad})
        assert response.status_code == 400 and "Traceback" not in response.text, bad
    empty = client.post("/exports/download", data={
        "csrf": csrf, "profile": "statistics-example", "month": "2020-01"})
    assert empty.status_code == 400 and "no arrivals to export for 2020-01" in empty.text


def test_knowledge_page_and_reuse_of_a_past_answer(web) -> None:
    with_history(web)
    client, _, backend, _, _ = synced(web)
    page = client.get("/knowledge")
    assert page.status_code == 200 and "2 guest question(s) you answered" in page.text
    assert "Search is by keywords" in page.text and "asked 2 times" in page.text
    assert "The reply assistant is off" in page.text and "missing" in page.text

    found = client.get("/knowledge?q=Can+we+park+the+car%3F")
    assert "matched by keywords" in found.text and "free parking in the courtyard" in found.text
    assert "&lt;b&gt;behind&lt;/b&gt;" in found.text and "<b>behind</b>" not in found.text
    assert "Nothing similar was asked before" in client.get("/knowledge?q=heated+pool").text

    thread = client.get("/messages/HMSYNTH001")
    assert "Similar questions you answered before" in thread.text
    assert "Suggest a reply" not in thread.text, "the assistant is off"
    assert reply_box(thread.text) == ""
    link = re.search(r'href="(/messages/HMSYNTH001\?use=[0-9a-f]+)#reply"', thread.text)
    assert link, "each past answer can be put in the reply box"
    reused = client.get(link.group(1))
    assert "A past answer was put in the box" in reused.text
    assert reply_box(reused.text).startswith("Hi ")
    assert "courtyard" in reply_box(reused.text)
    assert reply_box(client.get("/messages/HMSYNTH001?use=nope").text) == ""
    assert backend.sent == [], "looking and reusing sends nothing"

    other = client.get("/messages/HMSYNTH002")
    assert "Similar questions you answered before" not in other.text, \
        "the last word there was the host's: there is nothing to answer"


def test_a_suggested_reply_lands_in_the_box_and_is_never_sent(web, monkeypatch) -> None:
    with_history(web)
    client, state, backend, _, csrf = synced(web)
    off = client.post("/messages/HMSYNTH001/suggest", data={"csrf": csrf})
    assert off.status_code == 400 and "assistant is off" in off.text

    state.config = state.config.model_copy(update={"assistant": state.config.assistant.model_copy(
        update={"provider": "local", "model": "test-model"})})
    asked: list[str] = []

    def generate(system: str, user: str) -> str:
        asked.append(user)
        return ("Hi Ada, you can park in the courtyard <i>behind</i> the house. "
                "Check-in is [TO CHECK: time].")

    monkeypatch.setattr(assistant, "generator", lambda config, secrets: (generate, "test-model"))
    thread = client.get("/messages/HMSYNTH001")
    assert "Suggest a reply" in thread.text and "It never sends anything" in thread.text
    assert "the local model server at http://127.0.0.1:11434/v1" in thread.text

    suggested = client.post("/messages/HMSYNTH001/suggest", data={"csrf": csrf})
    assert suggested.status_code == 200
    draft = reply_box(suggested.text)
    assert draft.startswith("Hi Ada, you can park in the courtyard <i>behind</i>")
    assert "<i>behind</i>" not in suggested.text, "model output is escaped like guest text"
    assert "Suggested by local (test-model)" in suggested.text
    assert "Nothing has been sent." in suggested.text
    assert "1 note(s) marked [TO CHECK" in suggested.text
    assert "There is no house information file yet" in suggested.text
    assert "Send this message to the guest" not in suggested.text
    assert backend.sent == []
    assert "Where can we park our car" in asked[0], "the question is what the model answers"
    assert "Hi Bea, yes: free parking" in asked[0], "past answers are its examples"
    record = state.open_store().audit_log()[0]
    assert record["action"] == "assistant.draft" and "Hi Ada" not in str(record)

    unfinished = client.post("/messages/HMSYNTH001/preview", data={"csrf": csrf, "text": draft})
    assert unfinished.status_code == 200 and "Replace every [TO CHECK" in unfinished.text
    assert "Send this message to the guest" not in unfinished.text
    assert reply_box(unfinished.text) == draft, "the text is kept for editing"
    forced = client.post("/messages/HMSYNTH001/send", data={"csrf": csrf, "body": draft})
    assert forced.status_code == 400 and backend.sent == [], \
        "even a hand-made request cannot send an unfinished draft"

    final = draft.replace("[TO CHECK: time]", "from 15:00")
    preview = client.post("/messages/HMSYNTH001/preview", data={"csrf": csrf, "text": final})
    assert "nothing has been sent yet" in preview.text and backend.sent == []
    sent = client.post("/messages/HMSYNTH001/send", data={"csrf": csrf, "body": final})
    assert sent.status_code == 303 and backend.sent == [("1", final)], \
        "only the owner's own send step delivers a message"

    def broken(system: str, user: str) -> str:
        raise assistant.RentalkitError("the local model server does not answer")

    monkeypatch.setattr(assistant, "generator", lambda config, secrets: (broken, "test-model"))
    failed = client.post("/messages/HMSYNTH001/suggest", data={"csrf": csrf})
    assert failed.status_code == 400 and "does not answer" in failed.text
    assert "Traceback" not in failed.text and len(backend.sent) == 1


def bundle_zip(tmp_path: Path, *, code: str = "") -> bytes:
    """The example profiles as a bundle whose statistics profile still needs a code."""
    import zipfile

    path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for source in sorted(EXAMPLES.iterdir()):
            data = source.read_bytes()
            if source.name == "statistics-example.toml":
                data = data.replace(b'property_code = "EXAMPLE-0001"',
                                    f'property_code = "{code}"'.encode())
            archive.writestr(f"bundle/exports/{source.name}", data)
        archive.writestr("bundle/README.md", "notes")
    return path.read_bytes()


def test_profiles_are_installed_and_set_up_in_the_browser(web, tmp_path) -> None:
    client, state, _, arrival, csrf = synced(web)
    month = f"{arrival:%Y-%m}"
    empty = client.get("/exports")
    assert "No export profile is installed yet" in empty.text
    assert 'action="/exports/install"' in empty.text and "you only write a profile" in empty.text

    upload = client.post("/exports/install", data={"csrf": csrf}, files=[
        ("files", ("bundle.zip", bundle_zip(tmp_path), "application/zip"))])
    assert upload.status_code == 303 and upload.headers["location"] == "/exports"
    page = client.get("/exports")
    assert "2 profile(s) installed (register-example, statistics-example)" in page.text
    assert "3 code table(s) written" in page.text
    assert "needs your own <strong>property_code</strong>" in page.text
    assert sorted(p.name for p in state.config.exports_dir.iterdir()) == sorted(
        p.name for p in EXAMPLES.iterdir())

    not_yet = client.post("/exports/preview", data={
        "csrf": csrf, "profile": "statistics-example", "month": month})
    assert not_yet.status_code == 400 and "still needs your own property_code" in not_yet.text
    assert client.post("/exports/value", data={
        "csrf": csrf, "profile": "statistics-example", "name": "property_code",
        "value": " "}).status_code == 400
    saved = client.post("/exports/value", data={
        "csrf": csrf, "profile": "statistics-example", "name": "property_code",
        "value": "MY-CODE-7"})
    assert saved.status_code == 303
    page = client.get("/exports")
    assert "property_code saved in profile statistics-example" in page.text
    assert "needs your own" not in page.text
    download = client.post("/exports/download", data={
        "csrf": csrf, "profile": "statistics-example", "month": month})
    assert json.loads(download.content)[0]["property"] == "MY-CODE-7"

    files = [("files", (p.name, p.read_bytes(), "text/plain")) for p in sorted(EXAMPLES.iterdir())]
    again = client.post("/exports/install", data={"csrf": csrf}, files=files)
    assert again.status_code == 303
    page = client.get("/exports")
    assert "Kept as they are, because yours differ from the upload: statistics-example" in \
        page.text and "1 profile(s) already there (register-example)" in page.text
    replaced = client.post("/exports/install", data={"csrf": csrf, "replace": "true"},
                           files=files)
    assert replaced.status_code == 303
    assert "1 profile(s) replaced (statistics-example)" in client.get("/exports").text
    kept = client.post("/exports/download", data={
        "csrf": csrf, "profile": "statistics-example", "month": month})
    assert json.loads(kept.content)[0]["property"] == "MY-CODE-7", "the code is carried over"

    for name, data, why in (
        ("notes.txt", b"hello", "not a usable file name"),
        ("broken.toml", b'records = "nonsense"\n', "invalid export profile broken.toml"),
        ("evil.zip", b"PK\x03\x04 not a zip", "cannot read the zip file"),
    ):
        refused = client.post("/exports/install", data={"csrf": csrf},
                              files=[("files", (name, data, "application/octet-stream"))])
        assert refused.status_code == 400 and why in refused.text, name
    assert not (state.config.exports_dir / "broken.toml").exists()
    assert client.post("/exports/install", files=files).status_code == 403, "CSRF"
    assert client.post("/exports/value", data={
        "csrf": csrf, "profile": "../x", "name": "a", "value": "b"}).status_code == 400
    client.cookies.clear()
    assert client.post("/exports/install", data={"csrf": csrf}, files=files).status_code in (
        303, 403)
    assert client.get("/exports").status_code == 303


def test_the_thread_says_what_became_of_each_attachment(web) -> None:
    client, state, backend, _ = web
    sent = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
    backend.threads["1"].append(
        Message(backend="fake", id="m2", reservation_id="1", sender=Sender.guest, sent_at=sent,
                body="and my partner's", attachments=[Attachment(
                    backend="fake", message_id="m2",
                    url="https://files.example.invalid/secret-path?signature=abc")]))
    csrf = login(client)
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    assert "The <a href=\"/documents\">Documents</a> page says which and why" in \
        client.get("/").text

    page = client.get("/messages/HMSYNTH001").text
    assert "stored as document 1" in page and 'href="/documents/1/view"' in page
    assert "could not be downloaded: expired" in page
    assert "Download the 1 attachment(s) not stored yet" in page
    assert "secret-path" not in page and "signature" not in page, "links are never shown"
    listing = client.get("/documents").text
    assert "Attachments that could not be downloaded" in listing and "expired" in listing
    assert 'href="/messages/HMSYNTH001"' in listing and "secret-path" not in listing

    backend.blobs[("m2", 0)] = JPG  # the platform hands the picture out again
    fetched = client.post("/messages/HMSYNTH001/attachments", data={"csrf": csrf})
    assert fetched.status_code == 303 and fetched.headers["location"] == "/messages/HMSYNTH001"
    page = client.get("/messages/HMSYNTH001").text
    assert "1 attachment(s) stored, 0 already there, 0 could not be downloaded." in page
    assert "stored as document 2" in page and "Look for attachments again" in page
    assert "Attachments that could not be downloaded" not in client.get("/documents").text
    assert client.get("/documents/2/view").content == JPG

    assert client.post("/messages/HMSYNTH001/attachments").status_code == 403, "CSRF"
    assert client.post("/messages/NOPE/attachments", data={"csrf": csrf}).status_code == 400


def test_pictures_of_an_older_stay_can_be_fetched_from_its_thread(web) -> None:
    from rentalkit.services import messages

    client, state, backend, _ = web
    past = state.config.today() - timedelta(days=200)
    backend.reservations.append(make_reservation(
        "4", "HMSYNTH004", arrival=past, departure=past + timedelta(days=3)))
    backend.threads["4"] = [
        Message(backend="fake", id="old1", reservation_id="4", sender=Sender.guest,
                sent_at=datetime(2026, 5, 1, 10, 0, tzinfo=UTC), body="our passports",
                attachments=[Attachment(backend="fake", message_id="old1", inline_data=JPG)]),
        Message(backend="fake", id="old2", reservation_id="4", sender=Sender.host,
                sent_at=datetime(2026, 5, 1, 11, 0, tzinfo=UTC), body="thank you"),
    ]
    backend.threads["1"] = [backend.threads["1"][0].model_copy(update={"attachments": []})]
    csrf = login(client)
    store = state.open_store()
    messages.sync_messages(backend, store, today=state.config.today(), back_days=365)
    store.close()

    page = client.get("/messages/HMSYNTH004").text
    assert "not downloaded, because this stay is outside the days the sync covers" in page
    assert "Download the 1 attachment(s) not stored yet" in page
    assert "1 attachment(s) of stays outside the days the sync covers" in \
        client.get("/documents").text
    assert client.post("/messages/HMSYNTH004/attachments",
                       data={"csrf": csrf}).status_code == 303
    page = client.get("/messages/HMSYNTH004").text
    assert "1 attachment(s) stored" in page and "stored as document 1" in page

    nothing = client.post("/messages/HMSYNTH001/attachments", data={"csrf": csrf})
    assert nothing.status_code == 303
    assert "fake reports no attachment in this conversation" in \
        client.get("/messages/HMSYNTH001").text


def test_no_attachment_button_without_attachment_support(tmp_path) -> None:
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates", exports_dir=tmp_path / "exports")
    secrets = MemorySecrets()
    set_password(secrets, PASSWORD)
    backend = FakeBackend(attachments=False)
    arrival = config.today() + timedelta(days=5)
    backend.reservations = [make_reservation("1", "HMSYNTH001", arrival=arrival,
                                             departure=arrival + timedelta(days=2))]
    backend.threads["1"] = [Message(backend="fake", id="m1", reservation_id="1",
                                    sender=Sender.guest, body="hello",
                                    sent_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC))]
    client = TestClient(create_app(WebState(config, secrets, backend)), follow_redirects=False)
    csrf = login(client)
    client.post("/sync", data={"csrf": csrf})
    page = client.get("/messages/HMSYNTH001").text
    assert "/attachments" not in page
    assert "fake does not pass on the pictures guests send" in page
    refused = client.post("/messages/HMSYNTH001/attachments", data={"csrf": csrf})
    assert refused.status_code == 501 and "not supported by fake" in refused.text
    assert "Try all of them again" not in client.get("/documents").text
    assert client.post("/documents/retry", data={"csrf": csrf}).status_code == 501


def test_missed_pictures_are_tried_again_or_put_aside_on_the_documents_page(web) -> None:
    client, state, backend, _ = web
    for name in ("m2", "m3"):
        backend.threads["1"].append(
            Message(backend="fake", id=name, reservation_id="1", sender=Sender.guest,
                    sent_at=datetime(2026, 12, 1, 11, 0, tzinfo=UTC), body="one more",
                    attachments=[Attachment(
                        backend="fake", message_id=name,
                        url=f"https://files.example.invalid/secret-path/{name}?signature=abc")]))
    csrf = login(client)
    assert client.post("/sync", data={"csrf": csrf}).status_code == 303
    listing = client.get("/documents").text
    assert "Try all of them again" in listing and listing.count(">Dealt with</button>") == 2
    assert "secret-path" not in listing and "signature" not in listing

    backend.blobs[("m2", 0)] = JPG  # the platform hands this one out again
    again = client.post("/documents/retry", data={"csrf": csrf})
    assert again.status_code == 303 and again.headers["location"] == "/documents"
    listing = client.get("/documents").text
    assert "1 attachment(s) stored, 0 already there, 1 could not be downloaded." in listing
    assert listing.count(">Dealt with</button>") == 1

    aside = client.post("/documents/dismiss",
                        data={"csrf": csrf, "key": "HMSYNTH001", "message": "m3"})
    assert aside.status_code == 303
    listing = client.get("/documents").text
    assert "1 attachment(s) marked as dealt with" in listing
    assert "Attachments that could not be downloaded" not in listing
    assert "you marked it as dealt with" in client.get("/messages/HMSYNTH001").text
    assert "could not be downloaded" not in client.get("/").text

    assert client.post("/documents/retry").status_code == 403, "CSRF"
    assert client.post("/documents/dismiss", data={"key": "HMSYNTH001"}).status_code == 403
    state.sync_lock.acquire()
    try:
        client.post("/documents/retry", data={"csrf": csrf})
    finally:
        state.sync_lock.release()
    assert "A sync is running" in client.get("/documents").text


def test_pictures_that_wait_are_counted_on_the_overview(web, monkeypatch) -> None:
    from rentalkit.errors import BackendError

    client, state, backend, _ = web

    def down(attachment: Attachment) -> bytes:
        raise BackendError("network error downloading an attachment (ConnectTimeout)")

    monkeypatch.setattr(backend, "fetch_attachment", down)
    csrf = login(client)
    client.post("/sync", data={"csrf": csrf})
    assert "1 attachment(s) are waiting to be downloaded" in client.get("/").text
    assert "1 attachment(s) are waiting to be downloaded" in client.get("/documents").text
    page = client.get("/messages/HMSYNTH001").text
    assert "not downloaded yet (last try: network error downloading an attachment" in page


@pytest.mark.filterwarnings("ignore::UserWarning")
def test_a_picture_browsers_do_not_draw_is_shown_as_a_jpeg(web) -> None:
    image = pytest.importorskip("PIL.Image")
    import io

    from rentalkit.services import documents

    client, state, backend, _ = web
    buffer = io.BytesIO()
    image.new("RGB", (40, 30), (30, 90, 200)).save(buffer, format="TIFF")
    tiff = buffer.getvalue()
    backend.threads["1"] = [backend.threads["1"][0].model_copy(update={
        "attachments": [Attachment(backend="fake", message_id="m1", inline_data=tiff)]})]
    csrf = login(client)
    client.post("/sync", data={"csrf": csrf})

    shown = client.get("/documents/1/view")
    assert shown.headers["content-type"] == "image/jpeg" and shown.content[:3] == b"\xff\xd8\xff"
    assert shown.headers["content-disposition"] == 'inline; filename="document-1.jpg"'
    original = client.get("/documents/1/view?original=1")
    assert original.content == tiff
    assert original.headers["content-disposition"] == 'attachment; filename="document-1.tif"'
    thumbnail = '<img src="/documents/1/view"' in client.get("/messages/HMSYNTH001").text
    assert thumbnail == documents.can_convert()


def test_a_video_is_offered_as_a_download(web) -> None:
    client, state, backend, _ = web
    clip = (24).to_bytes(4, "big") + b"ftypmp42\x00\x00\x00\x00isommp42" + b"\x00" * 40
    backend.threads["1"] = [backend.threads["1"][0].model_copy(update={
        "attachments": [Attachment(backend="fake", message_id="m1", inline_data=clip)]})]
    csrf = login(client)
    client.post("/sync", data={"csrf": csrf})
    page = client.get("/messages/HMSYNTH001").text
    assert "document 1 (mp4)" in page and '<img src="/documents/1/view"' not in page
    served = client.get("/documents/1/view")
    assert served.headers["content-disposition"] == 'attachment; filename="document-1.mp4"'
    assert served.headers["content-type"] == "application/octet-stream"
