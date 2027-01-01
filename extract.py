"""Text out of an uploaded file or a Google Docs link, for "Add material".

The add screen sends a file here, gets plain text back and puts it into the same text box
the user pastes into, so the user sees (and can fix) what was read before the pipeline
runs. Nothing is stored by this module.

Formats:

- **PDF** — the text layer (pypdf); a page without one (a scan) is rendered with pdfium
  and read by OCR.
- **Plain text** — .txt, .md and anything else without NUL bytes.
- **Word** — .docx (paragraphs and table cells, from the XML; no extra library). The old
  binary .doc is refused with a hint to save as .docx.
- **Images** — PNG, JPEG, WEBP, HEIC/HEIF, GIF, BMP, TIFF, read by OCR.
- **Google Docs** — a link to a document opened to "anyone with the link", exported as
  plain text.

OCR (see ``docs/extraction.md``): ``OCR_PROVIDER=claude`` reads images with Claude's
vision (needs ``ANTHROPIC_API_KEY``), ``tesseract`` runs the local Tesseract binary,
``auto`` (the default) picks Claude when the key is set, else Tesseract.
"""

from __future__ import annotations

import base64
import io
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from xml.etree import ElementTree

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_OCR_PAGES = 30          # scanned PDF pages read by OCR, at most
MAX_IMAGE_SIDE = 2600       # px; larger images are scaled down before OCR

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".heic", ".heif", ".gif", ".bmp",
              ".tif", ".tiff")
TEXT_EXTS = (".txt", ".md", ".markdown", ".text", ".csv", ".rst")


class ExtractError(Exception):
    """The file could not be read; the message is shown to the user."""


@dataclass
class Extracted:
    title: str
    text: str
    kind: str          # pdf | text | docx | image | gdoc
    ocr: bool = False  # some of the text came from OCR

    def out(self) -> dict:
        return {"title": self.title, "text": self.text, "kind": self.kind,
                "ocr": self.ocr, "chars": len(self.text)}


# ------------------------------------------------------------------- files

