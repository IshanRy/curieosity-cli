"""Reading what isn't text: scanned pages, photos of notes, diagrams and figures.

The web app did this with Docling (layout + OCR) and a vision model per figure.
Here it's split by what each job needs:

  scanned pages, photos of notes   Apple's Vision text recognition, on your Mac
                                   (fast, free, offline). Without it (not a Mac, or
                                   the package missing) the vision model reads them.
  diagrams, graphs, figures        a vision model from your provider chain: Gemini,
                                   or Groq's vision model. Its description is stored
                                   as a passage ("p.3 figure: a velocity-time graph…"),
                                   so search, the tutor and quizzes can use it.

What counts as a figure (the web app's rules): an image at least ~200×100 that
isn't repeated on several pages (that's a logo, header or watermark), or a page
drawn with lots of vector paths (a diagram made in the PDF, not pasted in). A
page with almost no text but something drawn or pasted on it is a scan.

Every description is cached by the picture's bytes, so a figure is never paid for
twice. Figures that couldn't be read (rate limit, no vision model) are listed, and
retried later by `retry_pending`, at most every RETRY_AFTER seconds.
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import time

import prompts

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff")
MIN_AREA, MIN_SIDE = 20000, 60          # smaller than this is a bullet, an icon, a sliver
SCAN_CHARS = 60                          # a page with less text than this, but something on it, is a scan
DIAGRAM_PATHS = 120                      # a page drawn with at least this many vector paths has a diagram
MAX_VISUALS = 30                         # per file: a 200-page textbook isn't described figure by figure
RENDER_SCALE = 2.0                       # ~144 dpi: enough for OCR and for a model to read labels
MAX_SIDE = 1600                          # images are shrunk to this before they're sent
OCR_ENOUGH = 80                          # OCR text shorter than this: let the vision model read it instead
RETRY_AFTER = 15 * 60


def _png(img) -> bytes:
    img = img.convert("RGB")
    if max(img.size) > MAX_SIDE:
        r = MAX_SIDE / max(img.size)
        img = img.resize((int(img.width * r), int(img.height * r)))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _big_enough(img) -> bool:
    w, h = img.size
    return w * h >= MIN_AREA and min(w, h) >= MIN_SIDE


def _fingerprint(img) -> str:
    """Same picture at the same size: the same header/logo on every page."""
    small = img.convert("L").resize((16, 16))
    return hashlib.sha1(small.tobytes() + str(img.size).encode()).hexdigest()


# ── finding the pictures ────────────────────────────────────────────────────
def extract(path: str, pages: list) -> list:
    """The pictures in one file worth reading. pages = the text already read, [(label, text)].
    -> [{"page": label, "kind": "scan"|"photo"|"figure"|"diagram", "png": bytes}]"""
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in IMAGE_EXTS:
            from PIL import Image
            with Image.open(path) as im:
                im.load()
                return [{"page": "", "kind": "photo", "png": _png(im)}]
        if ext == ".pdf":
            return _pdf(path, pages)
        if ext == ".docx":
            return _office(path, "word/media/", "")
        if ext == ".pptx":
            return _pptx(path)
    except ImportError:
        return []
    return []


def _pdf(path, pages):
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw
    text_of = {label: (t or "") for label, t in pages}
    doc = pdfium.PdfDocument(path, password="")
    found, seen_on, drawn = [], {}, []
    try:
        for i in range(len(doc)):
            if len(found) + len(drawn) >= MAX_VISUALS * 2:
                break                       # a long textbook: enough figures to read for now
            page = doc[i]
            label = f"p.{i + 1}"
            text = text_of.get(label, "")
            images, paths = [], 0
            for obj in page.get_objects(max_depth=2):
                if obj.type == raw.FPDF_PAGEOBJ_IMAGE:
                    try:
                        images.append(obj.get_bitmap(render=True).to_pil())
                    except Exception:  # noqa: BLE001 — one undecodable image isn't a failed file
                        continue
                elif obj.type == raw.FPDF_PAGEOBJ_PATH:
                    paths += 1
            if len(text.strip()) < SCAN_CHARS and (images or paths > 10):
                found.append({"page": label, "kind": "scan",
                              "png": _png(page.render(scale=RENDER_SCALE).to_pil())})
                continue
            for im in images:
                if _big_enough(im):
                    fp = _fingerprint(im)
                    seen_on.setdefault(fp, set()).add(label)
                    found.append({"page": label, "kind": "figure", "png": _png(im), "fp": fp})
            if paths >= DIAGRAM_PATHS:
                drawn.append((i, label))
        # The same picture on more than one page is a header, footer or watermark.
        found = [f for f in found if not f.get("fp") or len(seen_on.get(f["fp"], ())) < 2]
        # A page drawn with many vector paths and no real figure on it: the drawing is the
        # diagram, so the page is rendered (decided after the logos are dropped).
        with_figure = {f["page"] for f in found}
        for i, label in drawn:
            if label not in with_figure:
                found.append({"page": label, "kind": "diagram",
                              "png": _png(doc[i].render(scale=RENDER_SCALE).to_pil())})
    finally:
        doc.close()
    order = {f"p.{i + 1}": i for i in range(10000)}
    return sorted(found, key=lambda f: order.get(f["page"], 0))[:MAX_VISUALS]


def _office(path, prefix, label):
    import zipfile
    from PIL import Image
    out = []
    with zipfile.ZipFile(path) as z:
        for name in sorted(z.namelist()):
            if not name.startswith(prefix) or not name.lower().endswith(IMAGE_EXTS):
                continue
            try:
                with Image.open(io.BytesIO(z.read(name))) as im:
                    im.load()
                    if _big_enough(im):
                        out.append({"page": label, "kind": "figure", "png": _png(im)})
            except Exception:  # noqa: BLE001 — an EMF/WMF or a broken image: skip it
                continue
            if len(out) >= MAX_VISUALS:
                break
    return out


def _pptx(path):
    from PIL import Image
    from pptx import Presentation
    out, seen = [], {}
    for i, slide in enumerate(Presentation(path).slides):
        for sh in slide.shapes:
            img = getattr(sh, "image", None) if sh.shape_type == 13 else None    # 13 = picture
            if img is None:
                continue
            try:
                with Image.open(io.BytesIO(img.blob)) as im:
                    im.load()
                    if not _big_enough(im):
                        continue
                    fp = _fingerprint(im)
                    seen.setdefault(fp, set()).add(i)
                    out.append({"page": f"slide {i + 1}", "kind": "figure", "png": _png(im), "fp": fp})
            except Exception:  # noqa: BLE001
                continue
    return [f for f in out if len(seen.get(f["fp"], ())) < 2][:MAX_VISUALS]


# ── reading them ────────────────────────────────────────────────────────────
def ocr_available() -> bool:
    try:
        import importlib.util
        return importlib.util.find_spec("ocrmac") is not None
    except Exception:  # noqa: BLE001
        return False


def ocr(png: bytes) -> str:
    """Text in a picture, by Apple's Vision framework. "" when it isn't available."""
    try:
        from ocrmac import ocrmac
        from PIL import Image
    except ImportError:
        return ""
    try:
        with Image.open(io.BytesIO(png)) as im:
            rows = ocrmac.OCR(im.copy(), recognition_level="accurate").recognize()
    except Exception:  # noqa: BLE001
        return ""
    # Vision's boxes start at the bottom left: top of the page first, then left to right.
    rows = sorted(rows, key=lambda r: (-round(r[2][1] + r[2][3], 2), r[2][0]))
    return "\n".join(str(r[0]) for r in rows if str(r[0]).strip())


_ASK = {
    "scan": "This is a page of a student's notes. Transcribe every word of text on it, in reading order. "
            "Then, for any diagram, graph or table on it, add a line starting 'Figure:' describing it.",
    "photo": "This is a picture from a student's study notes. If it is mostly text, transcribe it. If it is a "
             "diagram, graph, table or figure, describe it so a student could revise from the description.",
    "figure": "This figure is from a student's study notes. Describe what it shows so a student could revise "
              "from the description alone.",
    "diagram": "This page of a student's notes contains a diagram drawn on it. Describe the diagram(s) only, "
               "not the paragraphs of text, so a student could revise from the description alone.",
}


def describe(curieosity, png: bytes, kind: str, hint: str = "") -> str:
    """What a vision model reads in one picture. Raises on failure (so it can be retried)."""
    url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    ask = _ASK.get(kind, _ASK["figure"]) + (f" Context from the same page: {hint[:300]}" if hint else "")
    return curieosity.llm.see(url, prompts.get("_VISION_SYSTEM"), ask,
                         max_tokens=2400 if kind == "scan" else 900).strip()


def _key(png, kind):
    """By the picture's own bytes: the same diagram in an edited copy of the file isn't paid for again.
    Each file's keys are listed under figsrc:<file sha>, so forgetting the file forgets them too."""
    return f"figure:{kind}:{hashlib.sha256(png).hexdigest()}"


