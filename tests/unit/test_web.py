"""Web interface: login, CSRF, two-step writes, escaping of guest text, document access."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from rentalkit.config import Config
from rentalkit.models import Attachment, Message, Sender
from rentalkit.secrets import MemorySecrets
from rentalkit.web import WebState, create_app, set_password
from rentalkit.web.auth import hash_password, verify_password
from tests.fakes import PNG, FakeBackend, make_reservation

PASSWORD = "correct horse battery"
HOSTILE = "<script>alert('x')</script> Here is my ID"


@pytest.fixture
def web(tmp_path):
    config = Config(docs_dir=tmp_path / "docs", db_path=tmp_path / "db" / "r.db",
                    templates_dir=tmp_path / "templates")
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
                 "/invoices/export?start=2027-01-01&end=2027-12-31"):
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
