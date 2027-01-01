"""Text out of an uploaded file or a Google Docs link, for "Add material".

The add screen sends a file here, gets plain text back and puts it into the same text box
the user pastes into, so the user sees (and can fix) what was read before the pipeline
runs. Nothing is stored by this module.

Formats:

- **PDF** — the text layer (pdfium); if too many pages have none, the file is a
  scan, and those are rendered and read by OCR, several at a time. In an ordinary book they are
  pictures and are left alone.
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
import concurrent.futures
import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from xml.etree import ElementTree

log = logging.getLogger("srl.api")

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
SCAN_SHARE = 1 / 3          # a PDF with more pages than this without text is a scan (Р97)
MAX_OCR_PAGES = 30          # scanned PDF pages read by OCR, at most
OCR_AT_ONCE = 8             # pages waiting for Claude at the same time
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
    skipped: int = 0   # pages of a scanned PDF that were not read

    def out(self) -> dict:
        return {"title": self.title, "text": self.text, "kind": self.kind,
                "ocr": self.ocr, "skipped": self.skipped, "chars": len(self.text)}


# ------------------------------------------------------------------- files

_SITE = r"(?<![\w.-])(?!asp\.net)(?:[\w-]+\.)+(?:sk|org|net|com|ru|is|li|rs|se|gs|info|cc|pw|ws|club)\b"
_SITES = re.compile(rf"(?i)\s*[(\[][^()\[\]]*(?:{_SITE}|z-?lib(?:rary)?\b|libgen)[^()\[\]]*(?:[)\]]|$)")


def title_of(filename: str) -> str:
    """A material's title out of its file's name: no extension, nor the marks of the sites books
    are downloaded from ("… (z-library.sk, 1lib.sk)", "… -- Anna's Archive")."""
    name = (filename or "").strip().rsplit("/", 1)[-1]
    name = re.sub(r"\.[A-Za-z0-9]{1,8}$", "", name)
    name = _SITES.sub("", name)
    if re.search(r"(?i)--\s*anna.{0,3}s archive\s*$", name):
        name = name.split("--")[0]
    name = re.sub(rf"(?i)[\s_-]+{_SITE}\s*$", "", name)
    if " " not in name.strip():
        name = name.replace("_", " ")
    name = re.sub(r"(\w)_ ", r"\1: ", name)            # "Title_ subtitle": a colon can't be in a name
    for opening, closing in ("()", "[]"):              # a name cut short: "Title (Auth"
        at = name.rfind(opening)
        if at > 0 and closing not in name[at:]:
            name = name[:at]
    return re.sub(r"\s+", " ", name).strip(" -_") or "Untitled"


def extract_file(filename: str, data: bytes, content_type: str = "", *,
                 on_page=None) -> Extracted:
    """``on_page(done, total, ocr)`` is called before every page of a PDF, first for its text
    layer, then again for the pages read by OCR (several at once: ``done`` are ready); what it raises stops the reading."""
    name = (filename or "").strip().rsplit("/", 1)[-1]
    lower = name.lower()
    title = re.sub(r"\.[A-Za-z0-9]{1,8}$", "", name) or "Untitled"
    ctype = (content_type or "").lower()
    if not data:
        raise ExtractError("The file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ExtractError("File too large (max 20 MB).")

    if lower.endswith(".pdf") or data[:5] == b"%PDF-":
        text, ocr, skipped = _pdf(data, on_page)
        return Extracted(title, text, "pdf", ocr, skipped)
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

_PDFIUM = threading.Lock()
"""pdfium is not thread-safe, even on two different documents: one call at a time."""


def _pdf(data: bytes, on_page=None) -> tuple[str, bool, int]:
    """The text layer page by page; in a scan, pages without text go to OCR. → text, used OCR,
    pages of the scan missed."""
    import pypdfium2 as pdfium

    step = on_page or (lambda done, total, ocr: None)
    began = time.monotonic()
    try:
        with _PDFIUM:
            pdf = pdfium.PdfDocument(data)
            total = len(pdf)
    except Exception as error:
        if "password" in str(error).lower():
            raise ExtractError("The PDF is password-protected.") from error
        raise ExtractError("Could not read this PDF.") from error
    try:
        pages: list[str] = []
        scans: list[int] = []
        for i in range(total):
            step(i, total, False)
            try:
                with _PDFIUM:
                    page = pdf[i]
                    text = page.get_textpage().get_text_range().strip()
                    if len(text) < 20 and _is_picture(page):
                        scans.append(i)
            except Exception as error:
                raise ExtractError("Could not read this PDF.") from error
            pages.append(text)
        pages = _join_hyphens(pages)
        layer = time.monotonic() - began
        pictures, written = len(scans), sum(1 for p in pages if len(p) >= 20)
        if pictures <= SCAN_SHARE * (pictures + written):
            scans = []                          # a book with pictures: its text is all here
        read, failed = _ocr_pages(pdf, scans[:MAX_OCR_PAGES], step)
        for i, text in read.items():
            if text:
                pages[i] = text
    finally:
        with _PDFIUM:
            pdf.close()
    skipped = len(scans) - len(read)
    log.warning("pdf: %d pages, text layer %.1f s; %d without text, %d read by %s in %.1f s", total,
                layer, pictures, len(read), ocr_provider(), time.monotonic() - began - layer)
    text = _tidy("\n\n".join(p for p in pages if p))
    if not text:
        raise failed or ExtractError("No text found in this PDF.")
    return text, any(read.values()), skipped


def _is_picture(page) -> bool:
    """Is there anything on a page with no text that OCR could read? Not on an empty page, nor on
    one with a couple of lines drawn on it. Text turned into outlines makes many shapes."""
    import pypdfium2.raw as raw

    kinds = [o.type for o in page.get_objects(filter=(raw.FPDF_PAGEOBJ_IMAGE, raw.FPDF_PAGEOBJ_PATH,
                                                      raw.FPDF_PAGEOBJ_SHADING), max_depth=5)]
    if raw.FPDF_PAGEOBJ_IMAGE not in kinds and len(kinds) < 20:
        return False
    low, high = page.render(scale=0.5, grayscale=True).to_pil().getextrema()
    return high - low > 40                      # an even sheet: the scan of an empty page


# At the end of a line pdfium puts this in place of a hyphen, and no line break after it.
_HYPHEN = re.compile("(\\w+)[\ufffe\x02]\\s*(\\w+)")
_ASKING = re.compile(r"(?i)(как\w*|кто|что|кого|кому|чего|чему|чем|кем|где|куда|когда|откуда|почему|зачем)$")


def _join_hyphens(pages: list[str]) -> list[str]:
    """Words cut at the end of a line become whole: "помо-/щью" → "помощью". A hyphen that belongs
    to the word stays ("когда-то"): the same document shows how it writes the word elsewhere."""
    if not any(_HYPHEN.search(p) for p in pages):
        return pages
    words = {w.lower() for p in pages for w in re.findall(r"\w+(?:-\w+)*", p)}

    def join(m: re.Match) -> str:
        left, right = m[1], m[2]
        whole, hyphened = left + right, f"{left}-{right}"
        if whole.lower() in words:
            return whole
        keep = (hyphened.lower() in words or right[0].isupper() or right[0].isdigit() or left[-1].isdigit()
                or right.lower() in ("нибудь", "либо") or (right.lower() == "то" and _ASKING.match(left)))
        return hyphened if keep else whole

    return [re.sub("[\ufffe\x02]", "-", _HYPHEN.sub(join, p)) for p in pages]


def _ocr_pages(pdf, indexes: list[int], step) -> tuple[dict[int, str], ExtractError | None]:
    """Text of the given pages by index, and the last failure. They are rendered one by one
    (~200 dpi) and recognized side by side; a page that fails is left out, not the whole file."""
    read: dict[int, str] = {}
    failed: ExtractError | None = None
    if not indexes:
        return read, failed
    # Claude only makes us wait; Tesseract takes a core for each page.
    at_once = OCR_AT_ONCE if ocr_provider() == "claude" else min(4, os.cpu_count() or 1)
    pool = concurrent.futures.ThreadPoolExecutor(at_once, thread_name_prefix="srl-ocr")
    waiting: dict[concurrent.futures.Future, int] = {}
    done = 0

    def collect(when: str) -> None:
        nonlocal done, failed
        for future in concurrent.futures.wait(waiting, return_when=when).done:
            i = waiting.pop(future)
            try:
                read[i] = future.result()
            except ExtractError as error:
                failed = error
                log.warning("ocr failed on a page: %s (%s)", error, type(error.__cause__).__name__)
            done += 1
            step(min(done, len(indexes) - 1), len(indexes), True)

    try:
        step(0, len(indexes), True)
        for i in indexes:
            if len(waiting) >= at_once:         # no more sheets in memory than are being read
                collect(concurrent.futures.FIRST_COMPLETED)
            with _PDFIUM:
                image = pdf[i].render(scale=200 / 72).to_pil()
            waiting[pool.submit(_recognize, image)] = i
        while waiting:
            collect(concurrent.futures.FIRST_COMPLETED)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return read, failed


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
    text = _recognize(_open_image(data))
    if not text and not quiet:
        raise ExtractError("No text found in this image.")
    return text


def _open_image(data: bytes):
    """Any supported image, upright."""
    try:
        from PIL import Image, ImageOps

        try:
            from pillow_heif import register_heif_opener

            register_heif_opener()
        except ImportError:  # pragma: no cover - declared dependency
            pass
        image = Image.open(io.BytesIO(data))
        image.load()
        return ImageOps.exif_transpose(image)
    except Exception as error:
        raise ExtractError("Could not open this image.") from error


def _recognize(image) -> str:
    """The text in a Pillow image scaled to MAX_IMAGE_SIDE, or ""."""
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
    buf = io.BytesIO()
    if ocr_provider() == "claude":              # a JPEG is several times smaller on its way there
        image.save(buf, format="JPEG", quality=90)
        return _tidy(_ocr_claude(buf.getvalue()))
    image.save(buf, format="PNG", compress_level=1)
    return _tidy(_ocr_tesseract(buf.getvalue()))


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
                                  capture_output=True, timeout=120,
                                  # one core each: pages are read side by side
                                  env={**os.environ, "OMP_THREAD_LIMIT": "1"})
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


def _ocr_claude(jpeg: bytes) -> str:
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
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(jpeg).decode()}},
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
