"""Guest register: encrypted records, proposals from documents, origins, erasure."""

from __future__ import annotations

from datetime import date

import pytest

from rentalkit.errors import RentalkitError
from rentalkit.models import Guest
from rentalkit.services import documents
from rentalkit.services import guests as guest_service
from rentalkit.services.documents import Vault
from rentalkit.services.guests import origin_groups
from rentalkit.services.idscan import Identity
from tests.fakes import JPG, PNG, make_reservation

ADA = Guest(surname="EXAMPLE", given_names="ADA", sex="F", birth_date=date(1985, 5, 5),
            nationality="DEU", document_type="passport", document_number="C01X00T47",
            document_country="DEU")
BEN = Guest(surname="EXAMPLE", given_names="BEN", sex="M", birth_date=date(1983, 3, 3),
            nationality="DEU", document_type="id_card", document_number="T22000129")


def identity(guest: Guest, kind: str = "mrz") -> Identity:
    return Identity(guest=guest, kind=kind, verified=True,
                    person_key=guest.birth_date.isoformat())


@pytest.fixture
def vault(tmp_path, secrets) -> Vault:
    return Vault(tmp_path / "docs", secrets)


@pytest.fixture
def reservation(store):
    res = make_reservation("1", "HMSYNTH001", adults=2)
    store.upsert_reservations([res])
    return res


def reader_for(mapping: dict[bytes, list[Identity]]):
    """A reader that knows which people are in which file."""
    return lambda data, ext: mapping[data]


def test_records_are_encrypted_at_rest_and_keep_their_order(store, vault, reservation) -> None:
    first = guest_service.save_guest(store, vault, reservation.key, ADA)
    second = guest_service.save_guest(store, vault, reservation.key, BEN)
    raw = store._db.execute("SELECT data FROM guests").fetchall()
    assert all("EXAMPLE" not in row["data"] and "C01X00T47" not in row["data"] for row in raw)

    listed = guest_service.entries(store, vault, reservation.key)
    assert [e.guest.given_names for e in listed] == ["ADA", "BEN"]
    assert all(e.confirmed and e.source == "manual" for e in listed)

    guest_service.make_lead(store, reservation.key, second)
    assert guest_service.entries(store, vault, reservation.key)[0].guest.given_names == "BEN"

    changed = ADA.model_copy(update={"birth_place": "SPRINGFIELD"})
    guest_service.save_guest(store, vault, reservation.key, changed, guest_id=first)
    assert guest_service.entries(store, vault, reservation.key)[1].guest.birth_place \
        == "SPRINGFIELD"

    guest_service.remove_guest(store, reservation.key, first)
    assert len(guest_service.entries(store, vault, reservation.key)) == 1
    with pytest.raises(RentalkitError, match="no guest with id"):
        guest_service.remove_guest(store, "OTHER", second)


def test_a_wrong_key_cannot_read_the_register(store, vault, reservation, tmp_path) -> None:
    guest_service.save_guest(store, vault, reservation.key, ADA)
    from rentalkit.secrets import MemorySecrets

    stranger = Vault(tmp_path / "docs", MemorySecrets())
    stranger.encrypt_text("x")  # gives the stranger a key of their own
    with pytest.raises(RentalkitError, match="cannot decrypt the guest record"):
        guest_service.entries(store, stranger, reservation.key)


def test_documents_become_proposals_to_check(store, vault, reservation) -> None:
    documents.add_document(store, vault, reservation, PNG)
    documents.add_document(store, vault, reservation, JPG)
    reader = reader_for({PNG: [identity(ADA)], JPG: [identity(BEN, "licence")]})

    result = guest_service.scan_documents(store, vault, reader)
    assert (result.documents, result.recognised, result.guests_added) == (2, 2, 2)
    assert "EXAMPLE" not in result.summary(), "the summary is safe for a log"
    listed = guest_service.entries(store, vault, reservation.key)
    assert [e.guest.given_names for e in listed] == ["ADA", "BEN"]
    assert all(not e.confirmed and e.source == "scan" for e in listed)
    assert [store.document_scan(d.sha256, reservation.key) for d in store.documents()] == [
        "mrz", "licence"]

    again = guest_service.scan_documents(store, vault, reader)
    assert again.documents == 0, "a document is read once"
    assert guest_service.confirm_all(store, reservation.key) == 2


def test_a_second_document_fills_gaps_and_never_touches_a_checked_guest(
    store, vault, reservation
) -> None:
    documents.add_document(store, vault, reservation, PNG)
    documents.add_document(store, vault, reservation, JPG)
    passport = ADA.model_copy(update={"birth_place": ""})
    licence = Guest(surname="WRONGLY READ", given_names="ADA", birth_date=ADA.birth_date,
                    birth_place="SPRINGFIELD", document_type="driving_licence",
                    document_number="B072RRE2I55")
    reader = reader_for({PNG: [identity(passport)], JPG: [identity(licence, "licence")]})

    result = guest_service.scan_documents(store, vault, reader)
    assert (result.guests_added, result.guests_completed) == (1, 1), "same birth date = same person"
    [entry] = guest_service.entries(store, vault, reservation.key)
    assert entry.guest.birth_place == "SPRINGFIELD", "the gap was filled"
    assert entry.guest.surname == "EXAMPLE" and entry.guest.document_type == "passport", \
        "what was already there was not replaced"

    guest_service.save_guest(store, vault, reservation.key,
                             entry.guest.model_copy(update={"birth_place": "RIVERTON"}),
                             guest_id=entry.id)
    guest_service.scan_documents(store, vault, reader, rescan=True)
    [entry] = guest_service.entries(store, vault, reservation.key)
    assert entry.guest.birth_place == "RIVERTON" and entry.confirmed


