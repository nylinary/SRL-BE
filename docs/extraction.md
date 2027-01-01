# Text out of files (uploads on "Add material")

The add screen (web `/add`, mobile `add`) takes pasted text **or** a file / a Google Docs
link. Files go through `extract.py`: it returns plain text, the client puts it into the
text box, the user checks it, and the source is created with `POST /api/sources` exactly
as for pasted text. So the pipeline never sees a file, and nothing about a file is stored.

| Input | How it is read |
|---|---|
| PDF | Text layer via `pypdfium2` (pdfium); words cut at a line end are joined. Pages with no text but with something drawn on them are left alone as pictures, unless they are more than a third of the non-empty pages: then the file is a scan, and each of them is rendered at 200 dpi and read by OCR, side by side (8 at once with Claude), at most 30 pages per file; the rest are counted in `skipped`. Password-protected PDFs are refused. |
| TXT, MD (and any NUL-free text) | Decoded as UTF-16 (with BOM), UTF-8, cp1251, latin-1 — the same rules as reading uploads. |
| DOCX | `word/document.xml` read directly (no library): paragraphs, line breaks, tables (`a | b`), headings → `#`, list items → `- `. Old binary `.doc` is refused with a hint. |
| Images: PNG, JPEG, WEBP, HEIC/HEIF, GIF, BMP, TIFF | Pillow (+ `pillow-heif` for iPhone photos), EXIF rotation applied, scaled to ≤ 2600 px, then OCR. |
| Google Docs link | `docs.google.com/document/d/<id>` → `…/export?format=txt`. Works only for documents shared as "Anyone with the link"; otherwise the user gets that hint. The title comes from the export's file name. |

Limit: 20 MB per file. The extracted text is still capped at 200 000 characters by
`POST /api/sources`; the client shows the counter.

## OCR

`OCR_PROVIDER` picks the engine:

- `tesseract` — the open-source Tesseract binary on the server (free). Good on screenshots
  and printed text, weak on handwriting and skewed photos. Languages: `OCR_LANGS`
  (default `rus+eng`), limited to the packs installed. On Railway the binary comes from
  `RAILPACK_DEPLOY_APT_PACKAGES="tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng"`
  (a service variable; Railpack installs those apt packages into the runtime image).
- `claude` — Claude's vision reads the image (`OCR_MODEL`, default the cheap tier,
  `claude-haiku-5-5`). Best on photos of notes and handwriting; roughly $0.001–0.01 per
  image. Needs `ANTHROPIC_API_KEY`.
- `auto` (default) — `claude` when `ANTHROPIC_API_KEY` is set, else `tesseract`.

Locally: `brew install tesseract` (English only); `brew install tesseract-lang` adds every
language (~650 MB) — not needed for the tests.

## API

`POST /api/extract` (multipart, field `file`) and `POST /api/extract/url` (`{url}`), both
🔐, return `{title, text, kind, ocr, skipped, chars}` with `kind` one of `pdf`, `text`, `docx`,
`image`, `gdoc`; `ocr` is true when some text came from OCR (the client then asks the
user to check it). Errors are `400` with a readable `detail`, `413` over 20 MB.

The mobile app uses `/api/extract/jobs/{id}` instead (`extract_jobs.py`): the file is handed
over under a client-made UUID, read in a pool of two threads, and its progress is polled, so a
lost connection loses nothing. Then `/api/sources/from-files` makes the material on the server; the
text never goes to the phone. Jobs live in memory for 15 minutes.

Tests: `uv run python tests/test_extract.py` (no DB, no network; the OCR checks SKIP
without `tesseract`).
