"""Notebooks: a folder per subject or revision session, the way the web app has sessions.

    ~/Curieosity/Chem paper 2/            you drop files in here (Finder, cp, `curieosity add`)
    ~/Curieosity/Chem paper 2/generated/  Curieosity writes in here: every quiz, as Markdown

The folder is the truth. Before anything reads your notes, `sync` compares the
folder with what the database holds for it:

  new file        read, cut into passages, embedded, linked to this notebook
  changed file    (different size or modified time) re-read if its bytes changed
  deleted file    unlinked; its passages are deleted unless another notebook has it

Unchanged files cost one stat() each, so syncing before every chat message is
cheap. Files whose bytes Curieosity has already read anywhere (the same PDF in two
notebooks) are linked, not read again.

One notebook is "open" at a time, remembered in config.json. Searching, chatting
and quizzing only use the open notebook's files. Your gaps (misconceptions) are
shared by all notebooks, because they are about you.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time

from . import texmath, config, ingest, library

EMBED_BATCH = 32


class NotebookError(Exception):
    pass


def root() -> str:
    return config.NOTEBOOKS_DIR


def _safe_name(name: str) -> str:
    name = re.sub(r'[/\\:*?"<>|\x00-\x1f]', " ", str(name or "")).strip().strip(".")
    return re.sub(r"\s+", " ", name)[:80]


def default_name() -> str:
    return time.strftime("Notes %d %b %Y").replace(" 0", " ")


def create(store, name: str = "") -> dict:
    """Make ~/Curieosity/<name>/ and its generated/ folder, and register it. Reuses an existing one."""
    name = _safe_name(name) or default_name()
    path = os.path.join(root(), name)
    os.makedirs(os.path.join(path, config.GENERATED), exist_ok=True)
    nb = store.add_notebook(name, path)
    mark(store, nb)
    return nb


MARKER = ".curieosity-notebook"     # in each notebook's folder: its id, so a rename is still it


def _read_marker(path: str) -> str:
    try:
        with open(os.path.join(path, MARKER)) as f:
            return f.read().strip()[:64]
    except OSError:
        return ""


def mark(store, nb) -> None:
    """Make sure the folder carries this notebook's id (and the database knows it)."""
    if not os.path.isdir(nb["path"]):
        return
    uid = nb.get("uid") or _read_marker(nb["path"])
    if not uid:
        import uuid
        uid = uuid.uuid4().hex
    if _read_marker(nb["path"]) != uid:
        try:
            with open(os.path.join(nb["path"], MARKER), "w") as f:
                f.write(uid + "\n")
        except OSError:
            return
    if nb.get("uid") != uid:
        store._x("UPDATE notebooks SET uid = ? WHERE id = ?", (uid, nb["id"]))
        nb["uid"] = uid


