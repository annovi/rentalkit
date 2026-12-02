"""Reading identity documents: machine-readable zones, driving licences, labelled fields.

Every document here is invented. The text recogniser itself is not run: the parsers get
text, and the orchestration test replaces the recogniser with canned output.
"""

from __future__ import annotations

import io
from datetime import date

import pytest

from rentalkit.countries import country_name, to_alpha3
from rentalkit.errors import RentalkitError
from rentalkit.models import Guest
from rentalkit.services import idscan
from rentalkit.services.idscan import check_digit, parse_birth_place, parse_licence, parse_mrz

TODAY = date(2027, 3, 1)


def digit(text: str) -> str:
    return str(check_digit(text))


def passport(surname: str, given: str, number: str, nationality: str, birth: str, sex: str,
             expiry: str) -> str:
    """A two-line passport zone (2 x 44) with correct check digits."""
    number = number.ljust(9, "<")
    top = f"P<{nationality}{surname}<<{given.replace(' ', '<')}".ljust(44, "<")
    personal = "<" * 14
    body = (f"{number}{digit(number)}{nationality}{birth}{digit(birth)}{sex}{expiry}"
            f"{digit(expiry)}{personal}{digit(personal)}")
    composite = digit(body[0:10] + body[13:20] + body[21:43])
    return f"{top}\n{body}{composite}"


def card(surname: str, given: str, number: str, nationality: str, birth: str, sex: str,
         expiry: str) -> str:
    """A three-line card zone (3 x 30) with correct check digits."""
    number = number.ljust(9, "<")
    top = f"I<{nationality}{number}{digit(number)}".ljust(30, "<")
    middle = f"{birth}{digit(birth)}{sex}{expiry}{digit(expiry)}{nationality}".ljust(29, "<")
    middle += digit(top[5:30] + middle[0:7] + middle[8:15] + middle[18:29])
    names = f"{surname}<<{given.replace(' ', '<')}".ljust(30, "<")
    return f"{top}\n{middle}\n{names}"


def test_country_codes() -> None:
    assert to_alpha3("de") == "DEU" and to_alpha3("DEU") == "DEU" and to_alpha3("D<<") == "DEU"
    assert to_alpha3("GBD") == "GBR" and to_alpha3("RKS") == "XKX" and to_alpha3("") == ""
    assert to_alpha3("XXA") == "XXA", "stateless, as travel documents write it"
    assert country_name("NLD") == "Netherlands" and country_name("ZZZ") == "ZZZ"
    with pytest.raises(ValueError, match="unknown country"):
        to_alpha3("Utopia")


def test_check_digit_follows_the_standard() -> None:
    # The specimen of ICAO Doc 9303.
    assert check_digit("L898902C3") == 6
    assert check_digit("740812") == 2
    assert check_digit("120415") == 9
    assert check_digit("<<<<<<<<<<<<<<") == 0


def test_passport_zone() -> None:
    [found] = parse_mrz(passport("MUSTERFRAU", "ERIKA ANNA", "C01X00T47", "NLD", "640812",
                                 "F", "311031"), today=TODAY)
    guest = found.guest
    assert (guest.surname, guest.given_names) == ("MUSTERFRAU", "ERIKA ANNA")
    assert guest.birth_date == date(1964, 8, 12) and guest.sex == "F"
    assert guest.nationality == "NLD" and guest.document_country == "NLD"
    assert guest.document_type == "passport" and guest.document_number == "C01X00T47"
    assert guest.document_expiry == date(2031, 10, 31)
    assert guest.birth_place == "", "the zone does not carry a place of birth"
    assert found.kind == "mrz" and found.verified and found.person_key == "1964-08-12"


def test_the_standard_specimen_keeps_its_identity_without_a_known_country() -> None:
    text = ("P<UTOERIKSSON<<ANNA<MARIA<<<<<<<<<<<<<<<<<<<\n"
            "L898902C36UTO7408122F1204159ZE184226B<<<<<10")
    [found] = parse_mrz(text, today=TODAY)
    assert found.guest.surname == "ERIKSSON" and found.guest.given_names == "ANNA MARIA"
    assert found.guest.nationality == "", "UTO is not a country: left for the reviewer"
    assert not found.verified


