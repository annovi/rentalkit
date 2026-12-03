"""A head count is called a head count, an erased guest an erased guest.

Both are an entry without personal data: a nationality and perhaps a region. A head
count never held more; an erased guest did, until the purge emptied it. What tells them
apart is the record every purge leaves in the audit log, with the ids it emptied. All
data here is synthetic.
"""

from __future__ import annotations

import re
import shutil
from datetime import date

import pytest

from rentalkit import cli
from rentalkit.config import Config, load_config
from rentalkit.errors import RentalkitError
from rentalkit.models import Guest
from rentalkit.secrets import MemorySecrets
from rentalkit.services import exports
from rentalkit.services import guests as guest_service
from rentalkit.services.documents import Vault
from rentalkit.store import Store
from tests.fakes import make_reservation
from tests.unit.exports_harness import EXAMPLES, browser, command_line, flat, run

ADA = Guest(surname="EXAMPLE", given_names="ADA", sex="F", birth_date=date(1985, 5, 5),
            birth_country="FRA", birth_place="Springfield", nationality="FRA",
            document_type="passport", document_number="C01X00T47", document_country="FRA")
COUNTED = Guest(nationality="DEU")  # one person of a head count
STAY = "HMSYNTH001"  # 10 to 14 March 2027
LONG_AFTER = date(2027, 6, 1)
ERASED, HEAD_COUNT = "personal data erased", "head count"


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


@pytest.fixture
def stay(store, vault) -> list[int]:
    """One stay with a guest who has all her data and one more person as a head count.
    Gives the ids of the two."""
    store.upsert_reservations([make_reservation("1", STAY, adults=2)])
    return [guest_service.save_guest(store, vault, STAY, guest) for guest in (ADA, COUNTED)]


def erase(store: Store, vault: Vault) -> None:
    guest_service.purge(store, vault, older_than_days=30, apply=True, today=LONG_AFTER)


def badges(page: str) -> list[str]:
    """The badge next to each guest on the page of a stay."""
    return re.findall(r'<h2>Guest \d+[^<]*<span class="badge[^"]*">([^<]+)</span>', page)


def test_the_record_of_the_purge_tells_an_erased_guest_from_a_head_count(
        store, vault, stay) -> None:
    ada, counted = guest_service.entries(store, vault, STAY)
    assert not ada.guest.anonymous and not ada.erased
    assert counted.guest.anonymous and not counted.erased, "nothing was erased so far"
    assert guest_service.erased_ids(store) == set()

    erase(store, vault)
    ada, counted = guest_service.entries(store, vault, STAY)
    assert ada.guest.anonymous and ada.erased
    assert counted.guest.anonymous and not counted.erased, \
        "the purge passed it over: it held nothing to erase"
    assert guest_service.erased_ids(store) == {stay[0]}

    # The same entries as an export and the page of the stay get them.
    [found] = guest_service.stays(store, vault, date(2027, 3, 1), date(2027, 3, 31))
    assert [entry.erased for entry in found.entries] == [True, False]

    # Typed in again, the guest holds personal data and is no erased entry any more.
    guest_service.save_guest(store, vault, STAY, ADA, guest_id=stay[0])
    assert not guest_service.entries(store, vault, STAY)[0].erased


def test_a_guest_erased_by_an_earlier_version_is_still_known_as_erased(store, vault) -> None:
    # What an earlier version left behind: the emptied entry, and the record of its
    # purge. Nothing else is stored about it, and nothing has to be added.
    store.upsert_reservations([make_reservation("1", STAY, adults=2)])
    old = guest_service.save_guest(store, vault, STAY, ADA.statistics_only())
    counted = guest_service.save_guest(store, vault, STAY, COUNTED)
    store.audit("", "guests.purge", {"older_than_days": 90, "guest_ids": [old]})
    assert [entry.erased for entry in guest_service.entries(store, vault, STAY)] == [True, False]

    # However many purges came after it, and whatever else a record holds.
    for number in range(1001):
        store.audit("", "guests.purge", {"older_than_days": 90, "guest_ids": [10_000 + number]})
    store.audit("", "guests.purge", {"older_than_days": 90})
    store.audit("", "guests.purge", {"older_than_days": 90, "guest_ids": "all"})
    assert [entry.erased for entry in guest_service.entries(store, vault, STAY)] == [True, False]
    assert {old, 10_000, 11_000} <= guest_service.erased_ids(store)
    assert counted not in guest_service.erased_ids(store)
    assert len(store.audit_actions("guests.purge")) == 1000, "the newest, unless all are asked"


