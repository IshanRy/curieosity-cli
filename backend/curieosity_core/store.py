"""Everything Curieosity remembers, in one SQLite file on this machine (~/.curieosity/curieosity.db).

The web app keeps the same things in Supabase, encrypted per user. Locally there
is one user and the file never leaves the disk, so it is plain SQLite with
owner-only permissions — readable with any SQLite tool, which is the point:
your notes and your record of what you got wrong are yours to inspect.

Tables
  sources         one row per file or web page you added
  chunks          the passages a source was cut into, with an embedding if any
  chunks_fts      full-text index over chunks (SQLite FTS5, ranked by BM25)
  sessions        a conversation
  messages        its turns, numbered (turn 1, 2, 3… per conversation), with which passages
                  each reply was written from and an embedding for recalling it later (memory.py)
  misconceptions  wrong beliefs you stated or showed, open until you prove otherwise
  quizzes         a generated quiz, its items and score
  attempts        each answer you gave, right or wrong
  plans           a notebook's study plan (study_plan.py's payload), and what's done
  cache           model answers worth keeping (the syllabus of a set of notes)
  notebooks       a folder in ~/Curieosity you study from (see notebooks.py)
  notebook_files  which file in that folder is which source

A source is stored once however many notebooks it is in: dropping the same PDF
into two folders links one set of passages twice, rather than reading and
embedding it twice. With a notebook open (store.notebook_id), every search and
listing only sees that notebook's files. Misconceptions stay global: they are
about you, not about one folder.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import time
from typing import Optional

from . import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, origin TEXT, sha TEXT UNIQUE,
  subject TEXT DEFAULT '', chars INTEGER DEFAULT 0, added_at REAL);
CREATE TABLE IF NOT EXISTS chunks (
  id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  ord INTEGER, page TEXT DEFAULT '', text TEXT NOT NULL, embedding TEXT, embed_model TEXT DEFAULT '');
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, content='chunks', content_rowid='id',
  tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
  INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text); END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES ('delete', old.id, old.text); END;
CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY, title TEXT DEFAULT '', created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, session_id INTEGER REFERENCES sessions(id) ON DELETE CASCADE,
  role TEXT, content TEXT, meta TEXT DEFAULT '{}', created_at REAL);
CREATE TABLE IF NOT EXISTS misconceptions (
  id INTEGER PRIMARY KEY, description TEXT NOT NULL, correction TEXT DEFAULT '',
  topic TEXT DEFAULT '', origin TEXT DEFAULT 'chat', seen INTEGER DEFAULT 1,
  right_since INTEGER DEFAULT 0, created_at REAL, resolved_at REAL);
CREATE TABLE IF NOT EXISTS quizzes (
  id INTEGER PRIMARY KEY, topic TEXT, items TEXT, score INTEGER, total INTEGER,
  created_at REAL, completed_at REAL);
CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY, quiz_id INTEGER REFERENCES quizzes(id) ON DELETE CASCADE,
  item INTEGER, answer TEXT, correct INTEGER, created_at REAL);
CREATE TABLE IF NOT EXISTS notebooks (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, path TEXT UNIQUE NOT NULL,
  created_at REAL, opened_at REAL);
CREATE TABLE IF NOT EXISTS plans (
  id INTEGER PRIMARY KEY, notebook_id INTEGER, payload TEXT, done TEXT DEFAULT '[]',
  excluded TEXT DEFAULT '[]', created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS cache (
  key TEXT PRIMARY KEY, value TEXT, expires_at REAL);
CREATE TABLE IF NOT EXISTS notebook_files (
  notebook_id INTEGER NOT NULL REFERENCES notebooks(id) ON DELETE CASCADE,
  rel_path TEXT NOT NULL, source_id INTEGER REFERENCES sources(id) ON DELETE CASCADE,
  mtime REAL, size INTEGER, PRIMARY KEY (notebook_id, rel_path));
"""

