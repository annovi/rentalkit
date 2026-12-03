"""Read identity documents on this machine.

Three things are understood: the machine-readable zone (MRZ) of passports and ID cards,
which carries check digits; the numbered fields of EU-format driving licences; and a
labelled place of birth, which the MRZ does not contain. A screenshot of a digital ID is
read the same way as a photo, as long as it shows one of these. Whatever is read is a
proposal for a person to review, never a final record.

Nothing leaves the computer. The text recogniser is the local `tesseract` program, fed
through a pipe, so no decrypted copy touches the disk. The recognised text is personal
data: it is never logged and never stored; only the parsed fields are returned.
"""

from __future__ import annotations

import io
import re
import shutil
import subprocess
import unicodedata
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from ..countries import to_alpha3
from ..errors import RentalkitError
from ..models import DocumentType, Guest

MRZ_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789<"
OCR_TIMEOUT_SECONDS = 180
MAX_PDF_PAGES = 3
#: The most pixels of a picture that are decoded. The size of a file says little about
#: the memory its picture takes: half a megabyte can hold a picture that needs more than a
#: gigabyte once it is decoded. Fifty million is the full resolution of the cameras that
#: are common; the recogniser works on 2400 pixels a side at most.
MAX_PIXELS = 50_000_000
#: The longer side of a page of a PDF once it is drawn: a page is drawn at 200 dots per
#: inch, and at fewer when it is so large that this would be more.
MAX_PDF_SIDE = 4000
ANGLES = (0, 90, 270, 180)
# Recogniser models trained on the typeface of the machine-readable zone, best first.
# The general-purpose model misreads the "<" filler; these read it reliably.
MRZ_MODELS = ("ocrb", "mrz")
MRZ_MODEL_URL = ("https://raw.githubusercontent.com/Shreeshrii/tessdata_ocrb/"
                 "9135a9e9db502db1b3e983da39bc21ba83bbab47/ocrb.traineddata")
MRZ_MODEL_SHA256 = "f4631039e140e674518e8adb39b41751ef62e6338686d5fff6c1c707e591b829"

# Characters a recogniser confuses, repaired only where the MRZ layout fixes the type.
_TO_DIGIT = str.maketrans("OQDILZSBG", "000112586")
_TO_LETTER = str.maketrans("012586", "OIZSBG")


@dataclass
class Identity:
    guest: Guest
    kind: str  # "mrz", "licence" or "printed" (only what the labels on the page give)
    verified: bool  # every check digit present in the document is right
    # Tells two readings of one person apart from two people: the birth date. Within one
    # booking that is right except for twins, who then have to be added by hand.
    person_key: str
    score: int = 0  # how trustworthy this reading is, to choose between several passes


# ----------------------------------------------------------------------------- MRZ


def check_digit(text: str) -> int:
    """ICAO 9303 check digit: weights 7, 3, 1 over digits, letters (A=10) and fillers."""
    total = 0
    for index, char in enumerate(text):
        if char.isdigit():
            value = int(char)
        elif char == "<":
            value = 0
        else:
            value = ord(char) - 55
        total += value * (7, 3, 1)[index % 3]
    return total % 10


def _checked(field: str, digit: str) -> bool:
    return digit.isdigit() and check_digit(field) == int(digit)


def _birth_date(text: str, today: date) -> date | None:
    """YYMMDD of a birth: the latest such date that is not in the future."""
    if not (len(text) == 6 and text.isdigit()):
        return None
    for century in (2000, 1900):
        try:
            value = date(century + int(text[:2]), int(text[2:4]), int(text[4:6]))
        except ValueError:
            return None
        if value <= today:
            return value
    return None


def _expiry_date(text: str) -> date | None:
    if not (len(text) == 6 and text.isdigit()):
        return None
    try:
        return date(2000 + int(text[:2]), int(text[2:4]), int(text[4:6]))
    except ValueError:
        return None


def _country(code: str) -> str | None:
    try:
        return to_alpha3(code) or None
    except ValueError:
        return None


