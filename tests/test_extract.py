"""Upload text extraction checks: `python tests/test_extract.py`.

No DB, no network. The OCR checks need the `tesseract` binary and SKIP without it.
"""

from __future__ import annotations

import io
import os
import shutil
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import extract  # noqa: E402
from extract import ExtractError, extract_file  # noqa: E402

HAS_TESSERACT = bool(shutil.which("tesseract"))


def raises(fn, *args):
    try:
        fn(*args)
    except ExtractError:
        return
    raise AssertionError("expected ExtractError")


def _docx(body: str) -> bytes:
    xml = ('<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/'
           'wordprocessingml/2006/main"><w:body>' + body + '</w:body></w:document>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", xml)
    return buf.getvalue()


def _image(text: str, fmt: str = "PNG") -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (1400, 220), "white")
    try:
        font = ImageFont.load_default(size=64)
    except TypeError:  # old Pillow
        font = ImageFont.load_default()
    ImageDraw.Draw(image).text((40, 60), text, fill="black", font=font)
    buf = io.BytesIO()
    image.save(buf, format=fmt)
    return buf.getvalue()


def test_text_and_markdown():
    r = extract_file("notes.md", "# Title\r\n\r\n\r\n\r\nBody  \n".encode())
    assert (r.kind, r.title, r.text) == ("text", "notes", "# Title\n\nBody")
    assert extract_file("x.txt", "Привет".encode("cp1251")).text == "Привет"


def test_docx_headings_lists_tables():
    w = ('<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Intro</w:t></w:r></w:p>'
         '<w:p><w:r><w:t xml:space="preserve">Hello </w:t></w:r><w:r><w:t>world</w:t></w:r></w:p>'
         '<w:p><w:pPr><w:numPr/></w:pPr><w:r><w:t>item</w:t></w:r></w:p>'
         '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>a</w:t></w:r></w:p></w:tc>'
         '<w:tc><w:p><w:r><w:t>b</w:t></w:r></w:p></w:tc></w:tr></w:tbl>')
    r = extract_file("Doc.docx", _docx(w))
    assert r.kind == "docx"
    assert r.text == "# Intro\nHello world\n- item\na | b"


def test_rejects_empty_and_old_doc():
    raises(extract_file, "a.txt", b"")
    raises(extract_file, "a.doc", b"\xd0\xcf\x11\xe0" + b"\x00" * 100)


def test_image_ocr():
    for fmt in ("PNG", "JPEG", "WEBP"):
        r = extract_file(f"shot.{fmt.lower()}", _image("Spaced repetition works", fmt))
        assert r.kind == "image" and r.ocr
        assert "repetition" in r.text.lower(), (fmt, r.text)


def test_heic_ocr():
    from pillow_heif import register_heif_opener

    register_heif_opener()
    r = extract_file("IMG_0001.HEIC", _image("Spaced repetition works", "HEIF"))
    assert "repetition" in r.text.lower()


def test_scanned_pdf_goes_to_ocr():
    from PIL import Image

    buf = io.BytesIO()
    Image.open(io.BytesIO(_image("Forgetting curve"))).save(buf, format="PDF")
    r = extract_file("scan.pdf", buf.getvalue())
    assert r.kind == "pdf" and r.ocr and "forgetting" in r.text.lower()


def test_google_docs_link_validation():
    raises(extract.extract_url, "https://example.com/doc")


def test_provider_choice():
    saved = {k: os.environ.pop(k, None) for k in ("ANTHROPIC_API_KEY", "OCR_PROVIDER")}
    try:
        assert extract.ocr_provider() == "tesseract"
        os.environ["ANTHROPIC_API_KEY"] = "k"
        assert extract.ocr_provider() == "claude"
        os.environ["OCR_PROVIDER"] = "tesseract"
        assert extract.ocr_provider() == "tesseract"
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v


def _pdf(pages: int) -> bytes:
    """A PDF with a line of text on every page."""
    objects = [b"<</Type/Catalog/Pages 2 0 R>>", b"", b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    kids = []
    for n in range(pages):
        text = f"BT /F1 12 Tf 20 100 Td (This is the text of page {n + 1}) Tj ET".encode()
        objects.append(b"<</Length %d>>stream\n%s\nendstream" % (len(text), text))
        objects.append(b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents %d 0 R"
                       b"/Resources<</Font<</F1 3 0 R>>>>>>" % len(objects))
        kids.append(b"%d 0 R" % len(objects))
    objects[1] = b"<</Type/Pages/Count %d/Kids[%s]>>" % (pages, b" ".join(kids))
    out, at = b"%PDF-1.4\n", []
    for n, body in enumerate(objects, 1):
        at.append(len(out))
        out += b"%d 0 obj%s\nendobj\n" % (n, body)
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % a for a in at)
    return out + b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objects) + 1, start)


def test_pdf_tells_its_pages():
    seen = []
    r = extract_file("book.pdf", _pdf(3), on_page=lambda *step: seen.append(step))
    assert "page 1" in r.text and "page 3" in r.text and not r.ocr, r.text
    assert seen == [(0, 3, False), (1, 3, False), (2, 3, False)], seen