# Columns added after the first release; an older curieosity.db gets them on open.
_ADDED_COLUMNS = (("notebooks", "uid", "TEXT"),            # the id in the folder's marker: survives a rename
                  ("notebooks", "missing_since", "REAL"),  # its folder vanished: kept until the student says delete
                  ("sessions", "notebook_id", "INTEGER"), ("quizzes", "notebook_id", "INTEGER"),
                  ("quizzes", "file", "TEXT DEFAULT ''"), ("quizzes", "kind", "TEXT DEFAULT 'quiz'"),
                  # gaps: dedup by meaning, the notebook they came from, how they were
                  # reached (`why`), and the dates that drive their half-life
                  ("misconceptions", "embedding", "TEXT"), ("misconceptions", "embed_model", "TEXT"),
                  ("misconceptions", "notebook_id", "INTEGER"), ("misconceptions", "why", "TEXT DEFAULT ''"),
                  ("misconceptions", "last_seen_at", "REAL"), ("misconceptions", "last_right_at", "REAL"),
                  ("misconceptions", "half_life_days", "REAL DEFAULT 1"),
                  # the check-up ladder (see "misconceptions" below); step NULL = not moved over yet
                  ("misconceptions", "step", "INTEGER"), ("misconceptions", "due_at", "REAL"),
                  ("misconceptions", "retired_at", "REAL"), ("misconceptions", "last_check_at", "REAL"),
                  # a quiz mistake no model could name yet: the question and answer, to try again
                  ("misconceptions", "pending", "TEXT"),
                  # turn-numbered chat memory (memory.py): the turn's place in its conversation,
                  # and its embedding, made the first time an older turn might need recalling
                  ("messages", "turn", "INTEGER"), ("messages", "embedding", "TEXT"),
                  ("messages", "embed_model", "TEXT"))

DAY = 86400.0
# Waits after right answer 1, 2, 3, 4. The 5th, at the 60-day check, retires the gap.
LADDER_DAYS = (2, 7, 21, 60)
CLOSE_AT = 2            # right answers, on different days, that close a gap
CHECKUPS_PER_DAY = 3    # most check-ups offered in one day


def _day(t) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(t or 0))


def _until(secs: float) -> str:
    d = secs / DAY
    if d < 1:
        return "under a day"
    if d < 14:
        return f"{round(d)} day{'s' if round(d) != 1 else ''}"
    if d < 60:
        return f"{round(d / 7)} weeks"
    return f"{round(d / 30)} months"


def _start_of_today(now=None) -> float:
    t = time.localtime(now or time.time())
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