def read(curieosity, path: str, pages: list, src_sha: str, progress=None) -> tuple:
    """Add what the pictures say to `pages`. -> (pages, stats)
    stats = {found, read, ocr, failed: [(page, kind)], no_model: bool}"""
    stats = {"found": 0, "read": 0, "ocr": 0, "failed": [], "no_model": False}
    if not curieosity.cfg.get("read_images", True):
        return pages, stats
    visuals = extract(path, pages)
    stats["found"] = len(visuals)
    if not visuals:
        return pages, stats
    can_see = curieosity.llm.can_see()
    stats["no_model"] = not can_see
    out = [list(p) for p in pages]
    by_label = {p[0]: p for p in out}
    keys = []
    for n, v in enumerate(visuals):
        if progress:
            try:
                progress(n, len(visuals), "pictures")
            except Exception:  # noqa: BLE001
                pass
        key = _key(v["png"], v["kind"])
        keys.append(key)
        text = curieosity.store.cache_get(key)
        if text is None and v["kind"] in ("scan", "photo"):
            t = ocr(v["png"])
            if len(t) >= OCR_ENOUGH:
                text = t
                stats["ocr"] += 1
        if text is None and can_see:
            try:
                text = describe(curieosity, v["png"], v["kind"], by_label.get(v["page"], ["", ""])[1][:300])
            except Exception:  # noqa: BLE001 — rate limit, a provider down: try again later
                text = None
        if text is None:
            stats["failed"].append((v["page"], v["kind"]))
            continue
        curieosity.store.cache_put(key, text, ttl=0)
        stats["read"] += 1
        if not text.strip():
            continue
        if v["kind"] in ("scan", "photo") and v["page"] in by_label:
            by_label[v["page"]][1] = (by_label[v["page"]][1] + "\n\n" + text).strip()
        elif v["kind"] in ("scan", "photo"):
            row = [v["page"], text]
            out.append(row)
            by_label[v["page"]] = row
        else:
            out.append([(v["page"] + " figure").strip(), "Figure: " + text])
    if keys:
        curieosity.store.cache_put(f"figsrc:{src_sha}", keys, ttl=0)
    return [tuple(p) for p in out], stats


