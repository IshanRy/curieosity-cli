"""Reading a file into passages Curieosity can search.

In the web app this runs in the BROWSER (pdf.js, the docx/pptx readers, MiniLM
embeddings on the device), so the server never had a copy of it. Locally it has
to exist in Python, and this is it:

  .pdf          pdfminer.six, page by page; pypdf if pdfminer isn't installed or
                fails. Revision-site PDFs are usually encrypted with an empty
                password ("can view, can't edit"): both open those (it needs the
                `cryptography` package for AES). pdfminer goes first because it
                spaces words by where the letters sit on the page — PDFs that
                store no space characters come out of pypdf as
                "Thesmallestcomponentofanelement…", which no search can match.
                A scanned PDF with no text layer reads as empty — no OCR here
                yet, and you are told so.
  .docx         python-docx, paragraphs and tables
  .pptx         python-pptx, every text frame, slide by slide
  .txt .md      read as is
  .html .htm    tags stripped

Passages are cut on paragraph boundaries to about 1,200 characters, carrying
the last paragraph of one into the next so a definition split across the cut
is still whole in one of them. Each passage remembers its page or slide.
"""
from __future__ import annotations

import hashlib
import html as _html
import logging
import os
import re

# pypdf and pdfminer log every malformed file to the console; the caller reports it once, readably.
logging.getLogger("pypdf").setLevel(logging.CRITICAL)
logging.getLogger("pdfminer").setLevel(logging.CRITICAL)

# Bumped whenever a reader gets better, so files that failed before are tried again
# (notebooks.sync otherwise skips a failed file until it changes).
READER_VERSION = 3          # 3: scanned pages, pictures and diagrams (figures.py)

TARGET_CHARS = 1200
IMAGES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff")
SUPPORTED = (".pdf", ".docx", ".pptx", ".txt", ".md", ".markdown", ".html", ".htm") + IMAGES


class IngestError(Exception):
    pass