def test_a_purge_that_stops_at_an_entry_it_cannot_read_notes_what_it_erased(
        store, vault, stay, tmp_path) -> None:
    # A later stay whose guest was sealed with another key: the purge reaches it after
    # it has emptied the guest of the first stay, and stops there.
    store.upsert_reservations([make_reservation("2", "HMSYNTH002", adults=1)])
    guest_service.save_guest(store, Vault(tmp_path / "other", MemorySecrets()),
                             "HMSYNTH002", ADA)
    with pytest.raises(RentalkitError, match="cannot decrypt the guest record"):
        erase(store, vault)

    ada, counted = guest_service.entries(store, vault, STAY)
    assert ada.guest.anonymous and ada.erased, "erased before the run stopped, and on record"
    assert counted.guest.anonymous and not counted.erased
    [record] = store.audit_actions("guests.purge")
    assert record["detail"] == {"older_than_days": 30, "guest_ids": [stay[0]]}

    # A dry run, and a run that finds nothing to erase, leave no record.
    assert guest_service.purge(store, vault, older_than_days=30, apply=False,
                               today=date(2027, 3, 20)) == []
    assert len(store.audit_actions("guests.purge")) == 1


def test_guests_show_calls_a_head_count_a_head_count(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(Config, "today", lambda self: LONG_AFTER)
    command_line(tmp_path, monkeypatch, [make_reservation("1", STAY, adults=3)],
                 [(STAY, ADA)])
    added = run("guests", "add", STAY, "--nationality", "DE", "--count", "2")
    assert added.exit_code == 0, added.output
    shown = flat(run("guests", "show", STAY).output)
    assert shown.count(HEAD_COUNT) == 2 and ERASED not in shown, \
        "two people were counted a moment ago: nothing was erased"
    assert shown.count("reviewed") == 1, "the guest with her data keeps her own state"

    # Saving a head count again leaves it a head count.
    assert run("guests", "edit", STAY, "3", "--region", "N1").exit_code == 0
    assert flat(run("guests", "show", STAY).output).count(HEAD_COUNT) == 2

    purged = run("guests", "purge", "--older-than", "30", "--apply")
    assert "Erased the personal data of 1 guest(s)" in purged.output
    shown = flat(run("guests", "show", STAY).output)
    assert shown.count(ERASED) == 1 and shown.count(HEAD_COUNT) == 2
    assert "EXAMPLE" not in shown


def test_the_page_of_a_stay_shows_the_same_two_badges(tmp_path, monkeypatch) -> None:
    web = browser(tmp_path, monkeypatch, [make_reservation("1", STAY, adults=3)],
                  [(STAY, ADA)])
    added = web.post(f"/guests/{STAY}/add", nationality="DE", count="2")
    assert added.status_code == 303
    assert badges(web.client.get(f"/guests/{STAY}").text) == ["checked", HEAD_COUNT, HEAD_COUNT]

    store = Store(web.state.config.db_path)
    try:
        erase(store, web.state.vault)
    finally:
        store.close()
    page = web.client.get(f"/guests/{STAY}").text
    assert badges(page) == [ERASED, HEAD_COUNT, HEAD_COUNT]
    assert "EXAMPLE" not in page


def test_a_per_guest_file_says_which_of_the_two_it_met(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(Config, "today", lambda self: LONG_AFTER)
    base = command_line(tmp_path, monkeypatch, [
        make_reservation("1", STAY, adults=1),
        make_reservation("2", "HMSYNTH002", adults=1, arrival=date(2027, 3, 10),
                         departure=date(2027, 3, 12)),
    ], [(STAY, ADA), ("HMSYNTH002", COUNTED)])
    shutil.copytree(EXAMPLES, base / "exports")
    day = ("export", "run", "register-example", "--date", "2027-03-10")

    counted = flat(run(*day, "--partial").output)
    assert ("left out: HMSYNTH002: guest 1 is a head count: this file needs the guest's own "
            "data") in counted
    assert "erased" not in counted and "Wrote 1 record(s) for 1 reservation(s)" in counted

    assert run("guests", "purge", "--older-than", "30", "--apply").exit_code == 0
    erased = flat(run(*day).output)
    assert f"left out: {STAY}: guest 1: the personal data was already erased" in erased
    assert "left out: HMSYNTH002: guest 1 is a head count" in erased

    # A file by origin counts both, as before.
    config = load_config()
    store = Store(config.db_path)
    try:
        statistics = exports.get_profile(config.exports_dir, "statistics-example")
        vault = Vault(config.docs_dir, cli.default_secrets())
        result = exports.run_export(statistics, store, vault,
                                    start=date(2027, 3, 10), end=date(2027, 3, 10))
    finally:
        store.close()
    assert result.complete and result.records == 2