def mark_pending(curieosity, src_sha, path, failed):
    curieosity.store.cache_put(f"figpending:{src_sha}", {"path": path, "n": len(failed), "after": time.time() + RETRY_AFTER},
                          ttl=0)


def retry_pending(curieosity, on_event=None) -> int:
    """Read figures that failed earlier (rate limit, no model then). -> how many were added."""
    from . import ingest, library
    rows = curieosity.store._all("SELECT key, value FROM cache WHERE key LIKE 'figpending:%'")
    added = 0
    import json as _json
    for r in rows:
        try:
            info = _json.loads(r["value"])
        except ValueError:
            continue
        sha = r["key"].split(":", 1)[1]
        src = curieosity.store.source_by_sha(sha)
        if not src or not os.path.exists(info.get("path", "")):
            curieosity.store._x("DELETE FROM cache WHERE key = ?", (r["key"],))
            continue
        if info.get("after", 0) > time.time() or not curieosity.llm.can_see():
            continue
        text_pages = ingest.read_pages(info["path"])
        pages, st = read(curieosity, info["path"], text_pages, sha)
        new = [(p, t) for p, t in pages if p.endswith("figure") or (p, t) not in text_pages]
        have = {row["text"] for row in curieosity.store._all("SELECT text FROM chunks WHERE source_id = ?", (src["id"],))}
        chunks = [c for c in ingest.chunk(new) if c[1] not in have]
        if chunks:
            vecs, model = library._embed(curieosity, chunks)
            curieosity.store.add_chunks(src["id"], chunks, vecs, model)
            added += len(chunks)
            if on_event:
                on_event({"kind": "figures", "name": src["name"], "chunks": len(chunks)})
        if st["failed"]:
            mark_pending(curieosity, sha, info["path"], st["failed"])
        else:
            curieosity.store._x("DELETE FROM cache WHERE key = ?", (r["key"],))
    return added