def sha_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def read_pages(path: str) -> list:
    """[(page_label, text)] for one file."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        return _read_pdf(path)
    if ext == ".docx":
        try:
            import docx
        except ImportError as e:
            raise IngestError("Reading .docx needs python-docx: pip install python-docx") from e
        d = docx.Document(path)
        parts = [p.text for p in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                parts.append(" | ".join(c.text.strip() for c in row.cells))
        return [("", "\n".join(parts))]
    if ext == ".pptx":
        try:
            from pptx import Presentation
        except ImportError as e:
            raise IngestError("Reading .pptx needs python-pptx: pip install python-pptx") from e
        out = []
        for i, slide in enumerate(Presentation(path).slides):
            texts = [sh.text_frame.text for sh in slide.shapes if getattr(sh, "has_text_frame", False)]
            out.append((f"slide {i + 1}", "\n".join(texts)))
        return out
    if ext in (".txt", ".md", ".markdown"):
        with open(path, encoding="utf-8", errors="replace") as fh:
            return [("", fh.read())]
    if ext in IMAGES:
        return []                       # all picture: figures.read reads it (OCR or a vision model)
    if ext in (".html", ".htm"):
        with open(path, encoding="utf-8", errors="replace") as fh:
            return [("", html_to_text(fh.read()))]
    raise IngestError(f"Can't read {ext or 'that'} files yet (try: {', '.join(SUPPORTED)})")


def html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style|noscript).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</h[1-6]>|</li>", "\n", s)
    return _html.unescape(re.sub(r"<[^>]+>", " ", s))


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\x00", "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"-\n(?=[a-z])", "", text)          # words hyphenated across a line
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def chunk(pages: list, target: int = TARGET_CHARS) -> list:
    """[(page, text)] passages of about `target` characters."""
    out = []
    for page, text in pages:
        paras = [p.strip() for p in re.split(r"\n\s*\n|\n(?=[A-Z0-9•\-–*])", _clean(text)) if p.strip()]
        buf: list = []
        size = 0
        for para in paras:
            while len(para) > target * 1.5:              # one enormous paragraph
                cut = para.rfind(". ", 0, target)
                cut = cut + 1 if cut > target // 3 else target
                paras_head, para = para[:cut].strip(), para[cut:].strip()
                if buf:
                    out.append((page, "\n".join(buf)))
                    buf, size = [], 0
                out.append((page, paras_head))
            if size + len(para) > target and buf:
                out.append((page, "\n".join(buf)))
                tail = buf[-1] if len(buf[-1]) < target // 3 else ""
                buf, size = ([tail] if tail else []), len(tail)
            buf.append(para)
            size += len(para) + 1
        if buf and (len(buf) > 1 or not out or out[-1][1] != buf[0]):
            out.append((page, "\n".join(buf)))
    return [(p, t) for p, t in out if len(t) >= 40]


_GLUED = re.compile(r"[A-Za-z]{22,}")


def _read_pdf(path: str) -> list:
    pages, why = None, ""
    try:
        pages = _pdf_pdfminer(path)
    except IngestError:
        raise
    except ImportError:
        why = "pdfminer.six isn't installed"
    except Exception as e:  # noqa: BLE001 — a file pdfminer chokes on may still open in pypdf
        why = f"pdfminer couldn't read it ({type(e).__name__})"
    if pages and sum(len(t.strip()) for _, t in pages) >= 40:
        return pages
    try:
        return _pdf_pypdf(path)
    except IngestError as e:
        raise IngestError(str(e) + (f" (and {why})" if why else "")) from e


def _pdf_pdfminer(path: str) -> list:
    from pdfminer.high_level import extract_pages
    from pdfminer.layout import LAParams, LTTextContainer
    try:
        from pdfminer.pdfdocument import PDFPasswordIncorrect
    except ImportError:  # older pdfminer
        PDFPasswordIncorrect = ()  # noqa: N806
    out = []
    try:
        for i, layout in enumerate(extract_pages(path, password="", laparams=LAParams())):
            text = "".join(el.get_text() for el in layout if isinstance(el, LTTextContainer))
            out.append((f"p.{i + 1}", text))
    except PDFPasswordIncorrect as e:
        raise IngestError("This PDF needs a password to open. Save an unlocked copy and drop that in.") from e
    return out


def _pdf_pypdf(path: str) -> list:
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise IngestError("Reading PDFs needs pdfminer.six or pypdf: pip install pdfminer.six") from e
    reader = PdfReader(path)
    if reader.is_encrypted:
        try:
            ok = reader.decrypt("")
        except Exception as e:  # noqa: BLE001 — pypdf raises DependencyError without `cryptography`
            if type(e).__name__ == "DependencyError":
                raise IngestError("This PDF is encrypted (most revision-site PDFs are). Opening it needs "
                                  "one more package: pip install cryptography") from e
            raise
        if not ok:
            raise IngestError("This PDF needs a password to open. Save an unlocked copy and drop that in.")
    pages = [(f"p.{i + 1}", page.extract_text() or "") for i, page in enumerate(reader.pages)]
    return pages


def read_file(path: str, see=None) -> list:
    """Passages from one file. Raises IngestError with a readable reason.
    see(path, pages) -> pages: adds what the file's pictures say (figures.read)."""
    pages = read_pages(path)
    if see:
        pages = see(path, pages)
    chunks = chunk(pages)
    if not chunks:
        # Pieces under 40 characters are dropped as slivers (page numbers, headers), but a
        # file that is only a line or two is still notes.
        text = " ".join(" ".join(str(t or "").split()) for _, t in pages).strip()
        if len(text) >= 10:
            return [(pages[0][0] if pages else "", text)]
    if not chunks:
        if path.lower().endswith(".pdf") or path.lower().endswith(IMAGES):
            raise IngestError("No text could be read from this — it's a scan or a picture, and there's no "
                              "OCR here (Mac only: pip install ocrmac) or vision model (`curieosity setup` with "
                              "Groq or OpenAI) to read it.")
        raise IngestError("There's no readable text in this file.")
    return chunks


def files_under(paths) -> list:
    """Every supported file in `paths` (files, or folders searched recursively)."""
    out = []
    for p in paths:
        p = os.path.expanduser(p)
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                out += [os.path.join(root, f) for f in sorted(files)
                        if f.lower().endswith(SUPPORTED) and not f.startswith(".")]
        else:
            out.append(p)
    return out