def test_card_zone_and_german_style_codes() -> None:
    [found] = parse_mrz(card("MUSTERMANN", "MAX", "T22000129", "D<<", "900101", "M", "300101"),
                        today=TODAY)
    guest = found.guest
    assert (guest.surname, guest.given_names, guest.sex) == ("MUSTERMANN", "MAX", "M")
    assert guest.nationality == "DEU" and guest.document_country == "DEU"
    assert guest.document_type == "id_card" and guest.document_number == "T22000129"
    assert guest.birth_date == date(1990, 1, 1) and found.verified


def test_a_birth_year_is_never_in_the_future() -> None:
    [child] = parse_mrz(passport("EXAMPLE", "KIM", "X1234567", "FRA", "210505", "F", "310505"),
                        today=TODAY)
    [elder] = parse_mrz(passport("EXAMPLE", "LEE", "X1234568", "FRA", "350505", "M", "310505"),
                        today=TODAY)
    assert child.guest.birth_date == date(2021, 5, 5)
    assert elder.guest.birth_date == date(1935, 5, 5)


def test_recogniser_confusions_are_repaired_only_where_a_digit_must_be() -> None:
    clean = passport("OLSON", "BO", "AB1234567", "SWE", "800101", "M", "300101")
    top, low = clean.splitlines()
    # O for 0 and I for 1 inside the birth date.
    noisy = low[:13] + low[13:19].replace("0", "O").replace("1", "I") + low[19:]
    [found] = parse_mrz(f"{top}\n{noisy}", today=TODAY)
    assert found.guest.birth_date == date(1980, 1, 1)
    assert found.guest.surname == "OLSON", "letters of a name are not turned into digits"


def test_a_wrong_check_digit_is_not_accepted() -> None:
    top, low = passport("OLSON", "BO", "AB1234567", "SWE", "800101", "M", "300101").splitlines()
    tampered = low[:13] + "800102" + low[19:]
    assert parse_mrz(f"{top}\n{tampered}", today=TODAY) == []
    assert parse_mrz("JUST SOME PRINTED TEXT ON A PAGE WITH 123456 NUMBERS\n" * 3,
                     today=TODAY) == []


def test_a_wrong_document_number_is_kept_but_flagged() -> None:
    top, low = passport("OLSON", "BO", "AB1234567", "SWE", "800101", "M", "300101").splitlines()
    misread = "AB1234568" + low[9:]
    [found] = parse_mrz(f"{top}\n{misread}", today=TODAY)
    assert found.guest.document_number == "AB1234568" and not found.verified


def test_two_people_on_one_page_and_one_person_read_twice() -> None:
    first = passport("OLSON", "BO", "AB1234567", "SWE", "800101", "M", "300101")
    second = passport("OLSON", "IDA", "AB7654321", "SWE", "820202", "F", "300101")
    found = parse_mrz(f"{first}\n{second}\n{first}", today=TODAY)
    assert sorted(i.guest.given_names for i in found) == ["BO", "IDA"]


def test_driving_licence_fields() -> None:
    text = """FÜHRERSCHEIN BUNDESREPUBLIK DEUTSCHLAND
    1. Mustermann
    2. Erika
    3. 12.08.1964 Berlin
    4a. 01.01.2015 4c. Landratsamt
    4b. 01.01.2030
    5. B072RRE2I55
    9. B"""
    found = parse_licence(text, today=TODAY)
    assert found is not None and found.kind == "licence" and not found.verified
    guest = found.guest
    assert (guest.surname, guest.given_names) == ("MUSTERMANN", "ERIKA")
    assert guest.birth_date == date(1964, 8, 12) and guest.birth_place == "BERLIN"
    assert guest.document_type == "driving_licence" and guest.document_number == "B072RRE2I55"
    assert guest.document_country == "DEU" and guest.document_expiry == date(2030, 1, 1)
    assert guest.nationality == "", "a licence does not state a nationality"
    assert parse_licence("1. Only a surname", today=TODAY) is None

    abroad = parse_licence("KÖRKORT SVERIGE\n1. Exempel\n2. Ada\n3. 12.08.1964 Norge\n"
                           "4b. 01.01.2030\n5. 640812-0000", today=TODAY)
    assert abroad is not None and abroad.guest.document_country == "SWE", \
        "the state that heads the card issued it, not the country of birth further down"
    assert abroad.guest.birth_place == "NORGE"