def test_pdf_words_cut_at_the_line_end():
    join = extract._join_hyphens
    assert join(["помо\ufffeщью, когда\ufffeто, мес\ufffeто"]) == ["помощью, когда-то, место"]
    assert join(["well\ufffeknown", "a well-known fact"])[0] == "well-known"
    assert join(["Python\ufffe3"]) == ["Python-3"]


def test_scans_are_read_side_by_side_and_misses_counted():
    from PIL import Image, ImageDraw

    def sheet(mark: bool):
        image = Image.new("RGB", (300, 400), "white")
        if mark:
            ImageDraw.Draw(image).rectangle((50, 50, 200, 200), fill="black")
        return image

    buf = io.BytesIO()
    sheets = [sheet(n != 1) for n in range(extract.MAX_OCR_PAGES + 4)]      # page 2 is empty
    sheets[0].save(buf, format="PDF", save_all=True, append_images=sheets[1:])
    calls, seen = [], []

    def fake(image):
        calls.append(1)
        if len(calls) == 3:
            raise ExtractError("Text recognition failed.")
        return "words on a scanned page"

    real, extract._recognize = extract._recognize, fake
    try:
        r = extract_file("scan.pdf", buf.getvalue(), on_page=lambda *step: seen.append(step))
    finally:
        extract._recognize = real
    assert len(calls) == extract.MAX_OCR_PAGES and r.ocr, len(calls)
    assert r.skipped == 4, r.skipped            # three over the limit and the one that failed
    assert seen[-1] == (29, 30, True), seen[-1]


def test_jobs_outlive_the_request():
    from extract_jobs import ExtractJobs

    jobs = ExtractJobs()
    job = jobs.start("me", "a", "book.pdf", _pdf(2), "application/pdf")
    assert jobs.start("me", "a", "book.pdf", b"other", "") is job, "the same id is the same file"
    job.future.result(20)
    out = jobs.get("me", "a").out()
    assert out["status"] == "done" and "page 2" in job.result.text and out["pages"] == 2, out
    assert jobs.get("someone", "a") is None
    bad = jobs.start("me", "b", "x.bin", b"\x00\x01", "")
    bad.future.result(20)
    assert bad.out()["status"] == "failed" and bad.error.startswith("Unsupported"), bad.out()
    jobs.cancel("me", "a")
    assert jobs.get("me", "a") is None
    from extract_jobs import MAX_PER_USER
    for n in range(MAX_PER_USER + 2):
        jobs.start("me", str(n), "t.txt", b"text", "text/plain").future.result(20)
    assert jobs.get("me", "1") is None and jobs.get("me", str(MAX_PER_USER + 1)) is not None


def test_pictures_in_a_book_are_not_read():
    import pypdfium2 as pdfium
    from PIL import Image, ImageDraw

    def book(written: int, pictures: int) -> bytes:
        image = Image.new("RGB", (300, 400), "white")
        ImageDraw.Draw(image).rectangle((50, 50, 200, 200), fill="black")
        buf, out = io.BytesIO(), io.BytesIO()
        image.save(buf, format="PDF", save_all=True, append_images=[image] * (pictures - 1))
        pdf = pdfium.PdfDocument(_pdf(written))
        pdf.import_pages(pdfium.PdfDocument(buf.getvalue()))
        pdf.save(out)
        return out.getvalue()

    calls = []
    real, extract._recognize = extract._recognize, lambda image: calls.append(1) or "words on a scanned page"
    try:
        r = extract_file("book.pdf", book(4, 2))        # a third: pictures
        assert not calls and not r.ocr and r.skipped == 0 and "page 4" in r.text, r
        r = extract_file("scan.pdf", book(3, 2))        # more: a scan with some pages typed
        assert len(calls) == 2 and r.ocr and "page 3" in r.text and "scanned" in r.text, r
    finally:
        extract._recognize = real


def test_title_of_a_file():
    of = extract.title_of
    assert of("Терапия самооценки (Мелани Фен. (z-library.sk_ 1lib.sk_ z-lib.sk).pdf") == "Терапия самооценки"
    assert of("Clean Code (Robert C. Martin) (z-lib.org).pdf") == "Clean Code (Robert C. Martin)"
    assert of("Мой_конспект_по_БД.pdf") == "Мой конспект по БД"
    assert of("Веб на Python (Node.js, ASP.NET).pdf") == "Веб на Python (Node.js, ASP.NET)"
    assert of("") == "Untitled"


OCR_TESTS = {"test_image_ocr", "test_heic_ocr", "test_scanned_pdf_goes_to_ocr"}

if __name__ == "__main__":
    os.environ["OCR_PROVIDER"] = "tesseract"
    for name, fn in list(globals().items()):
        if not name.startswith("test_"):
            continue
        if name in OCR_TESTS and not HAS_TESSERACT:
            print(f"SKIP {name} (no tesseract)")
            continue
        fn()
        print(f"ok   {name}")