class Store:
    def __init__(self, path: Optional[str] = None):
        self.path = path or config.DB_PATH
        if self.path != ":memory:":
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            if not os.path.exists(self.path):
                open(self.path, "a").close()
                os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA journal_mode = WAL") if self.path != ":memory:" else None
        self.db.executescript(_SCHEMA)
        # Keyword search stems words (enzymes = enzyme, reacting = react). An index
        # made before that is rebuilt once, from the chunks it already has.
        fts_sql = (self.db.execute("SELECT sql FROM sqlite_master WHERE name = 'chunks_fts'")
                   .fetchone() or [""])[0] or ""
        if "porter" not in fts_sql:
            self.db.execute("DROP TABLE IF EXISTS chunks_fts")
            self.db.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(text, content='chunks', "
                            "content_rowid='id', tokenize='porter unicode61')")
            self.db.execute("INSERT INTO chunks_fts(chunks_fts) VALUES ('rebuild')")
        for table, col, decl in _ADDED_COLUMNS:
            have = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in have:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        # Gaps from before the ladder: right once -> step 1, closed -> step 2, with the
        # check that step would have had, counted from when it happened.
        self.db.execute("UPDATE misconceptions SET step = 0 WHERE step IS NULL AND resolved_at IS NULL "
                        "AND COALESCE(right_since, 0) = 0")
        self.db.execute("UPDATE misconceptions SET step = 1, due_at = COALESCE(last_right_at, created_at) + ? "
                        "WHERE step IS NULL AND resolved_at IS NULL", (LADDER_DAYS[0] * DAY,))
        self.db.execute("UPDATE misconceptions SET step = ?, due_at = resolved_at + ? "
                        "WHERE step IS NULL AND resolved_at IS NOT NULL", (CLOSE_AT, LADDER_DAYS[1] * DAY))
        # Messages saved before turns were numbered: number them by their order.
        self.db.execute("UPDATE messages SET turn = (SELECT COUNT(*) FROM messages m2 WHERE "
                        "m2.session_id = messages.session_id AND m2.id <= messages.id) WHERE turn IS NULL")
        self.db.commit()
        self._lock = threading.Lock()
        self.notebook_id: Optional[int] = None   # set by notebooks.use(); None = every source

    def _scope(self, alias="s"):
        """SQL (and args) limiting sources to the open notebook, or nothing."""
        if self.notebook_id is None:
            return "", ()
        return (f" AND {alias}.id IN (SELECT source_id FROM notebook_files WHERE notebook_id = ?)",
                (self.notebook_id,))

    def _x(self, sql, args=()):
        with self._lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    def _all(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    # ── sources and chunks ──────────────────────────────────────────────────
    def source_by_sha(self, sha):
        r = self._all("SELECT * FROM sources WHERE sha = ?", (sha,))
        return r[0] if r else None

    def add_source(self, name, origin, sha, subject, chunks, embeddings=None, embed_model=""):
        """chunks: [(page, text)]. Returns the new source id."""
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO sources(name, origin, sha, subject, chars, added_at) VALUES (?,?,?,?,?,?)",
                (name, origin, sha, subject or "", sum(len(t) for _, t in chunks), time.time()))
            sid = cur.lastrowid
            for i, (page, text) in enumerate(chunks):
                vec = embeddings[i] if embeddings and i < len(embeddings) else None
                self.db.execute(
                    "INSERT INTO chunks(source_id, ord, page, text, embedding, embed_model) "
                    "VALUES (?,?,?,?,?,?)",
                    (sid, i, page or "", text, json.dumps(vec) if vec else None,
                     embed_model if vec else ""))
            self.db.commit()
        return sid

    def add_chunks(self, sid, chunks, embeddings=None, embed_model=""):
        """More passages for a source that exists (figures read later, after a rate limit)."""
        with self._lock:
            start = self.db.execute("SELECT COALESCE(MAX(ord), -1) + 1 FROM chunks WHERE source_id = ?",
                                    (sid,)).fetchone()[0]
            for i, (page, text) in enumerate(chunks):
                vec = embeddings[i] if embeddings and i < len(embeddings) else None
                self.db.execute("INSERT INTO chunks(source_id, ord, page, text, embedding, embed_model) "
                                "VALUES (?,?,?,?,?,?)", (sid, start + i, page or "", text,
                                                         json.dumps(vec) if vec else None,
                                                         embed_model if vec else ""))
            self.db.execute("UPDATE sources SET chars = chars + ? WHERE id = ?",
                            (sum(len(t) for _, t in chunks), sid))
            self.db.commit()

    def sources(self):
        return self._all("SELECT s.*, (SELECT COUNT(*) FROM chunks c WHERE c.source_id = s.id) AS n_chunks, "
                         "(SELECT COUNT(*) FROM chunks c WHERE c.source_id = s.id AND c.embedding IS NOT NULL) "
                         "AS n_embedded FROM sources s ORDER BY s.added_at")

    def remove_source(self, sid) -> bool:
        return self._x("DELETE FROM sources WHERE id = ?", (sid,)).rowcount > 0

    def keyword_search(self, fts_query, limit=30):
        if not fts_query:
            return []
        scope, sargs = self._scope()
        try:
            return self._all(
                "SELECT c.id, c.source_id, c.page, c.text, s.name, bm25(chunks_fts) AS score "
                "FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid "
                "JOIN sources s ON s.id = c.source_id "
                "WHERE chunks_fts MATCH ?" + scope + " ORDER BY score LIMIT ?",
                (fts_query,) + sargs + (limit,))
        except sqlite3.OperationalError:
            return []

    def chunks_with_vectors(self, embed_model):
        scope, sargs = self._scope()
        return self._all("SELECT c.id, c.source_id, c.page, c.text, c.embedding, s.name "
                         "FROM chunks c JOIN sources s ON s.id = c.source_id "
                         "WHERE c.embedding IS NOT NULL AND c.embed_model = ?" + scope,
                         (embed_model,) + sargs)

    def chunks_missing_vectors(self, source_ids, embed_model):
        """Passages of these sources not yet embedded by `embed_model` (to backfill)."""
        if not source_ids:
            return []
        q = ",".join("?" * len(source_ids))
        return self._all(f"SELECT id, text FROM chunks WHERE source_id IN ({q}) "
                         f"AND (embedding IS NULL OR embed_model != ?) ORDER BY id",
                         tuple(source_ids) + (embed_model,))

    def set_vectors(self, pairs, embed_model):
        """pairs: [(chunk_id, vector)]."""
        with self._lock:
            self.db.executemany("UPDATE chunks SET embedding = ?, embed_model = ? WHERE id = ?",
                                [(json.dumps(v), embed_model, cid) for cid, v in pairs])
            self.db.commit()

    # ── notebooks ───────────────────────────────────────────────────────────
    def notebook(self, path):
        r = self._all("SELECT * FROM notebooks WHERE path = ?", (path,))
        return r[0] if r else None

    def add_notebook(self, name, path):
        now = time.time()
        self._x("INSERT OR IGNORE INTO notebooks(name, path, created_at, opened_at) VALUES (?,?,?,?)",
                (name, path, now, now))
        return self.notebook(path)

    def move_notebook(self, nid, name, path):
        """The same notebook, in a renamed or moved folder: everything keeps its id."""
        self._x("UPDATE notebooks SET name = ?, path = ?, missing_since = NULL WHERE id = ?", (name, path, nid))

    def drop_empty_notebook(self, nid):
        """A row registered for a folder that turned out to be a renamed one: nothing of its own."""
        self._x("DELETE FROM notebook_files WHERE notebook_id = ?", (nid,))
        self._x("DELETE FROM sessions WHERE notebook_id = ?", (nid,))
        self._x("DELETE FROM quizzes WHERE notebook_id = ?", (nid,))
        self._x("DELETE FROM plans WHERE notebook_id = ?", (nid,))
        self._x("DELETE FROM notebooks WHERE id = ?", (nid,))

    def history_counts(self, nid) -> dict:
        one = lambda q: self._all(q, (nid,))[0]["n"]          # noqa: E731
        return {"chats": one("SELECT COUNT(*) AS n FROM sessions WHERE notebook_id = ?"),
                "quizzes": one("SELECT COUNT(*) AS n FROM quizzes WHERE notebook_id = ?"),
                "plan": one("SELECT COUNT(*) AS n FROM plans WHERE notebook_id = ?"),
                "files": one("SELECT COUNT(*) AS n FROM notebook_files WHERE notebook_id = ?")}

    def touch_notebook(self, nid):
        self._x("UPDATE notebooks SET opened_at = ? WHERE id = ?", (time.time(), nid))

    def notebooks(self):
        return self._all("SELECT n.*, (SELECT COUNT(*) FROM notebook_files f WHERE f.notebook_id = n.id) "
                         "AS n_files FROM notebooks n ORDER BY opened_at DESC")

    def notebook_files(self, nid):
        return self._all("SELECT f.*, s.name, s.chars, "
                         "(SELECT COUNT(*) FROM chunks c WHERE c.source_id = f.source_id) AS n_chunks, "
                         "(SELECT COUNT(*) FROM chunks c WHERE c.source_id = f.source_id "
                         " AND c.embedding IS NOT NULL) AS n_embedded "
                         "FROM notebook_files f LEFT JOIN sources s ON s.id = f.source_id "
                         "WHERE f.notebook_id = ? ORDER BY f.rel_path", (nid,))

    def link_file(self, nid, rel_path, source_id, mtime, size):
        self._x("INSERT OR REPLACE INTO notebook_files(notebook_id, rel_path, source_id, mtime, size) "
                "VALUES (?,?,?,?,?)", (nid, rel_path, source_id, mtime, size))

    def unlink_file(self, nid, rel_path):
        self._x("DELETE FROM notebook_files WHERE notebook_id = ? AND rel_path = ?", (nid, rel_path))

    def drop_orphan(self, source_id) -> bool:
        """Delete a notebook-only source no notebook links any more. True if deleted."""
        r = self._all("SELECT origin FROM sources WHERE id = ?", (source_id,))
        if not r or not str(r[0]["origin"] or "").startswith("notebook:"):
            return False            # added with the old global `curieosity add`: leave it be
        if self._all("SELECT 1 FROM notebook_files WHERE source_id = ? LIMIT 1", (source_id,)):
            return False
        return self.remove_source(source_id)

    def forget_notebook(self, nid) -> dict:
        """A notebook whose folder is gone: delete what came from it. Its passages (and
        sources no other notebook uses), its chats, quizzes, plans and the cached topic
        lists. Your gaps stay: they're about you, not the files. -> counts"""
        sids = [r["source_id"] for r in self._all(
            "SELECT DISTINCT source_id FROM notebook_files WHERE notebook_id = ? AND source_id IS NOT NULL",
            (nid,))]
        shas = {r["id"]: r["sha"] for r in self._all(
            "SELECT id, sha FROM sources WHERE id IN (%s)" % ",".join("?" * len(sids)), tuple(sids))} if sids else {}
        before = self._all("SELECT COUNT(*) AS n FROM chunks")[0]["n"]
        self._x("DELETE FROM notebook_files WHERE notebook_id = ?", (nid,))
        files = 0
        for sid in sids:
            if self.drop_orphan(sid):
                files += 1
                # what its pictures said lives in the cache too, keyed by the file's bytes
                keys = self.cache_get(f"figsrc:{shas.get(sid)}") or []
                for k in list(keys) + [f"figsrc:{shas.get(sid)}", f"figpending:{shas.get(sid)}"]:
                    self._x("DELETE FROM cache WHERE key = ?", (k,))
        passages = before - self._all("SELECT COUNT(*) AS n FROM chunks")[0]["n"]
        chats = self._x("DELETE FROM sessions WHERE notebook_id = ?", (nid,)).rowcount
        quizzes = self._x("DELETE FROM quizzes WHERE notebook_id = ?", (nid,)).rowcount
        self._x("DELETE FROM plans WHERE notebook_id = ?", (nid,))
        self._x("DELETE FROM cache WHERE key LIKE 'syllabus:%'")        # rebuilt on the next plan
        self._x("UPDATE misconceptions SET notebook_id = NULL WHERE notebook_id = ?", (nid,))
        self._x("DELETE FROM notebooks WHERE id = ?", (nid,))
        with self._lock:
            self.db.commit()
            self.db.execute("INSERT INTO chunks_fts(chunks_fts) VALUES ('optimize')")
            self.db.commit()
            self.db.execute("VACUUM")        # deleted text otherwise lingers in the file's free pages
        return {"files": files, "passages": passages, "chats": chats, "quizzes": quizzes}

    def chunks_of(self, chunk_ids):
        if not chunk_ids:
            return []
        q = ",".join("?" * len(chunk_ids))
        return self._all(f"SELECT c.id, c.source_id, c.page, c.text, s.name FROM chunks c "
                         f"JOIN sources s ON s.id = c.source_id WHERE c.id IN ({q})", tuple(chunk_ids))

    def embedded_count(self, embed_model) -> int:
        with self._lock:
            return self.db.execute("SELECT COUNT(*) FROM chunks WHERE embedding IS NOT NULL "
                                   "AND embed_model = ?", (embed_model,)).fetchone()[0]

    def chunk_count(self) -> int:
        return self._all("SELECT COUNT(*) AS n FROM chunks")[0]["n"]

    # ── sessions and messages ───────────────────────────────────────────────
    def new_session(self, title=""):
        now = time.time()
        return self._x("INSERT INTO sessions(title, created_at, updated_at, notebook_id) VALUES (?,?,?,?)",
                       (title, now, now, self.notebook_id)).lastrowid

    def sessions(self, limit=20):
        return self._all("SELECT s.*, (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS n "
                         "FROM sessions s ORDER BY updated_at DESC LIMIT ?", (limit,))

    def add_message(self, session_id, role, content, meta=None):
        now = time.time()
        self._x("INSERT INTO messages(session_id, role, content, meta, created_at, turn) VALUES "
                "(?,?,?,?,?, (SELECT COALESCE(MAX(turn), 0) + 1 FROM messages WHERE session_id = ?))",
                (session_id, role, content, json.dumps(meta or {}), now, session_id))
        self._x("UPDATE sessions SET updated_at = ?, title = CASE WHEN title = '' THEN ? ELSE title END "
                "WHERE id = ?", (now, content[:60] if role == "user" else "", session_id))

    def messages(self, session_id):
        return self._all("SELECT role, content, meta, created_at FROM messages WHERE session_id = ? "
                         "ORDER BY id", (session_id,))

    def recent_messages(self, session_id, limit=6):
        rows = self._all("SELECT role, content, turn FROM messages WHERE session_id = ? "
                         "ORDER BY id DESC LIMIT ?", (session_id, limit))
        return list(reversed(rows))

    def turns_with_vectors(self, session_id):
        """Every message of a conversation, oldest first, with its turn number and embedding."""
        return self._all("SELECT id, turn, role, content, embedding, embed_model FROM messages "
                         "WHERE session_id = ? ORDER BY id", (session_id,))

    def set_message_vectors(self, pairs, embed_model):
        with self._lock:
            self.db.executemany("UPDATE messages SET embedding = ?, embed_model = ? WHERE id = ?",
                                [(json.dumps(v), embed_model, mid) for mid, v in pairs])
            self.db.commit()

    # ── misconceptions ──────────────────────────────────────────────────────
    # The check-up ladder. A gap you've never got right is simply open. Each right
    # answer moves it one step and books the next check: 2 days, then 7, 21, 60.
    #   step 1  right once                  check in 2 days
    #   step 2  right again on another day  CLOSED; check-up in 7 days
    #   step 3  check-up passed             check-up in 21 days
    #   step 4  check-up passed             check-up in 60 days
    #   step 5  check-up passed             RETIRED: never asked about again
    # A right answer only moves a closed gap on when its check-up is due (an early
    # one proves less). Wrong at any point: back to the start, open again. A retired
    # gap comes back only if you make the mistake again by yourself. At most
    # CHECKUPS_PER_DAY check-ups are offered a day; skipping one just leaves it due.
    def open_misconceptions(self, limit=50):
        return self._all("SELECT * FROM misconceptions WHERE resolved_at IS NULL "
                         "ORDER BY created_at DESC LIMIT ?", (limit,))

    def all_misconceptions(self):
        return self._all("SELECT * FROM misconceptions ORDER BY resolved_at IS NOT NULL, created_at DESC")

    def misconception(self, mid):
        r = self._all("SELECT * FROM misconceptions WHERE id = ?", (mid,))
        return r[0] if r else None

    def misconceptions_with_vectors(self, embed_model):
        return self._all("SELECT * FROM misconceptions WHERE embedding IS NOT NULL AND embed_model = ?",
                         (embed_model,))

    def add_misconception(self, description, correction="", topic="", origin="chat",
                          why="", embedding=None, embed_model=""):
        now = time.time()
        return self._x("INSERT INTO misconceptions(description, correction, topic, origin, created_at, "
                       "why, embedding, embed_model, notebook_id, last_seen_at, half_life_days, step) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,1,0)",
                       (description, correction, topic, origin, now, why,
                        json.dumps(embedding) if embedding else None, embed_model or None,
                        self.notebook_id, now)).lastrowid

    def add_pending_misconception(self, description, pending: dict, topic="", origin="quiz"):
        now = time.time()
        return self._x("INSERT INTO misconceptions(description, topic, origin, created_at, notebook_id, "
                       "last_seen_at, step, pending) VALUES (?,?,?,?,?,?,0,?)",
                       (description, topic, origin, now, self.notebook_id, now,
                        json.dumps(pending, ensure_ascii=False))).lastrowid

    def pending_misconceptions(self, limit=5):
        return self._all("SELECT * FROM misconceptions WHERE (pending IS NOT NULL AND pending != '') "
                         "OR description LIKE 'Picked “%' ORDER BY created_at LIMIT ?", (limit,))

    def delete_misconception(self, mid):
        self._x("DELETE FROM misconceptions WHERE id = ?", (mid,))

    def set_misconception_vector(self, mid, vec, embed_model):
        self._x("UPDATE misconceptions SET embedding = ?, embed_model = ? WHERE id = ?",
                (json.dumps(vec), embed_model, mid))

    def open_count(self) -> int:
        return self._all("SELECT COUNT(*) AS n FROM misconceptions WHERE resolved_at IS NULL")[0]["n"]

    def bump_misconception(self, mid, reopen=False):
        """It came back (wrong again, or said again): back to the start of the ladder, open."""
        now = time.time()
        g = self.misconception(mid)
        checked = bool(g and g["due_at"] and g["due_at"] <= now)
        self._x("UPDATE misconceptions SET seen = seen + 1, right_since = 0, last_seen_at = ?, "
                "last_right_at = NULL, step = 0, due_at = NULL, retired_at = NULL, resolved_at = NULL"
                + (", last_check_at = ?" if checked else "") + " WHERE id = ?",
                (now, now, mid) if checked else (now, mid))

    def credit_misconception(self, mid, now=None) -> bool:
        """A right answer on it. True if that answer closed it."""
        now = now or time.time()
        g = self.misconception(mid)
        if not g or g["retired_at"]:
            return False
        step = g["step"] or 0
        due = g["due_at"] is not None and now >= g["due_at"] - DAY / 2
        if step == 0:
            advance = True
        elif step < CLOSE_AT:                   # right again, but on another day
            advance = _day(now) != _day(g["last_right_at"]) or due
        else:                                   # a closed gap: only a due check-up counts
            advance = due
        sets, args = ["right_since = right_since + 1", "last_right_at = ?"], [now]
        if due:
            sets.append("last_check_at = ?")
            args.append(now)
        closed = False
        if advance:
            step += 1
            sets.append("step = ?")
            args.append(step)
            if step > len(LADDER_DAYS):
                sets += ["retired_at = ?", "due_at = NULL"]
                args.append(now)
            else:
                sets.append("due_at = ?")
                args.append(now + LADDER_DAYS[step - 1] * DAY)
            if step == CLOSE_AT and g["resolved_at"] is None:
                sets.append("resolved_at = ?")
                args.append(now)
                closed = True
        self._x(f"UPDATE misconceptions SET {', '.join(sets)} WHERE id = ?", (*args, mid))
        return closed

    def resolve_misconception(self, mid) -> bool:
        """Closed by hand ("I've got it"): it still gets its check-up in a week."""
        now = time.time()
        return self._x("UPDATE misconceptions SET resolved_at = ?, step = MAX(COALESCE(step, 0), ?), "
                       "due_at = ? WHERE id = ? AND resolved_at IS NULL",
                       (now, CLOSE_AT, now + LADDER_DAYS[CLOSE_AT - 1] * DAY, mid)).rowcount > 0

    def due_checkups(self, now=None, limit=CHECKUPS_PER_DAY):
        """Gaps whose check is due, most overdue first, no more than today's allowance left."""
        now = now or time.time()
        done = self._all("SELECT COUNT(*) AS n FROM misconceptions WHERE last_check_at >= ?",
                         (_start_of_today(now),))[0]["n"]
        left = max(0, min(limit, CHECKUPS_PER_DAY - done))
        if not left:
            return []
        return self._all("SELECT * FROM misconceptions WHERE retired_at IS NULL AND due_at IS NOT NULL "
                         "AND due_at <= ? ORDER BY due_at LIMIT ?", (now, left))

    @staticmethod
    def urgency(row, now=None):
        """Sort key, most urgent first: a due check, then never got right (most seen
        first), then right once and waiting, then closed and waiting."""
        now = now or time.time()
        due = row["due_at"] is not None and row["due_at"] <= now and not row["retired_at"]
        if due:
            return (0, row["due_at"], 0)
        if row["resolved_at"] is None and not (row["step"] or 0):
            return (1, 0, -(row["seen"] or 1))
        return (2 if row["resolved_at"] is None else 3, row["due_at"] or 0, 0)

    @staticmethod
    def status(row, now=None) -> str:
        """Where a gap is on the ladder, in words."""
        now = now or time.time()
        if row["retired_at"]:
            return "retired — you've got this one"
        step = row["step"] or 0
        if row["resolved_at"] is None and step == 0:
            return "open — not got right yet"
        due = row["due_at"]
        if due is not None and due <= now:
            return "check-up due" if row["resolved_at"] else "check due"
        wait = _until(due - now) if due else ""
        if row["resolved_at"] is None:
            return f"right once — check in {wait}"
        return f"closed — check-up in {wait}"

    # ── quizzes ─────────────────────────────────────────────────────────────
    def add_quiz(self, topic, items):
        return self._x("INSERT INTO quizzes(topic, items, total, created_at, notebook_id) VALUES (?,?,?,?,?)",
                       (topic, json.dumps(items), len(items), time.time(), self.notebook_id)).lastrowid

    def set_quiz_file(self, quiz_id, path):
        self._x("UPDATE quizzes SET file = ? WHERE id = ?", (path, quiz_id))

    def add_attempt(self, quiz_id, item, answer, correct):
        self._x("INSERT INTO attempts(quiz_id, item, answer, correct, created_at) VALUES (?,?,?,?,?)",
                (quiz_id, item, answer, 1 if correct else 0, time.time()))

    def finish_quiz(self, quiz_id, score):
        self._x("UPDATE quizzes SET score = ?, completed_at = ? WHERE id = ?", (score, time.time(), quiz_id))

    def quizzes(self, limit=10):
        return self._all("SELECT id, topic, score, total, created_at, completed_at FROM quizzes "
                         "ORDER BY created_at DESC LIMIT ?", (limit,))

    # ── study plans ─────────────────────────────────────────────────────────
    def plan(self, nid):
        r = self._all("SELECT * FROM plans WHERE notebook_id IS ? ORDER BY id DESC LIMIT 1", (nid,))
        return r[0] if r else None

    def save_plan(self, nid, payload, done=None, excluded=None):
        now = time.time()
        cur = self.plan(nid)
        if cur:
            self._x("UPDATE plans SET payload = ?, done = ?, excluded = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(payload), json.dumps(done if done is not None else json.loads(cur["done"])),
                     json.dumps(excluded if excluded is not None else json.loads(cur["excluded"])),
                     now, cur["id"]))
            return cur["id"]
        return self._x("INSERT INTO plans(notebook_id, payload, done, excluded, created_at, updated_at) "
                       "VALUES (?,?,?,?,?,?)", (nid, json.dumps(payload), json.dumps(done or []),
                                                json.dumps(excluded or []), now, now)).lastrowid

    def set_plan_done(self, plan_id, done):
        self._x("UPDATE plans SET done = ?, updated_at = ? WHERE id = ?", (json.dumps(done), time.time(), plan_id))

    def quizzes_for(self, nid):
        """Every quiz taken in a notebook, with its attempts — the evidence a plan weighs."""
        qs = self._all("SELECT * FROM quizzes WHERE notebook_id IS ? ORDER BY id", (nid,))
        out = []
        for q in qs:
            at = self._all("SELECT * FROM attempts WHERE quiz_id = ? ORDER BY id", (q["id"],))
            out.append((q, at))
        return out

    def attempts_since(self, t0):
        return self._all("SELECT a.*, q.items, q.topic FROM attempts a JOIN quizzes q ON q.id = a.quiz_id "
                         "WHERE a.created_at >= ? ORDER BY a.id", (t0,))

    def mark_quiz_kind(self, quiz_id, kind):
        self._x("UPDATE quizzes SET kind = ? WHERE id = ?", (kind, quiz_id))

    # ── a small cache for model answers that only change when the notes do ──
    def cache_get(self, key):
        r = self._all("SELECT value, expires_at FROM cache WHERE key = ?", (key,))
        if not r or (r[0]["expires_at"] and r[0]["expires_at"] < time.time()):
            return None
        return json.loads(r[0]["value"])

    def cache_put(self, key, value, ttl=30 * 86400):
        self._x("INSERT OR REPLACE INTO cache(key, value, expires_at) VALUES (?,?,?)",
                (key, json.dumps(value), time.time() + ttl if ttl else None))
