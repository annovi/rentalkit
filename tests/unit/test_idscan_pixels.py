"""How many pixels of a picture or a PDF are decoded. The size of the file is capped
where it is handed in, but a small file can describe a picture that takes more than a
gigabyte once it is decoded; these tests hold the bound that is set on the pixels."""

from __future__ import annotations

import io
import struct
import warnings
import zlib

import pytest

from rentalkit.errors import RentalkitError
from rentalkit.services import cleaning, idscan

pytest.importorskip("PIL")


def png_that_claims(width: int, height: int) -> bytes:
    """A PNG whose head names a size and which holds one row of pixels: what is read
    before anything is decoded is all that counts here."""
    def chunk(kind: bytes, body: bytes) -> bytes:
        return (struct.pack(">I", len(body)) + kind + body
                + struct.pack(">I", zlib.crc32(kind + body)))

    head = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head)
            + chunk(b"IDAT", zlib.compress(b"\x00" + b"\xff" * 16)) + chunk(b"IEND", b""))


def picture(kind: str, width: int, height: int) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(out, kind)
    return out.getvalue()


def pdf_with_page(width: int, height: int) -> bytes:
    """An empty one-page PDF with a page of that many points."""
    objects = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
               f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 {width} {height}]>>".encode()]
    body, offsets = b"%PDF-1.4\n", []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(body))
        body += f"{number} 0 obj".encode() + obj + b"endobj\n"
    xref = len(body)
    body += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    body += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    body += f"trailer<</Root 1 0 R/Size {len(objects) + 1}>>\nstartxref\n{xref}\n%%EOF\n".encode()
    return body


def test_a_picture_with_more_pixels_than_the_bound_is_refused_with_its_size() -> None:
    """13000 x 13000 pixels are half a megabyte as a file and 500 megabytes decoded."""
    with pytest.raises(RentalkitError) as refused:
        idscan.pages(png_that_claims(13000, 13000), "png")
    assert str(refused.value) == (
        "this picture is 13000 x 13000 pixels, and at most 50 million pixels are opened: "
        "save it smaller, or take the photo at a lower resolution")


def test_the_library_does_not_warn_about_a_large_picture_on_the_terminal() -> None:
    """Between its limit and twice its limit the imaging library only warns, with a path
    into its own code. With every warning turned into an error, the refusal must still
    be the sentence with the size, which shows that no warning was given."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(RentalkitError) as refused:
            idscan.pages(png_that_claims(10000, 10000), "png")
    assert "10000 x 10000 pixels" in str(refused.value)


def test_a_picture_the_library_itself_refuses_is_a_sentence_about_its_size() -> None:
    with pytest.raises(RentalkitError) as refused:
        idscan.pages(png_that_claims(20000, 20000), "png")
    assert "larger than can be opened (more than 178 million pixels)" in str(refused.value)


def test_the_statement_reader_gives_the_same_sentence() -> None:
    with pytest.raises(RentalkitError) as refused:
        cleaning._opened(png_that_claims(13000, 13000), "png")
    assert "13000 x 13000 pixels" in str(refused.value)


def test_a_picture_within_the_bound_is_opened_whole() -> None:
    (page,) = idscan.pages(picture("PNG", 300, 200), "png")
    assert page.size == (300, 200)


def test_a_jpeg_that_is_too_large_is_decoded_smaller(monkeypatch) -> None:
    """The format gives a half, a quarter or an eighth without the whole picture being
    decoded, so the full resolution of a large camera is still read."""
    monkeypatch.setattr(idscan, "MAX_PIXELS", 40_000)
    (page,) = idscan.pages(picture("JPEG", 400, 300), "jpg")
    assert page.size == (200, 150)
    (page,) = idscan.pages(picture("JPEG", 1600, 1200), "jpg")
    assert page.size == (200, 150)


def test_a_jpeg_too_large_for_an_eighth_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(idscan, "MAX_PIXELS", 1_000)
    with pytest.raises(RentalkitError) as refused:
        idscan.pages(picture("JPEG", 1600, 1200), "jpg")
    assert "1600 x 1200 pixels" in str(refused.value)


def test_another_kind_of_picture_that_is_too_large_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(idscan, "MAX_PIXELS", 40_000)
    with pytest.raises(RentalkitError) as refused:
        idscan.pages(picture("PNG", 400, 300), "png")
    assert "400 x 300 pixels" in str(refused.value)


def test_a_page_of_usual_size_is_drawn_at_200_dots_per_inch() -> None:
    assert idscan._page_scale(595, 842) == 200 / 72


def test_a_huge_page_is_drawn_at_no_more_than_the_longest_side() -> None:
    """5000 points a side at 200 dots per inch would be 13889 pixels a side."""
    assert idscan._page_scale(5000, 5000) * 5000 == idscan.MAX_PDF_SIDE
    assert idscan._page_scale(200, 14400) * 14400 == idscan.MAX_PDF_SIDE
    assert idscan._page_scale(0, 0) == 200 / 72


def test_the_page_of_a_pdf_comes_out_within_the_bound(monkeypatch) -> None:
    pytest.importorskip("pypdfium2")
    monkeypatch.setattr(idscan, "MAX_PDF_SIDE", 500)
    (page,) = idscan.pages(pdf_with_page(5000, 2500), "pdf")
    assert page.size == (500, 250)
    (page,) = idscan.pages(pdf_with_page(144, 72), "pdf")
    assert page.size == (400, 200)