def _names(field: str) -> tuple[str, str]:
    """Surname and given names from 'SURNAME<<GIVEN<NAMES<<<<'."""
    # Trailing filler, which a recogniser often turns into runs of K, L or C.
    field = re.sub(r"(?:<|K{3,}|L{3,}|C{3,})+$", "", field.translate(_TO_LETTER))
    surname, _, given = field.partition("<<")
    return surname.replace("<", " ").strip(), given.replace("<", " ").strip()


def _document_type(code: str) -> str:
    if code.startswith("P"):
        return DocumentType.passport.value
    if code[:1] in ("I", "A", "C"):
        return DocumentType.id_card.value
    return DocumentType.other.value


def _mrz_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.upper().replace("«", "<").replace("‹", "<")
        line = re.sub(r"[^A-Z0-9<]", "", line)
        if len(line) >= 28:
            lines.append(line)
    return lines


def _identity(
    *,
    type_code: str,
    issuer: str,
    names: str,
    number: str,
    number_ok: bool | None,
    nationality: str | None,
    birth: date,
    sex: str,
    expiry: date | None,
    expected_names: int,
) -> Identity:
    surname, given = _names(names)
    number = number.replace("<", "")
    guest = Guest(
        surname=surname,
        given_names=given,
        sex=sex if sex in ("M", "F") else "",
        birth_date=birth,
        nationality=nationality or "",
        document_type=_document_type(type_code),
        document_number=number,
        document_country=_country(issuer.translate(_TO_LETTER)) or "",
        document_expiry=expiry,
    )
    key = birth.isoformat()
    # An unknown nationality code is left empty for the reviewer.
    verified = number_ok is not False and nationality is not None
    score = (4 if number_ok else 0) + (2 if nationality else 0)
    score += 2 if names and len(names) == expected_names else 0
    score += 1 if surname and given and not re.search(r"[^A-Z ]", surname + given) else 0
    return Identity(guest=guest, kind="mrz", verified=verified, person_key=key, score=score)


def _two_line(top: str | None, line: str, today: date) -> Identity | None:
    """Passport (2 x 44) or two-line ID card (2 x 36): `line` is the lower one."""
    if len(line) < 28:
        return None
    number, number_check = line[0:9], line[9].translate(_TO_DIGIT)
    birth_text, birth_check = line[13:19].translate(_TO_DIGIT), line[19].translate(_TO_DIGIT)
    expiry_text, expiry_check = line[21:27].translate(_TO_DIGIT), line[27].translate(_TO_DIGIT)
    if not (_checked(birth_text, birth_check) and _checked(expiry_text, expiry_check)):
        return None
    nationality = _country(line[10:13].translate(_TO_LETTER))
    birth = _birth_date(birth_text, today)
    if birth is None:
        return None
    # A filler in the check position means the number continues elsewhere: not checkable.
    number_ok = None if line[9] == "<" else _checked(number, number_check)
    # The upper line must look like one: a type letter, then names with a "<<" in them.
    top = top if top and re.match(r"[PIACV][A-Z<]", top) and "<<" in top[5:] else ""
    return _identity(
        type_code=top[0:2] or ("P" if len(line) >= 42 else "I"),
        issuer=top[2:5],
        names=top[5:],
        number=number,
        number_ok=number_ok,
        nationality=nationality,
        birth=birth,
        sex=line[20],
        expiry=_expiry_date(expiry_text),
        expected_names=39 if len(line) >= 40 else 31,
    )


def _card_number(top: str) -> tuple[str, bool | None]:
    """Document number of a card-size zone, with one position of tolerance.

    A recogniser sometimes drops or doubles a filler before the number; the check digit
    tells which position is the right one.
    """
    if not top:
        return "", None
    for start in (5, 4, 6):
        number, digit = top[start:start + 9], top[start + 9:start + 10].translate(_TO_DIGIT)
        if len(number) == 9 and _checked(number, digit):
            return number, True
    return top[5:14], None if top[14] == "<" else False