def extract_file(filename: str, data: bytes, content_type: str = "", *,
                 on_page=None) -> Extracted:
    """``on_page(done, total, ocr)`` is called before every page of a PDF, first for its text
    layer, then again for the pages read by OCR; what it raises stops the reading."""
    name = (filename or "").strip().rsplit("/", 1)[-1]
    lower = name.lower()
    title = re.sub(r"\.[A-Za-z0-9]{1,8}$", "", name) or "Untitled"
    ctype = (content_type or "").lower()
    if not data:
        raise ExtractError("The file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ExtractError("File too large (max 20 MB).")

    if lower.endswith(".pdf") or data[:5] == b"%PDF-":
        text, ocr = _pdf(data, on_page)
        return Extracted(title, text, "pdf", ocr)
    if lower.endswith(".docx") or (data[:2] == b"PK" and b"word/" in data[:4000]):
        return Extracted(title, _docx(data), "docx")
    if lower.endswith(".doc"):
        raise ExtractError("Old .doc files are not supported: save it as .docx or PDF.")
    if lower.endswith(IMAGE_EXTS) or ctype.startswith("image/") or _sniff_image(data):
        return Extracted(title, ocr_image(data), "image", True)
    if lower.endswith(TEXT_EXTS) or ctype.startswith("text/") or b"\x00" not in data[:4096]:
        return Extracted(title, _decode_text(data), "text")
    raise ExtractError("Unsupported file type: use PDF, TXT, MD, DOCX or an image.")


def _sniff_image(data: bytes) -> bool:
    head = data[:16]
    return (head.startswith(b"\x89PNG") or head.startswith(b"\xff\xd8\xff")
            or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
            or head[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftypheif", b"ftyphevc")
            or head.startswith(b"GIF8") or head.startswith(b"BM")
            or head[:4] in (b"II*\x00", b"MM\x00*"))


def _decode_text(data: bytes) -> str:
    from reading import _decode_text as decode

    return _tidy(decode(data))


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# --------------------------------------------------------------------- pdf

def _pdf(data: bytes, on_page=None) -> tuple[str, bool]:
    """Text layer page by page; pages without text go to OCR."""
    step = on_page or (lambda done, total, ocr: None)
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception as error:
                raise ExtractError("The PDF is password-protected.") from error
        sheets = list(reader.pages)
    except ExtractError:
        raise
    except Exception as error:
        raise ExtractError("Could not read this PDF.") from error
    pages = []
    for i, sheet in enumerate(sheets):
        step(i, len(sheets), False)
        try:
            pages.append((sheet.extract_text() or "").strip())
        except Exception as error:
            raise ExtractError("Could not read this PDF.") from error

    blank = [i for i, p in enumerate(pages) if len(p) < 20]
    used_ocr = False
    if blank:
        to_read = blank[:MAX_OCR_PAGES]
        for n, (i, png) in enumerate(zip(to_read, _render_pdf_pages(data, to_read))):
            step(n, len(to_read), True)
            text = ocr_image(png, quiet=True)
            if text:
                pages[i] = text
                used_ocr = True
    text = _tidy("\n\n".join(p for p in pages if p))
    if not text:
        raise ExtractError("No text found in this PDF.")
    return text, used_ocr


def _render_pdf_pages(data: bytes, indexes: list[int]):
    """PNG bytes of the given pages at ~200 dpi."""
    try:
        import pypdfium2 as pdfium
    except ImportError:  # pragma: no cover - declared dependency
        return
    pdf = pdfium.PdfDocument(data)
    try:
        for i in indexes:
            image = pdf[i].render(scale=200 / 72).to_pil()
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            yield buf.getvalue()
    finally:
        pdf.close()


# -------------------------------------------------------------------- docx

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            xml = z.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as error:
        raise ExtractError("Could not read this .docx file.") from error
    root = ElementTree.fromstring(xml)
    body = root.find(f"{_W}body")
    lines: list[str] = []
    for block in (body if body is not None else []):
        if block.tag == f"{_W}p":
            lines.append(_paragraph(block))
        elif block.tag == f"{_W}tbl":
            for row in block.iter(f"{_W}tr"):
                cells = [" ".join(_paragraph(p) for p in tc.iter(f"{_W}p")).strip()
                         for tc in row.iter(f"{_W}tc")]
                lines.append(" | ".join(c for c in cells if c))
            lines.append("")
    text = _tidy("\n".join(lines))
    if not text:
        raise ExtractError("No text found in this document.")
    return text


def _paragraph(p) -> str:
    parts: list[str] = []
    for node in p.iter():
        if node.tag == f"{_W}t" and node.text:
            parts.append(node.text)
        elif node.tag == f"{_W}tab":
            parts.append("\t")
        elif node.tag in (f"{_W}br", f"{_W}cr"):
            parts.append("\n")
    text = "".join(parts)
    style = p.find(f"{_W}pPr/{_W}pStyle")
    level = (style.get(f"{_W}val") or "") if style is not None else ""
    m = re.match(r"(?i)heading(\d)", level)
    if m and text.strip():
        return "#" * min(int(m.group(1)), 6) + " " + text.strip()
    if p.find(f"{_W}pPr/{_W}numPr") is not None and text.strip():
        return "- " + text.strip()
    return text


# --------------------------------------------------------------------- ocr

def ocr_provider() -> str:
    choice = os.environ.get("OCR_PROVIDER", "auto").strip().lower() or "auto"
    if choice == "auto":
        return "claude" if os.environ.get("ANTHROPIC_API_KEY", "").strip() else "tesseract"
    return choice


def ocr_image(data: bytes, *, quiet: bool = False) -> str:
    """The text in an image. ``quiet``: return "" instead of raising on "no text"."""
    png = _normalize_image(data)
    provider = ocr_provider()
    text = _ocr_claude(png) if provider == "claude" else _ocr_tesseract(png)
    text = _tidy(text)
    if not text and not quiet:
        raise ExtractError("No text found in this image.")
    return text


def _normalize_image(data: bytes) -> bytes:
    """Any supported image → an RGB PNG no larger than MAX_IMAGE_SIDE, upright."""
    try:
        from PIL import Image, ImageOps

        try:
            from pillow_heif import register_heif_opener

            register_heif_opener()
        except ImportError:  # pragma: no cover - declared dependency
            pass
        image = Image.open(io.BytesIO(data))
        image = ImageOps.exif_transpose(image)
        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")
        image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return buf.getvalue()
    except Exception as error:
        raise ExtractError("Could not open this image.") from error


def _ocr_tesseract(png: bytes) -> str:
    binary = shutil.which("tesseract")
    if not binary:
        raise ExtractError("Text recognition is not available on this server.")
    langs = _tesseract_langs(binary)
    with tempfile.NamedTemporaryFile(suffix=".png") as f:
        f.write(png)
        f.flush()
        try:
            done = subprocess.run([binary, f.name, "stdout", "-l", langs, "--psm", "3"],
                                  capture_output=True, timeout=120)
        except subprocess.TimeoutExpired as error:
            raise ExtractError("Text recognition took too long.") from error
    if done.returncode != 0:
        raise ExtractError("Text recognition failed.")
    return done.stdout.decode("utf-8", errors="replace")


_LANGS: str | None = None


def _tesseract_langs(binary: str) -> str:
    """OCR_LANGS (default rus+eng), limited to the language packs installed."""
    global _LANGS
    if _LANGS is None:
        wanted = os.environ.get("OCR_LANGS", "rus+eng").split("+")
        try:
            out = subprocess.run([binary, "--list-langs"], capture_output=True,
                                 timeout=20).stdout.decode()
            have = set(out.split())
        except Exception:
            have = set()
        langs = [lang for lang in wanted if lang in have] or ["eng"]
        _LANGS = "+".join(langs)
    return _LANGS


def _ocr_claude(png: bytes) -> str:
    try:
        import anthropic
    except ImportError as error:  # pragma: no cover - declared dependency
        raise ExtractError("Text recognition is not available on this server.") from error
    model = (os.environ.get("OCR_MODEL") or os.environ.get("LLM_MODEL_CHEAP")
             or "claude-haiku-5-5").strip()
    client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", "").strip())
    try:
        reply = client.messages.create(
            model=model, max_tokens=8000,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                             "data": base64.b64encode(png).decode()}},
                {"type": "text", "text": (
                    "Transcribe all text in this image exactly, in its original language "
                    "and reading order. Keep headings, lists and paragraphs as Markdown. "
                    "Output only the text. If there is no text, output nothing.")},
            ]}],
        )
    except Exception as error:
        raise ExtractError("Text recognition failed.") from error
    return "".join(getattr(b, "text", "") for b in reply.content)