def test_labelled_place_of_birth() -> None:
    text = """Surname / Nom
    EXAMPLE
    Date of birth / Date de naissance
    05 05 1985
    Place of birth / Lieu de naissance
    SPRINGFIELD
    Date of issue / Date de délivrance
    01 02 2020"""
    assert parse_birth_place(text, today=TODAY) == ("SPRINGFIELD", date(1985, 5, 5))
    assert parse_birth_place("Geburtsort: Musterstadt", today=TODAY) == ("MUSTERSTADT", None)
    assert parse_birth_place("nothing about a birth here", today=TODAY) == ("", None)


@pytest.mark.parametrize(("printed", "place"), [
    ("Place of birth\nEDDSSCOTK ODTA K ECEEEEECECC\n", ""),
    ("Place of birth\nECEECEECECECC\n", ""),
    ("Place of birth\nIssue authority\n", ""),
    ("Place of birth\nECEECEECECECC\nNEUSTADT AN DER WEINSTRASSE\n", "NEUSTADT AN DER WEINSTRASSE"),
    ("Luogo di nascita\nREGGIO NELL'EMILIA (RE)\n", "REGGIO NELL'EMILIA (RE)"),
    ("Miejsce urodzenia\nSZCZECIN\n", "SZCZECIN"),
    ("Lugar de nacimiento\nA CORUNA\n", "A CORUNA"),
    ("Geburtsort\nSCHWAEBISCH HALL\n", "SCHWAEBISCH HALL"),
])
def test_noise_is_not_taken_for_a_place_of_birth(printed: str, place: str) -> None:
    """A poor photo yields label words and random letters: better nothing than those."""
    assert parse_birth_place(printed, today=TODAY)[0] == place


def test_a_sideways_photo_is_turned_and_the_printed_place_is_added(monkeypatch) -> None:
    pytest.importorskip("PIL")
    from PIL import Image

    zone = passport("EXAMPLE", "ADA", "AB1234567", "FRA", "850505", "F", "300101")
    calls: list[tuple[int, int]] = []

    def recognise(image, *, language, data_dir=None, whitelist=None):
        calls.append(image.size)
        if image.height <= image.width:  # still lying on its side
            return "smudges"
        return zone if whitelist else "Place of birth / Lieu de naissance\nSPRINGFIELD\n"

    monkeypatch.setattr(idscan, "availability", lambda: None)
    monkeypatch.setattr(idscan, "_recognise", recognise)
    picture = io.BytesIO()
    Image.new("RGB", (400, 200), "white").save(picture, format="PNG")

    [found] = idscan.read_identity(picture.getvalue(), "png", today=TODAY)
    assert found.guest.surname == "EXAMPLE" and found.guest.birth_place == "SPRINGFIELD"
    assert calls[0][0] > calls[0][1] and calls[-1][1] > calls[-1][0], "upright only after a turn"


def test_reading_needs_the_local_recogniser(monkeypatch) -> None:
    monkeypatch.setattr(idscan, "availability", lambda: "the `tesseract` program is missing")
    with pytest.raises(RentalkitError, match="cannot be read here"):
        idscan.read_identity(b"x", "png")
    assert idscan.mrz_model(None) is None


def test_guest_model_normalises_and_can_be_stripped_of_identity() -> None:
    guest = Guest(surname="  de   la  Cruz ", given_names="Ana", sex="f", birth_date="",
                  nationality="es", residence_region=" md ", document_type="id_card",
                  document_number=" X1 ", birth_country="ESP")
    assert guest.surname == "de la Cruz" and guest.sex == "F" and guest.birth_date is None
    assert guest.nationality == "ESP" and guest.residence_region == "MD"
    assert "Cruz" not in repr(guest), "personal fields stay out of debug output"
    kept = guest.statistics_only()
    assert kept.anonymous and kept.nationality == "ESP" and kept.residence_region == "MD"
    assert not guest.anonymous
    for bad in ({"sex": "X"}, {"nationality": "Utopia"}, {"document_type": "library card"}):
        with pytest.raises(ValueError):
            Guest(**bad)
