"""Reading a picture of a cleaner's statement on this machine. The recogniser is replaced
by a function that returns fixed text: what is tested is what is made of that text, which
way round the picture is tried, and that a reading stays a proposal."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from rentalkit.config import Config
from rentalkit.errors import RentalkitError
from rentalkit.secrets import MemorySecrets
from rentalkit.services import cleaning, documents, idscan
from rentalkit.store import Store
from tests.fakes import JPG, PNG

TODAY = date(2026, 12, 3)
PDF = b"%PDF-1.7 synthetic"
SHEET = """Cleaning, November
3/11 - 60+15
8/11 - 60+30
14/11 - 60+15
---------
180+60 = 240 €
thank you
"""


class Page:
    """A picture as the recogniser gets it: it knows only how far it was turned."""

    def __init__(self, name: str = "page", angle: int = 0) -> None:
        self.name, self.angle = name, angle

    def rotate(self, angle: int, expand: bool = False) -> Page:
        assert expand, "a turned sheet must keep its whole surface"
        return Page(self.name, angle)


@pytest.fixture
def seen(monkeypatch) -> dict:
    """The recogniser replaced. `seen["texts"]` maps (page, angle) to the text it gives;
    `seen["calls"]` lists what it was asked to read."""
    state: dict = {"texts": {}, "calls": [], "pages": ["page"], "files": []}

    def pages(data: bytes, ext: str) -> list[Page]:
        state["files"].append((len(data), ext))
        return [Page(name) for name in state["pages"]]

    def recognise(image: Page, *, language: str, **more) -> str:
        assert not more, "a statement is read as plain text"
        state["calls"].append((image.name, image.angle, language))
        return state["texts"].get((image.name, image.angle), "")

    monkeypatch.setattr(idscan, "availability", lambda: None)
    monkeypatch.setattr(idscan, "pages", pages)
    monkeypatch.setattr(idscan, "prepare", lambda image: image)
    monkeypatch.setattr(idscan, "recognise", recognise)
    return state


def read(data: bytes = JPG, *, config: Config | None = None, month: str | None = None,
         today: date = TODAY) -> cleaning.Reading:
    return cleaning.read_picture(data, config=config or Config(), secrets=MemorySecrets(),
                                 month=month, today=today)


def test_a_sheet_is_read_into_lines_a_total_and_what_was_not_understood(seen) -> None:
    seen["texts"][("page", 0)] = SHEET
    reading = read()
    assert [(line.day.isoformat(), line.amount, line.parts) for line in reading.lines] == [
        ("2026-11-03", 75, "60+15"), ("2026-11-08", 90, "60+30"), ("2026-11-14", 75, "60+15")]
    assert (reading.month, reading.stated_total, reading.total) == ("2026-11", 240, 240)
    assert reading.unread == ("Cleaning, November", "thank you")
    assert seen["files"] == [(len(JPG), "jpg")]
    assert seen["calls"] == [("page", 0, "eng")], "three lines upright: it is not turned"


def test_guests_next_to_a_word_for_them_and_a_total_that_is_named(seen) -> None:
    seen["texts"][("page", 0)] = (
        "03.11.2026   2 guests   50,00 €\n07.11.2026   4 Personen   70,00 €   late checkout\n"
        "12.11.2026   pax 3   60,00 €\nTotale: 180,00 €\n")
    reading = read(PNG, month="2026-11", config=Config(ocr_language="deu"))
    assert [(line.day.day, str(line.amount), line.guests, line.note)
            for line in reading.lines] == [
        (3, "50.00", 2, ""), (7, "70.00", 4, "late checkout"), (12, "60.00", 3, "")]
    assert reading.stated_total == Decimal("180.00") and reading.unread == ()
    assert seen["calls"] == [("page", 0, "deu")], "the language of the configuration"


def test_a_picture_is_turned_only_when_fewer_than_three_lines_were_found(seen) -> None:
    seen["texts"].update({("page", 0): "smudges\n3/11 75\n", ("page", 90): "more smudges\n",
                          ("page", 270): SHEET, ("page", 180): "never asked\n"})
    reading = read()
    assert [angle for _, angle, _ in seen["calls"]] == [0, 90, 270], "it stops at a good one"
    assert len(reading.lines) == 3 and reading.stated_total == 240


def test_of_poor_readings_the_one_with_the_most_lines_is_kept_the_upright_one_first(
        seen) -> None:
    seen["texts"].update({("page", 0): "3/11 75\n8/11 90\nnoise\n", ("page", 90): "3/11 75\n",
                          ("page", 270): "9/11 10\n10/11 10\n", ("page", 180): ""})
    reading = read()
    assert [angle for _, angle, _ in seen["calls"]] == [0, 90, 270, 180]
    assert [line.amount for line in reading.lines] == [75, 90] and reading.unread == ("noise",)


def test_the_pages_of_a_pdf_are_read_one_after_the_other(seen) -> None:
    seen["pages"] = ["first", "second"]
    seen["texts"].update({("first", 0): "3/11 75\n8/11 90\n14/11 75\n",
                          ("second", 0): "20/11 75\n", ("second", 180): "Total 315\n"})
    reading = read(PDF)
    assert seen["files"] == [(len(PDF), "pdf")]
    assert [line.day.day for line in reading.lines] == [3, 8, 14, 20]
    assert reading.stated_total is None, "the upright reading of the second page is kept"
    assert [(name, angle) for name, angle, _ in seen["calls"]] == [
        ("first", 0), ("second", 0), ("second", 90), ("second", 270), ("second", 180)]


def test_a_picture_without_a_line_gives_an_empty_proposal(seen) -> None:
    assert read().lines == () and read().unread == () and read().month == "2026-12"
    seen["texts"][("page", 0)] = "Dear all,\nsee you in spring\n"
    reading = read(month="2026-11")
    assert (reading.month, reading.lines, reading.stated_total) == ("2026-11", (), None)
    assert reading.unread == ("Dear all,", "see you in spring")


def test_a_line_far_from_the_month_is_not_proposed(seen) -> None:
    seen["texts"][("page", 0)] = "3/11 75\n8/11 90\n14/11 75\n3/5 75\n"
    reading = read(month="2026-11")
    assert len(reading.lines) == 3 and reading.unread == ("3/5 75",)
    with pytest.raises(RentalkitError, match="is not a month written as YYYY-MM"):
        read(month="November")
    assert len(seen["calls"]) == 1, "a month that is none is refused before anything is read"


def test_a_line_whose_amount_is_not_clear_is_proposed_and_pointed_out(seen) -> None:
    """A recognised line cannot be written again, as a typed one can: the last number is
    proposed, and the owner is told which lines to look at."""
    seen["texts"][("page", 0)] = (
        "3/11 - 60 15\n8/11 - 60+30\n14/11 75 € 2\n20/11 2 guests 90\n")
    reading = read()
    assert [(line.day.day, line.amount, line.guests, line.note) for line in reading.lines] == [
        (3, 15, None, "60"), (8, 90, None, ""), (14, 75, None, "2"), (20, 90, 2, "")]
    assert reading.unread == () and reading.notices == (
        "More than one number could be the amount in the line(s) of 2026-11-03: the last "
        "one was taken.",)

    seen["texts"][("page", 0)] = "".join(f"{day}/11 60 15\n" for day in range(1, 13))
    [notice] = read().notices
    assert notice == (
        "More than one number could be the amount in the line(s) of "
        + ", ".join(f"2026-11-{day:02d}" for day in range(1, 11))
        + " and 2 more: the last one was taken.")


def test_a_misread_date_and_numbers_in_a_row_of_commas_are_not_proposed(seen) -> None:
    """ "3/1l" would read as the 3rd of January, and "75,2" as an amount."""
    seen["texts"][("page", 0)] = (
        "3/1l - 60+15\n8/11 - 60+30\n14/11,75,2\n20/11 - 60+15\n25/11 - 60+15\n")
    reading = read(month="2026-11")
    assert [line.day.day for line in reading.lines] == [8, 20, 25]
    assert reading.unread == ("3/1l - 60+15", "14/11,75,2") and reading.notices == ()


def test_without_the_recogniser_the_error_says_what_is_missing_and_what_to_do(
        monkeypatch) -> None:
    monkeypatch.setattr(idscan, "availability", lambda: "the `tesseract` program is not installed")
    monkeypatch.setattr(idscan, "pages", lambda *args: pytest.fail("nothing is opened"))
    with pytest.raises(RentalkitError) as caught:
        read()
    assert str(caught.value) == (
        "a picture cannot be read on this machine: the `tesseract` program is not installed. "
        "The lines can be typed or pasted instead, one for each cleaning, as date, amount, "
        "guests, note")


def test_only_a_picture_or_a_pdf_of_a_sensible_size_is_read(seen, monkeypatch) -> None:
    for data, said in ((b"", "the file is empty"),
                       (b"date;amount\n3/11;75\n", "this is not a picture or a PDF"),
                       (b"BM;a text that begins like a bitmap\n", "this is not a picture"),
                       (b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 16, "this is not a picture")):
        with pytest.raises(RentalkitError, match=said):
            read(data)
    monkeypatch.setattr(documents, "MAX_UPLOAD_BYTES", 2_000_000)
    with pytest.raises(RentalkitError, match="the file is larger than 2 MB"):
        read(JPG + b"x" * 2_000_000)
    assert seen["files"] == [] and seen["calls"] == []
    assert cleaning.picture_type(b"BM" + b"\x00" * 60) == "bmp"
    assert [cleaning.picture_type(data) for data in (JPG, PNG, PDF, b"3/11;75")] == [
        "jpg", "png", "pdf", None]


def test_a_file_that_cannot_be_opened_is_a_sentence_whatever_the_library_calls_it(
        monkeypatch) -> None:
    """A damaged or locked PDF makes the PDF library raise an error of its own: it must
    reach the owner as a sentence, not as a stack trace or a page that fails."""
    pytest.importorskip("pypdfium2")
    monkeypatch.setattr(idscan, "availability", lambda: None)
    monkeypatch.setattr(idscan, "recognise", lambda *args, **more: pytest.fail("nothing to read"))
    with pytest.raises(RentalkitError) as caught:
        read(b"%PDF-1.7 not a document at all")
    assert str(caught.value) == ("this .pdf file cannot be opened (PdfiumError): it may be "
                                 "damaged, or protected by a password")
    assert caught.value.__cause__ is None, "nothing of the library's own message is passed on"
    # What the reader of documents already says in a sentence is said as it is.
    with pytest.raises(RentalkitError, match="cannot open this .jpg file as an image"):
        read(JPG)

    def fails(data: bytes, ext: str):
        raise MemoryError

    monkeypatch.setattr(idscan, "pages", fails)
    with pytest.raises(RentalkitError, match=r"this \.png file cannot be opened \(MemoryError\)"):
        read(PNG)


def test_a_reading_is_a_proposal_and_nothing_of_it_is_kept(seen, store: Store, tmp_path,
                                                          monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    seen["texts"][("page", 0)] = SHEET
    config = Config(db_path=tmp_path / "data" / "rentalkit.db", docs_dir=tmp_path / "docs")
    reading = read(config=config)
    assert len(reading.lines) == 3
    assert store.cleaning_statements() == [] and store.audit_log() == []
    assert list(tmp_path.rglob("*")) == [], "no file is written, the picture least of all"


def test_one_place_names_the_readers_and_who_reads(seen) -> None:
    """A second reader is one more entry: it gets the file and the same arguments."""
    assert list(cleaning.READERS) == ["ocr", "assistant"]
    assert cleaning.where_read(Config()) == "on this machine"
    got: dict = {}

    def other(data, ext, **more):
        got.update(more, data=data, ext=ext)
        return cleaning.Draft(month="2026-11", lines=()), ["a piece"]

    settings = Config().cleaning.model_copy(update={"reader": "other"})
    config = Config().model_copy(update={"cleaning": settings})
    with pytest.raises(RentalkitError, match='reader = "other" under \\[cleaning\\] names no'):
        read(config=config)
    cleaning.READERS["other"] = other
    try:
        # What is wrong with the request is said before any reader gets the picture.
        for data, month, said in ((PNG, "soon", "is not a month written as YYYY-MM"),
                                  (b"3/11;75", None, "this is not a picture or a PDF"),
                                  (b"", None, "the file is empty")):
            with pytest.raises(RentalkitError, match=said):
                read(data, config=config, month=month)
        assert got == {}
        reading = read(PNG, config=config, month="2026-11")
    finally:
        del cleaning.READERS["other"]
    assert reading.unread == ("a piece",) and seen["calls"] == []
    assert (got["data"], got["ext"], got["month"], got["today"]) == (PNG, "png", "2026-11", TODAY)
    assert got["config"] is config and isinstance(got["secrets"], MemorySecrets)