# ------------------------------------------------------------- google docs

_GDOC = re.compile(r"docs\.google\.com/document/(?:u/\d+/)?d/([A-Za-z0-9_-]{20,})")


def extract_url(url: str) -> Extracted:
    match = _GDOC.search(url or "")
    if not match:
        raise ExtractError("Paste a link to a Google Docs document.")
    import httpx

    doc_id = match.group(1)
    export = f"https://docs.google.com/document/d/{doc_id}/export?format=txt"
    try:
        response = httpx.get(export, follow_redirects=True, timeout=30)
    except httpx.HTTPError as error:
        raise ExtractError("Could not reach Google Docs.") from error
    ctype = response.headers.get("content-type", "")
    if response.status_code != 200 or "text/plain" not in ctype:
        raise ExtractError(
            "Could not open the document: in Google Docs choose Share → "
            "\"Anyone with the link\" and try again.")
    text = _tidy(response.content.decode("utf-8-sig", errors="replace"))
    if not text:
        raise ExtractError("The document is empty.")
    title = "Google Doc"
    disposition = response.headers.get("content-disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)", disposition) or re.search(
        r'filename="([^"]+)"', disposition)
    if m:
        from urllib.parse import unquote

        title = re.sub(r"\.txt$", "", unquote(m.group(1))) or title
    return Extracted(title, text, "gdoc")
