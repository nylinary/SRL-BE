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