def _three_line(top: str | None, line: str, bottom: str | None, today: date) -> Identity | None:
    """Card-size document (3 x 30): `line` is the middle one."""
    if len(line) < 18:
        return None
    birth_text, birth_check = line[0:6].translate(_TO_DIGIT), line[6].translate(_TO_DIGIT)
    expiry_text, expiry_check = line[8:14].translate(_TO_DIGIT), line[14].translate(_TO_DIGIT)
    if not (_checked(birth_text, birth_check) and _checked(expiry_text, expiry_check)):
        return None
    nationality = _country(line[15:18].translate(_TO_LETTER))
    birth = _birth_date(birth_text, today)
    if birth is None:
        return None
    # The neighbours must look like the first and third line of the zone.
    top = top if top and re.match(r"[IAC][A-Z<]", top) and len(top) >= 15 else ""
    names = (bottom or "").translate(_TO_LETTER)
    names = names if re.fullmatch(r"[A-Z<]+", names) and "<<" in names else ""
    number, number_ok = _card_number(top)
    if number_ok is not True and "<" not in top:
        number, number_ok = "", None  # some other line of text, not the zone's first line
    return _identity(
        type_code=top[0:2] or "I",
        issuer=top[2:5],
        names=names,
        number=number,
        number_ok=number_ok,
        nationality=nationality,
        birth=birth,
        sex=line[7],
        expiry=_expiry_date(expiry_text),
        expected_names=30,
    )


def _french_card(top: str, line: str, today: date) -> Identity | None:
    """The French national ID card issued until 2021 (2 x 36, its own layout)."""
    if not top.startswith("IDFRA") or len(line) < 35:
        return None
    birth_text, birth_check = line[27:33].translate(_TO_DIGIT), line[33].translate(_TO_DIGIT)
    birth = _birth_date(birth_text, today)
    if birth is None or not _checked(birth_text, birth_check):
        return None
    number = line[0:12]
    number_ok = _checked(number, line[12].translate(_TO_DIGIT))
    surname = re.sub(r"(?:<|K{3,}|L{3,}|C{3,})+$", "", top[5:30]).replace("<", " ").strip()
    given = line[13:27].rstrip("<").replace("<<", " ").replace("<", " ").strip()
    guest = Guest(
        surname=surname, given_names=given, sex=line[34] if line[34] in ("M", "F") else "",
        birth_date=birth, nationality="FRA", document_type=DocumentType.id_card.value,
        document_number=number.replace("<", ""), document_country="FRA",
    )
    return Identity(guest=guest, kind="mrz", verified=number_ok,
                    person_key=birth.isoformat(), score=6 if number_ok else 2)


def parse_mrz(text: str, *, today: date | None = None) -> list[Identity]:
    """Every identity whose machine-readable zone passes its check digits."""
    today = today or date.today()
    lines = _mrz_lines(text)
    found: dict[str, Identity] = {}
    for index, line in enumerate(lines):
        above = lines[index - 1] if index > 0 else None
        below = lines[index + 1] if index + 1 < len(lines) else None
        identity = None
        if above and above.startswith("IDFRA"):
            identity = _french_card(above, line, today)
        if identity is None:
            # A card-size zone has three short lines, the others two long ones.
            if len(line) <= 32:
                identity = (_three_line(above, line, below, today)
                            or _two_line(above, line, today))
            else:
                identity = (_two_line(above, line, today)
                            or _three_line(above, line, below, today))
        if identity is not None:
            _keep_best(found, [identity])
    return list(found.values())


def _keep_best(found: dict[str, Identity], identities: list[Identity]) -> None:
    """Merge readings of the same person, keeping the most trustworthy one."""
    for identity in identities:
        known = found.get(identity.person_key)
        if known is None or identity.score > known.score:
            found[identity.person_key] = identity


# ----------------------------------------------------------------- driving licence

# The issuing state as printed on the licence, without accents.
_LICENCE_STATES = {
    "REPUBLIK OSTERREICH": "AUT", "BELGIE": "BEL", "BELGIQUE": "BEL", "SCHWEIZ": "CHE",
    "SUISSE": "CHE", "CESKA REPUBLIKA": "CZE", "BUNDESREPUBLIK DEUTSCHLAND": "DEU",
    "DANMARK": "DNK", "ESPANA": "ESP", "SUOMI": "FIN", "REPUBLIQUE FRANCAISE": "FRA",
    "UNITED KINGDOM": "GBR", "HRVATSKA": "HRV", "MAGYARORSZAG": "HUN", "IRELAND": "IRL",
    "REPUBBLICA ITALIANA": "ITA", "NEDERLAND": "NLD", "NORGE": "NOR",
    "RZECZPOSPOLITA POLSKA": "POL", "PORTUGAL": "PRT", "ROMANIA": "ROU", "SLOVENIJA": "SVN",
    "SVERIGE": "SWE",
}
_LICENCE_FIELD = re.compile(r"^\W{0,3}(1|2|3|4[ABC]|5)\s?[.,:]\s*(\S.*)$")
_DATE = re.compile(r"(\d{1,2})[./\- ](\d{1,2})[./\- ](\d{4}|\d{2})")


