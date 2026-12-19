"""Adding things to your notes: a file, a folder, a web page or pasted text.

Each one is read (ingest), cut into passages, embedded when an embedding model
is set up, and stored (store). The same file added twice is recognised by its
SHA-256 and skipped, so re-running `curieosity add ~/notes` only adds what is new.
"""
from __future__ import annotations

import hashlib
import os

from . import ingest

EMBED_BATCH = 32


def _embed(curieosity, chunks, progress=None):
    model = curieosity.llm.embed_model()
    if not model:
        return None, ""
    vecs = []
    for i in range(0, len(chunks), EMBED_BATCH):
        got = curieosity.llm.embed([t for _, t in chunks[i:i + EMBED_BATCH]])
        if not got:
            return None, ""             # keyword search only, for this source
        vecs += got
        if progress:
            try:
                progress(len(vecs), len(chunks))
            except Exception:      # noqa: BLE001 — a display bug must not stop an import
                pass
    return vecs, model


def source_for_file(curieosity, path: str, origin: str = "", sha: str = "", progress=None) -> dict:
    """The source for this file's contents, reading and embedding it only if no
    source has these exact bytes yet. -> {status: new|existing|failed, sid, chunks, embedded, error}"""
    try:
        sha = sha or ingest.sha_of(path)
    except OSError as e:
        return {"status": "failed", "error": str(e)}
    have = curieosity.store.source_by_sha(sha)
    if have:
        return {"status": "existing", "sid": have["id"]}
    from . import figures
    seen = {}

    def see(p, pages):
        def tell(n, total, what):
            if progress:
                progress(n, total, what)
        out, seen["stats"] = figures.read(curieosity, p, pages, sha, tell if progress else None)
        return out
    try:
        chunks = ingest.read_file(path, see=see)
    except ingest.IngestError as e:
        st = seen.get("stats") or {}
        if st.get("failed") and not st.get("no_model"):       # all picture, and the model was busy
            return {"status": "failed", "retry": True,
                    "error": "couldn't read its pictures yet (the vision model is rate-limited) — "
                             "it'll try again next time"}
        return {"status": "failed", "error": str(e)}
    except Exception as e:  # noqa: BLE001 — a corrupt file must not stop a folder
        return {"status": "failed", "error": f"couldn't read it ({type(e).__name__})"}
    if progress:
        try:
            progress(0, len(chunks))
        except Exception:      # noqa: BLE001
            pass
    vecs, model = _embed(curieosity, chunks, progress)
    sid = curieosity.store.add_source(os.path.basename(path), origin or os.path.abspath(path), sha, "",
                                 chunks, vecs, model)
    st = seen.get("stats") or {}
    if st.get("failed") and not st.get("no_model"):
        figures.mark_pending(curieosity, sha, path, st["failed"])       # read them later
    return {"status": "new", "sid": sid, "chunks": len(chunks), "embedded": bool(vecs),
            "pictures": st.get("found", 0), "pictures_read": st.get("read", 0),
            "pictures_failed": len(st.get("failed") or []), "no_vision": st.get("no_model", False)}


def add_file(curieosity, path: str, subject: str = "") -> dict:
    """-> {status: added|skipped|failed, name, chunks, embedded, error}"""
    name = os.path.basename(path)
    try:
        sha = ingest.sha_of(path)
    except OSError as e:
        return {"status": "failed", "name": name, "error": str(e)}
    if curieosity.store.source_by_sha(sha):
        return {"status": "skipped", "name": name, "error": "already added"}
    try:
        chunks = ingest.read_file(path)
    except ingest.IngestError as e:
        return {"status": "failed", "name": name, "error": str(e)}
    except Exception as e:  # noqa: BLE001 — a corrupt file must not stop a folder
        return {"status": "failed", "name": name, "error": f"couldn't read it ({type(e).__name__})"}
    vecs, model = _embed(curieosity, chunks)
    curieosity.store.add_source(name, os.path.abspath(path), sha, subject, chunks, vecs, model)
    return {"status": "added", "name": name, "chunks": len(chunks), "embedded": bool(vecs)}


def add_text(curieosity, name: str, text: str, origin: str = "pasted", subject: str = "") -> dict:
    sha = hashlib.sha256((origin + "\n" + text).encode("utf-8", "replace")).hexdigest()
    if curieosity.store.source_by_sha(sha):
        return {"status": "skipped", "name": name, "error": "already added"}
    chunks = ingest.chunk([("", ingest.html_to_text(text) if "<" in text[:200] else text)])
    if not chunks:
        return {"status": "failed", "name": name, "error": "no readable text"}
    vecs, model = _embed(curieosity, chunks)
    curieosity.store.add_source(name, origin, sha, subject, chunks, vecs, model)
    return {"status": "added", "name": name, "chunks": len(chunks), "embedded": bool(vecs)}