def _same_files(store, old, path) -> bool:
    """Folders made before the marker: is `path` the old notebook's folder renamed? Most of
    the files it had are there, under the same names and sizes."""
    had = {f["rel_path"]: f["size"] for f in store.notebook_files(old["id"])}
    if not had:
        return False
    now = _files(path)
    same = sum(1 for rel, size in had.items() if rel in now and now[rel][1] == size)
    return same >= max(1, (len(had) * 2 + 2) // 3)


def reconcile(store) -> dict:
    """Folders that moved, and folders that are gone. Never deletes anything.

    A notebook whose folder vanished while another folder appeared with its marker (or,
    for older folders, its files) was renamed or moved: its history moves with it. One
    whose folder is simply gone is marked missing and kept, with all its chats, quizzes
    and plan, until the student says to delete it (`curieosity forget`).
    -> {"moved": [(old name, new name)], "missing": [notebook rows newly found missing]}"""
    out = {"moved": [], "missing": []}
    nbs = store.notebooks()
    gone = [nb for nb in nbs if not os.path.isdir(nb["path"])]
    if not gone:
        return out
    here = [nb for nb in nbs if os.path.isdir(nb["path"])]
    if os.path.isdir(root()):            # folders made by hand (or renamed), not registered yet
        known = {nb["path"] for nb in nbs}
        for d in sorted(os.listdir(root())):
            p = os.path.join(root(), d)
            if os.path.isdir(p) and not d.startswith(".") and p not in known:
                here.append(store.add_notebook(d, p))
    for old in gone:
        target = None
        for new in here:
            h = store.history_counts(new["id"])
            if h["chats"] or h["quizzes"] or h["plan"]:
                continue                     # a notebook with its own history is another notebook
            marker = _read_marker(new["path"])
            if (old.get("uid") and marker == old["uid"]) or (not marker and _same_files(store, old, new["path"])):
                target = new
                break
        if target:
            store.drop_empty_notebook(target["id"])
            here = [x for x in here if x["id"] != target["id"]]
            store.move_notebook(old["id"], os.path.basename(target["path"]), target["path"])
            out["moved"].append((old["name"], os.path.basename(target["path"]), old["path"], target["path"]))
        elif not old.get("missing_since"):
            store._x("UPDATE notebooks SET missing_since = ? WHERE id = ?", (time.time(), old["id"]))
            out["missing"].append(old)
    return out


def missing(store) -> list:
    return [nb for nb in store.notebooks() if not os.path.isdir(nb["path"])]


def forget_reads(store, nb) -> int:
    """Make the next sync read every file in this notebook from scratch (passages it only
    had from here are dropped; ones shared with another notebook stay there). -> files"""
    files = store.notebook_files(nb["id"])
    for f in files:
        store.unlink_file(nb["id"], f["rel_path"])
        if f["source_id"]:
            if not store._all("SELECT 1 FROM notebook_files WHERE source_id = ? LIMIT 1", (f["source_id"],)):
                store.remove_source(f["source_id"])
    return len(files)


def discover(store) -> list:
    """Every notebook whose folder exists, registering folders made by hand in Finder."""
    known = {nb["path"]: nb for nb in store.notebooks()}
    if os.path.isdir(root()):
        for d in sorted(os.listdir(root())):
            p = os.path.join(root(), d)
            if os.path.isdir(p) and not d.startswith(".") and p not in known:
                known[p] = store.add_notebook(d, p)
    out = [nb for nb in known.values() if os.path.isdir(nb["path"])]
    for nb in out:
        mark(store, nb)
    return out


def find(store, name: str):
    """The notebook called `name`: exact (any case) first, then the only one starting with it."""
    want = str(name or "").strip().lower()
    if not want:
        return None
    nbs = discover(store)
    exact = [nb for nb in nbs if nb["name"].lower() == want]
    if exact:
        return exact[0]
    starts = [nb for nb in nbs if nb["name"].lower().startswith(want)]
    if len(starts) == 1:
        return starts[0]
    if len(starts) > 1:
        raise NotebookError("More than one notebook starts with that: "
                            + ", ".join(nb["name"] for nb in starts))
    return None


def current(cfg, store):
    """The open notebook, if its folder still exists."""
    path = str(cfg.get("notebook") or "")
    if not path or not os.path.isdir(path):
        return None
    return store.notebook(path) or store.add_notebook(os.path.basename(path), path)


def use(cfg, store, nb, save=True) -> dict:
    """Make `nb` the open notebook: remembered in config, and every search scoped to it."""
    store.notebook_id = nb["id"]
    store.touch_notebook(nb["id"])
    if save and cfg.get("notebook") != nb["path"]:
        cfg["notebook"] = nb["path"]
        config.save(cfg)
    return nb


def reveal(path: str) -> bool:
    """Open the folder in Finder (macOS) or the file manager. False if there's none."""
    opener = {"darwin": ["open"], "win32": ["explorer"]}.get(sys.platform, ["xdg-open"])
    if not shutil.which(opener[0]):
        return False
    try:
        subprocess.Popen(opener + [path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


# ── keeping the database in step with the folder ───────────────────────────
def _files(nb_path: str) -> dict:
    """{relative path: (mtime, size)} of every readable file, minus generated/ and hidden ones."""
    out = {}
    for dirpath, dirs, files in os.walk(nb_path):
        if dirpath == nb_path:
            dirs[:] = [d for d in dirs if d != config.GENERATED and not d.startswith(".")]
        else:
            dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            if f.startswith(".") or f.startswith("~$") or not f.lower().endswith(ingest.SUPPORTED):
                continue
            full = os.path.join(dirpath, f)
            try:
                st = os.stat(full)
            except OSError:
                continue
            out[os.path.relpath(full, nb_path)] = (st.st_mtime, st.st_size)
    return out


# Files every folder collects that aren't notes: never worth a message.
_CLUTTER = ("thumbs.db", "desktop.ini", "icon\r")


def _unsupported(nb_path: str) -> dict:
    """{relative path: mtime} of the files in the folder Curieosity can't read."""
    out = {}
    for dirpath, dirs, files in os.walk(nb_path):
        if dirpath == nb_path:
            dirs[:] = [d for d in dirs if d != config.GENERATED and not d.startswith(".")]
        else:
            dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            if (f.startswith(".") or f.startswith("~$") or f.lower() in _CLUTTER
                    or f.lower().endswith(ingest.SUPPORTED)):
                continue
            full = os.path.join(dirpath, f)
            try:
                out[os.path.relpath(full, nb_path)] = os.stat(full).st_mtime
            except OSError:
                continue
    return out


def sync(curieosity, nb, on_event=None) -> list:
    """Bring the database in line with the notebook's folder.
    -> [{kind: added|linked|updated|removed|failed|embedded, name, ...}]"""
    store = curieosity.store
    events = []
    mark(store, nb)

    def emit(ev):
        if ev["kind"] not in ("reading", "progress"):      # live progress isn't a result
            events.append(ev)
        if on_event:
            on_event(ev)

    # A reader got better since files last failed: forget those failures so they're retried.
    if store.cache_get("reader_version") != ingest.READER_VERSION:
        store._x("DELETE FROM notebook_files WHERE source_id IS NULL")
        store.cache_put("reader_version", ingest.READER_VERSION, ttl=0)

    on_disk = _files(nb["path"])
    linked = {f["rel_path"]: f for f in store.notebook_files(nb["id"])}
    # Files it can't read are said once each (not on every message), so a dropped-in
    # .key or .numbers file isn't silently ignored.
    for rel, mtime in sorted(_unsupported(nb["path"]).items()):
        key = f"skipped:{nb['id']}:{rel}:{int(mtime)}"
        if not store.cache_get(key):
            store.cache_put(key, "1", ttl=0)
            ext = os.path.splitext(rel)[1].lower() or "files without an extension"
            emit({"kind": "skipped", "name": rel,
                  "error": f"can't read {ext} files — save it as PDF, Word, PowerPoint, text or a picture"})

    for rel in sorted(set(linked) - set(on_disk)):
        sid = linked[rel]["source_id"]
        store.unlink_file(nb["id"], rel)
        if sid:
            store.drop_orphan(sid)
        emit({"kind": "removed", "name": rel})

    for rel, (mtime, size) in sorted(on_disk.items()):
        old = linked.get(rel)
        if old and old["mtime"] == mtime and old["size"] == size:
            continue        # unchanged (an unreadable one too: it was reported once, when it arrived)
        full = os.path.join(nb["path"], rel)
        t0 = time.time()
        emit({"kind": "reading", "name": rel})
        r = library.source_for_file(curieosity, full, origin="notebook:" + full,
                                    progress=lambda d, n, what="passages", rel=rel: emit(
                                        {"kind": "progress", "name": rel, "done": d, "total": n, "what": what}))
        if r["status"] == "failed":
            # remembered, so not retried every time; unless it's worth retrying (mtime 0 = "changed")
            store.link_file(nb["id"], rel, None, 0 if r.get("retry") else mtime, size)
            if old and old["source_id"]:
                store.drop_orphan(old["source_id"])
            emit({"kind": "failed", "name": rel, "error": r["error"]})
            continue
        store.link_file(nb["id"], rel, r["sid"], mtime, size)
        if old and old["source_id"] and old["source_id"] != r["sid"]:
            store.drop_orphan(old["source_id"])
        kind = "updated" if old else ("added" if r["status"] == "new" else "linked")
        twin = ""
        if kind == "linked":            # the same bytes as a file already here, or in another notebook?
            here = store._all("SELECT rel_path FROM notebook_files WHERE notebook_id = ? AND source_id = ? "
                              "AND rel_path != ? LIMIT 1", (nb["id"], r["sid"], rel))
            twin = here[0]["rel_path"] if here else ""
        emit({"kind": kind, "name": rel, "chunks": r.get("chunks"), "twin": twin, "embedded": r.get("embedded", True),
              "secs": round(time.time() - t0, 1), "pictures": r.get("pictures", 0),
              "pictures_read": r.get("pictures_read", 0), "pictures_failed": r.get("pictures_failed", 0),
              "no_vision": r.get("no_vision", False)})

    # Pictures that couldn't be read when their file came in (a rate limit): try again.
    from . import figures
    try:
        figures.retry_pending(curieosity, emit)
    except Exception:  # noqa: BLE001 — a later retry will do; never block the notebook
        pass

    n = backfill_vectors(curieosity, nb)
    if n:
        emit({"kind": "embedded", "name": "", "chunks": n})
    return events


def backfill_vectors(curieosity, nb) -> int:
    """Embed this notebook's passages that the current embedder hasn't embedded yet
    (files added before an embedder was set up, or under a different one)."""
    model = curieosity.llm.embed_model()
    if not model:
        return 0
    sids = sorted({f["source_id"] for f in curieosity.store.notebook_files(nb["id"]) if f["source_id"]})
    rows = curieosity.store.chunks_missing_vectors(sids, model)
    done = 0
    for i in range(0, len(rows), EMBED_BATCH):
        batch = rows[i:i + EMBED_BATCH]
        vecs = curieosity.llm.embed([r["text"] for r in batch])
        if not vecs or len(vecs) != len(batch):
            break
        curieosity.store.set_vectors([(r["id"], v) for r, v in zip(batch, vecs)], model)
        done += len(batch)
    return done


def import_paths(nb, paths) -> list:
    """Copy files or folders into the notebook (what `curieosity add` does now). -> [(src, dest|None, why)]"""
    out = []
    for p in paths:
        src = os.path.abspath(os.path.expanduser(p))
        if not os.path.exists(src):
            out.append((p, None, "no such file or folder"))
            continue
        if src == nb["path"] or src.startswith(nb["path"] + os.sep):
            out.append((p, src, "already in this notebook"))
            continue
        dest = os.path.join(nb["path"], os.path.basename(src.rstrip(os.sep)))
        if os.path.exists(dest):
            out.append((p, dest, "a file with that name is already in the notebook"))
            continue
        try:
            if os.path.isdir(src):
                shutil.copytree(src, dest, ignore=shutil.ignore_patterns(".*"))
            else:
                shutil.copy2(src, dest)
            out.append((p, dest, ""))
        except OSError as e:
            out.append((p, None, str(e)))
    return out


# ── what Curieosity makes ─────────────────────────────────────────────────────────
def generated_dir(nb) -> str:
    d = os.path.join(nb["path"], config.GENERATED)
    os.makedirs(d, exist_ok=True)
    return d


def write_quiz(nb, topic: str, difficulty: str, items: list, answers: dict, score: int) -> str:
    """Save a finished (or stopped) quiz as Markdown in generated/. -> its path.
    answers: {item id: chosen index}. Unanswered items are shown without a mark."""
    stamp = time.strftime("%Y-%m-%d %H%M")
    slug = _safe_name(topic)[:40] or "everything"
    path = os.path.join(generated_dir(nb), f"Quiz {stamp} - {slug}.md")
    done = sum(1 for it in items if it["id"] in answers)
    lines = [f"# Quiz: {topic or 'everything in this notebook'}", "",
             f"{time.strftime('%d %b %Y, %H:%M')} · {difficulty} · score {score}/{done}"
             + (f" (stopped after {done} of {len(items)})" if done < len(items) else ""), ""]
    for it in items:
        lines += [f"## {it['id']}. {it['question']}", ""]
        picked = answers.get(it["id"])
        for i, opt in enumerate(it["options"]):
            mark = ""
            if i == it["correct_index"]:
                mark = "  ✓ correct"
            if picked == i and i != it["correct_index"]:
                mark = "  ✗ your answer"
            elif picked == i:
                mark = "  ✓ your answer"
            lines.append(f"- **{'ABCD'[i]}**  {opt}{mark}")
        if it.get("explanation"):
            lines += ["", f"> {it['explanation']}"]
        lines.append("")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(texmath.render("\n".join(lines)))
    return path