def _plain(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().upper()


def _licence_date(text: str, today: date, *, past: bool) -> tuple[date | None, str]:
    """The first date in `text` and whatever follows it."""
    match = _DATE.search(text)
    if not match:
        return None, ""
    day, month, year = (int(part) for part in match.groups())
    if year < 100:
        year += 2000
        if past and year > today.year:
            year -= 100
    try:
        return date(year, month, day), text[match.end():]
    except ValueError:
        return None, ""


def parse_licence(text: str, *, today: date | None = None) -> Identity | None:
    """EU-format driving licence: 1 surname, 2 given names, 3 birth, 4b expiry, 5 number.

    There are no check digits, so the result is never `verified`. A licence does not state
    a nationality either: that field stays empty for the reviewer.
    """
    today = today or date.today()
    fields: dict[str, str] = {}
    for raw in text.splitlines():
        match = _LICENCE_FIELD.match(_plain(raw).strip())
        if match and match.group(1) not in fields:
            fields[match.group(1)] = match.group(2).strip()
    if not all(key in fields for key in ("1", "2", "3")):
        return None
    birth, place = _licence_date(fields["3"], today, past=True)
    if birth is None or birth > today:
        return None
    expiry, _ = _licence_date(fields.get("4B", ""), today, past=False)
    number = re.match(r"[A-Z0-9]+", fields.get("5", ""))
    plain = _plain(text)
    # The issuing state heads the card; a country named further down is a place of birth.
    named = [(plain.find(name), code) for name, code in _LICENCE_STATES.items() if name in plain]
    state = min(named)[1] if named else ""
    surname = re.sub(r"[^A-Z' -]", "", fields["1"]).strip()
    given = re.sub(r"[^A-Z' -]", "", fields["2"]).strip()
    if not surname or not given:
        return None
    guest = Guest(
        surname=surname,
        given_names=given,
        birth_date=birth,
        birth_place=re.sub(r"[^A-Z' ()-]", "", place).strip(),
        document_type=DocumentType.driving_licence.value,
        document_number=number.group(0) if number else "",
        document_country=state,
        document_expiry=expiry,
    )
    return Identity(guest=guest, kind="licence", verified=False,
                    person_key=birth.isoformat())


# ------------------------------------------------------------- labelled fields

# "Place of birth" as printed on identity documents, without accents.
_BIRTH_PLACE_LABELS = (
    "PLACE OF BIRTH", "LIEU DE NAISSANCE", "GEBURTSORT", "LUOGO DI NASCITA",
    "LUOGO E DATA DI NASCITA", "LUGAR DE NACIMIENTO", "GEBOORTEPLAATS", "LOCAL DE NASCIMENTO",
    "NATURALIDADE", "MIEJSCE URODZENIA", "MISTO NAROZENI", "FODESTED", "FODELSEORT",
    "SZULETESI HELY", "LOCUL NASTERII", "MJESTO RODENJA", "KRAJ ROJSTVA", "SYNTYMAPAIKKA",
    "PLACE AND DATE OF BIRTH", "DATE AND PLACE OF BIRTH",
)
_LABEL_WORDS = re.compile(
    r"\b(?:PLACE|DATE|BIRTH|LIEU|NAISSANCE|GEBURTSORT|GEBURTSDATUM|LUOGO|DATA|NASCITA|LUGAR|"
    r"NACIMIENTO|FECHA|SEX|SEXE|GESCHLECHT|SESSO|AND|OF|DE|DI|ET|E|UND)\b")


_BIRTH_DATE_LABELS = (
    "DATE OF BIRTH", "DATE DE NAISSANCE", "GEBURTSDATUM", "GEBURTSTAG", "DATA DI NASCITA",
    "FECHA DE NACIMIENTO", "GEBOORTEDATUM", "DATA DE NASCIMENTO", "DATA URODZENIA",
    "DATUM NAROZENI", "FODSELSDATO", "FODELSEDATUM", "SZULETESI IDO", "DATA NASTERII",
    "DATUM RODENJA", "DATUM ROJSTVA", "SYNTYMAAIKA",
    "LUOGO E DATA DI NASCITA", "PLACE AND DATE OF BIRTH", "DATE AND PLACE OF BIRTH",
)
# A line with one of these holds another date (issue, expiry), not the birth.
_OTHER_DATE = re.compile(r"ISSUE|EXPIR|VALID|EMISSIONE|SCADENZA|RILASCIO|AUSSTELL|GULTIG|DELIVR")


# Labels of other fields: a line holding one of them is not a place of birth.
_OTHER_LABELS = re.compile(
    r"\b(?:AUTHORITY|AUTORITA|AUTORITE|AUTORIDAD|BEHORDE|ISSUE|ISSUED|ISSUING|EXPIRY|EXPIRES|"
    r"EXPIRATION|RILASCIO|SCADENZA|EMISSIONE|NATIONALITY|NATIONALITE|CITTADINANZA|"
    r"STAATSANGEHORIGKEIT|NACIONALIDAD|SIGNATURE|FIRMA|UNTERSCHRIFT|HOLDER|TITOLARE|"
    r"DOCUMENT|DOCUMENTO|NUMBER|NUMERO|SURNAME|COGNOME|NAME|NAMES|GIVEN|PRENOM|PRENOMS|"
    r"VORNAME|VORNAMEN|HEIGHT|STATURA|GROSSE|RESIDENCE|RESIDENZA|ADDRESS|INDIRIZZO|WOHNORT|"
    r"PASSPORT|PASSEPORT|PASSAPORTO|REISEPASS|IDENTITY|IDENTITA|VALID|GULTIG)\b")
_VOWELS = frozenset("AEIOUY")
_CONSONANT_RUN = re.compile(r"[B-DF-HJ-NP-TV-XZ]{5}")
_SAME_LETTER_RUN = re.compile(r"([A-Z])\1\1")


def _plausible_place(value: str) -> bool:
    """False for what a poor photo turns into: label words and runs of random letters."""
    if _OTHER_LABELS.search(value):
        return False
    words = re.findall(r"[A-Z]+", value)
    for word in words:
        if len(word) == 1 and word not in _VOWELS:
            return False
        if len(word) >= 6 and len(set(word)) < 3:
            return False
        if _CONSONANT_RUN.search(word) or _SAME_LETTER_RUN.search(word):
            return False
    return any(len(word) >= 3 and _VOWELS & set(word) for word in words)


def _after_label(lines: list[str], labels: tuple[str, ...], more: int) -> list[str]:
    """What follows the first of `labels` on its line, then the next `more` lines."""
    for index, line in enumerate(lines):
        label = next((name for name in labels if name in line), None)
        if label is not None:
            return [line[line.rindex(label) + len(label):], *lines[index + 1:index + 1 + more]]
    return []


def parse_birth_place(text: str, *, today: date | None = None) -> tuple[str, date | None]:
    """(place of birth, birth date) from the printed part of a document.

    Each is what follows its label, on that line or just below. Only dates written in
    figures are understood. Either can be missing: ("", None) without a place.
    """
    today = today or date.today()
    lines = [_plain(raw).strip() for raw in text.splitlines()]
    place = ""
    for candidate in _after_label(lines, _BIRTH_PLACE_LABELS, 2):
        value = _DATE.sub(" ", candidate.split("/")[-1])
        value = re.sub(r"[^A-Z' ()-]", " ", _LABEL_WORDS.sub(" ", value))
        value = " ".join(value.split()).strip("-' ")
        if len(value) >= 3 and _plausible_place(value):
            place = value
            break
    if not place:
        return "", None
    for candidate in _after_label(lines, _BIRTH_DATE_LABELS, 1):
        if _OTHER_DATE.search(candidate):
            continue
        birth, _ = _licence_date(candidate, today, past=True)
        if birth is not None and date(1900, 1, 1) < birth <= today:
            return place, birth
    return place, None


# --------------------------------------------------------------- text recognition

BEST_SCORE = 9


def availability() -> str | None:
    """None when documents can be read on this machine, otherwise what is missing."""
    if shutil.which("tesseract") is None:
        return "the `tesseract` program is not installed"
    try:
        import PIL  # noqa: F401
    except ImportError:
        return "the Pillow package is not installed (install the `ocr` extra)"
    return None


def mrz_model(data_dir: Path | None) -> str | None:
    """Name of an installed model for the machine-readable zone, if there is one."""
    if data_dir is None:
        return None
    return next((name for name in MRZ_MODELS
                 if (data_dir / f"{name}.traineddata").is_file()), None)


def too_many_pixels(width: int, height: int) -> RentalkitError:
    return RentalkitError(
        f"this picture is {width} x {height} pixels, and at most "
        f"{MAX_PIXELS // 1_000_000} million pixels are opened: save it smaller, or take "
        "the photo at a lower resolution")


def _page_scale(width: float, height: float) -> float:
    """The scale a page of a PDF is drawn at: 200 dots per inch, or less for a page so
    large that its longer side would pass `MAX_PDF_SIDE`. The size of a page is a number
    in the file, and a few hundred bytes can ask for a picture of a gigabyte."""
    longest = max(width, height, 1.0)
    return min(200 / 72, MAX_PDF_SIDE / longest)


def _picture(data: bytes, ext: str) -> Any:
    """One picture, decoded only when its pixels are within the bound.

    Opening reads the head of the file, which gives the size; the pixels are decoded
    after that. A JPEG that is too large is decoded at a half, a quarter or an eighth of
    its size, which the format allows without the whole picture ever being in memory;
    any other picture that is too large is refused with its size."""
    import warnings

    from PIL import Image

    # The library warns about a large picture on the terminal, with a path into its own
    # code, and counts as an error only twice its limit. The bound and the sentence are
    # set here, so its warning is switched off, once and for the whole program: a filter
    # set and taken back around each call is not safe when two requests are read at once.
    warnings.filterwarnings("ignore", category=Image.DecompressionBombWarning)
    try:
        image = Image.open(io.BytesIO(data))
    except Image.DecompressionBombError:
        raise RentalkitError(
            "this picture is larger than can be opened (more than "
            f"{2 * (Image.MAX_IMAGE_PIXELS or 0) // 1_000_000} million pixels): save it "
            "smaller, or take the photo at a lower resolution") from None
    except Exception as exc:  # noqa: BLE001 - Pillow raises many types for a bad file
        raise RentalkitError(f"cannot open this .{ext} file as an image") from exc
    width, height = image.size
    if width * height > MAX_PIXELS:
        smaller = next((part for part in (2, 4, 8)
                        if (width // part) * (height // part) <= MAX_PIXELS), 8)
        try:
            image.draft(None, (max(width // smaller, 1), max(height // smaller, 1)))
        except Exception as exc:  # noqa: BLE001 - Pillow raises many types for a bad file
            raise RentalkitError(f"cannot open this .{ext} file as an image") from exc
        if image.size[0] * image.size[1] > MAX_PIXELS:
            raise too_many_pixels(width, height)
    try:
        image.load()
    except Exception as exc:  # noqa: BLE001 - Pillow raises many types for a bad file
        raise RentalkitError(f"cannot open this .{ext} file as an image") from exc
    return image


def pages(data: bytes, ext: str) -> list[Any]:
    """The document as images, decoded in memory, and never more pixels of it than
    `MAX_PIXELS` a picture and `MAX_PDF_SIDE` squared a page."""
    from PIL import ImageOps

    if ext == "pdf":
        try:
            import pypdfium2
        except ImportError as exc:
            raise RentalkitError("reading PDF documents needs the pypdfium2 package") from exc
        pdf = pypdfium2.PdfDocument(data)
        try:
            drawn = []
            for index in range(min(len(pdf), MAX_PDF_PAGES)):
                page = pdf[index]
                drawn.append(page.render(scale=_page_scale(*page.get_size())).to_pil())
            return drawn
        finally:
            pdf.close()
    if ext in ("heic", "avif"):
        try:
            import pillow_heif
        except ImportError as exc:
            raise RentalkitError(f"reading .{ext} photos needs the pillow-heif package") from exc
        pillow_heif.register_heif_opener()
    return [ImageOps.exif_transpose(_picture(data, ext))]


def prepare(image: Any) -> Any:
    """Grey, contrast-stretched, and of a size the recogniser handles well."""
    from PIL import Image, ImageOps

    grey = ImageOps.autocontrast(image.convert("L"))
    longest = max(grey.size)
    target = min(max(longest, 1600), 2400)
    if longest != target:
        scale = target / longest
        grey = grey.resize((round(grey.width * scale), round(grey.height * scale)),
                           Image.Resampling.LANCZOS)
    return grey


def _lower_part(image: Any) -> Any:
    """Where the machine-readable zone is when the document is upright."""
    return image.crop((0, image.height // 2, image.width, image.height))


def recognise(
    image: Any, *, language: str, data_dir: Path | None = None, whitelist: str | None = None
) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    command = ["tesseract", "stdin", "stdout", "-l", language, "--psm", "6"]
    if data_dir is not None:
        command += ["--tessdata-dir", str(data_dir)]
    if whitelist:
        command += ["-c", f"tessedit_char_whitelist={whitelist}"]
    try:
        done = subprocess.run(command, input=buffer.getvalue(), capture_output=True,
                              timeout=OCR_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RentalkitError(f"tesseract could not run ({type(exc).__name__})") from exc
    if done.returncode != 0:
        raise RentalkitError(f"tesseract failed (exit code {done.returncode})")
    return done.stdout.decode("utf-8", "replace")


def _read_zone(image: Any, *, language: str, data_dir: Path | None,
               today: date | None) -> list[Identity]:
    """Several passes over one upright picture; the best reading of each person wins."""
    model = mrz_model(data_dir)
    if model:
        passes = [
            lambda: recognise(_lower_part(image), language=model, data_dir=data_dir),
            lambda: recognise(image, language=model, data_dir=data_dir),
        ]
    else:
        passes = [
            lambda: recognise(image, language=language, whitelist=MRZ_CHARS),
            lambda: recognise(image, language=language),
        ]
    found: dict[str, Identity] = {}
    for run in passes:
        _keep_best(found, parse_mrz(run(), today=today))
        if found and all(identity.score >= BEST_SCORE for identity in found.values()):
            break
    return list(found.values())


def read_identity(
    data: bytes,
    ext: str,
    *,
    language: str = "eng",
    data_dir: Path | None = None,
    today: date | None = None,
) -> list[Identity]:
    """The identities found in one document file; an empty list when none is readable.

    `data_dir` may hold a model for the machine-readable zone (see MRZ_MODELS); without
    one the general model named by `language` is used, which reads that zone less well.
    """
    missing = availability()
    if missing:
        raise RentalkitError(f"documents cannot be read here: {missing}")
    found: list[Identity] = []
    for page in pages(data, ext):
        prepared = prepare(page)
        turned = {angle: prepared.rotate(angle, expand=True) if angle else prepared
                  for angle in ANGLES}
        identities: list[Identity] = []
        upright: int | None = None
        for angle in ANGLES:
            identities = _read_zone(turned[angle], language=language, data_dir=data_dir,
                                    today=today)
            if identities:
                upright = angle
                break
        # The printed part: a driving licence, or the place of birth the zone lacks.
        for angle in ANGLES if upright is None else (upright,):
            text = recognise(turned[angle], language=language)
            licence = None if identities else parse_licence(text, today=today)
            place, birth = parse_birth_place(text, today=today)
            if licence is not None:
                identities = [licence]
            elif len(identities) == 1 and place:
                identities[0].guest.birth_place = place
            elif not identities and place and birth:
                identities = [Identity(guest=Guest(birth_date=birth, birth_place=place),
                                       kind="printed", verified=False,
                                       person_key=birth.isoformat())]
            if licence is not None or place:
                break
        found.extend(identities)
    return found