def test_unreadable_documents_are_counted_not_fatal(store, vault, reservation) -> None:
    documents.add_document(store, vault, reservation, PNG)
    documents.add_document(store, vault, reservation, JPG)

    def reader(data: bytes, ext: str) -> list[Identity]:
        if data == PNG:
            raise RentalkitError("cannot open this .png file as an image")
        return []

    result = guest_service.scan_documents(store, vault, reader)
    assert (result.failed, result.nothing_found, result.guests_added) == (1, 1, 0)
    assert result.notes == ["cannot open this .png file as an image"]
    assert sorted(store.document_scan(d.sha256, reservation.key)
                  for d in store.documents()) == ["failed", "none"]


def test_manual_upload_is_stored_once_and_only_pictures_are_taken(
    store, vault, reservation
) -> None:
    doc, new = documents.add_document(store, vault, reservation, PNG)
    same, again = documents.add_document(store, vault, reservation, PNG)
    assert new and not again and doc.id == same.id and doc.backend == "manual"
    assert vault.read(doc.path) == PNG
    assert (vault.root / doc.path).read_bytes() != PNG, "encrypted on disk"
    for bad, why in ((b"", "empty"), (b"<html>", "not a picture")):
        with pytest.raises(RentalkitError, match=why):
            documents.add_document(store, vault, reservation, bad)


def test_origins() -> None:
    booking = make_reservation(adults=2, children=1, country="DE")
    german, french = Guest(nationality="DEU"), Guest(nationality="FRA")
    local = Guest(nationality="FRA", residence_region="N1")

    groups, assumed, problems = origin_groups(booking, [german, german, german])
    assert [(g.code, g.persons) for g in groups] == [("DEU", 3)] and not assumed and not problems

    groups, assumed, problems = origin_groups(booking, [german])
    assert [(g.code, g.persons) for g in groups] == [("DEU", 3)] and assumed == 2, \
        "the rest of the party is assumed to come from the same place"

    groups, assumed, problems = origin_groups(booking, [german, french])
    assert assumed == 0 and "different origins" in problems[0], "never guessed when they differ"

    groups, assumed, problems = origin_groups(booking, [])
    assert [(g.code, g.persons) for g in groups] == [("DEU", 3)] and assumed == 3, \
        "with nobody registered the country on the booking is used"

    groups, _, problems = origin_groups(booking, [local, local, french], home_country="FRA")
    assert [(g.code, g.persons) for g in groups] == [("FRA", 1), ("N1", 2)]
    assert "no residence region" in problems[0], "a guest from the home country needs one"

    _, _, problems = origin_groups(booking, [], home_country="DEU")
    assert "residence region is needed" in problems[0]
    _, _, problems = origin_groups(make_reservation(country=None), [])
    assert "carries no country" in problems[0]
    _, _, problems = origin_groups(booking, [Guest(surname="X")])
    assert "without a nationality" in problems[0]


def test_stays_of_a_month(store, vault) -> None:
    march = make_reservation("1", "HMSYNTH001", arrival=date(2027, 3, 10),
                             departure=date(2027, 3, 14))
    april = make_reservation("2", "HMSYNTH002", arrival=date(2027, 4, 2),
                             departure=date(2027, 4, 5))
    store.upsert_reservations([march, april])
    guest_service.save_guest(store, vault, march.key, ADA)
    [stay] = guest_service.stays(store, vault, date(2027, 3, 1), date(2027, 3, 31))
    assert stay.reservation.key == "HMSYNTH001" and stay.expected == 2
    assert len(stay.entries) == 1 and stay.assumed == 1 and stay.unconfirmed == 0


def test_erasing_past_guests_keeps_only_what_statistics_need(store, vault, reservation) -> None:
    guest_service.save_guest(store, vault, reservation.key, ADA)
    after_stay = date(2027, 3, 14)

    assert guest_service.purge(store, vault, older_than_days=30, apply=True,
                               today=date(2027, 3, 20)) == []
    listed = guest_service.purge(store, vault, older_than_days=30, apply=False,
                                 today=date(2027, 5, 1))
    assert len(listed) == 1
    assert not guest_service.entries(store, vault, reservation.key)[0].guest.anonymous

    guest_service.purge(store, vault, older_than_days=30, apply=True, today=date(2027, 5, 1))
    [entry] = guest_service.entries(store, vault, reservation.key)
    assert entry.guest.anonymous and entry.guest.nationality == "DEU"
    assert entry.guest.surname == "" and entry.guest.document_number == ""
    assert store.audit_log()[0]["action"] == "guests.purge"
    assert "EXAMPLE" not in str(store.audit_log()), "the audit log holds ids only"
    assert guest_service.purge(store, vault, older_than_days=30, apply=True,
                               today=date(2027, 6, 1)) == [], "already erased"
    with pytest.raises(RentalkitError, match="at least 1 day"):
        guest_service.purge(store, vault, older_than_days=0, apply=True, today=after_stay)
