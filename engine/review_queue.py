"""The review queue: drafts wait as markdown files until a person approves or rejects them.

Nothing publishes itself. A rejection writes a replacement brief that carries the reason,
so the next draft changes approach instead of rewording the one that failed.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import seo
from .brief import REJECTION_REASONS
from .pipeline import Result

FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60] or "draft"


def read(path: str | Path) -> tuple[dict, str]:
    text = Path(path).read_text()
    m = FRONT.match(text)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        k, _, v = line.partition(": ")
        meta[k] = json.loads(v)
    return meta, text[m.end():]


def _render(meta: dict, body: str) -> str:
    head = "\n".join(f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in meta.items())
    return f"---\n{head}\n---\n{body.rstrip()}\n"


def _write(path: Path, meta: dict, body: str) -> None:
    # Write a uniquely named sibling, then rename: a reader never sees a half-written draft, and
    # two writers never share a temp file.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        f.write(_render(meta, body))
    os.replace(tmp, path)


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


@contextmanager
def _draft_lock(path: Path):
    """One decision at a time per draft (threads in this server; the file lock covers other processes)."""
    with _locks_guard:
        lock = _locks.setdefault(str(path.resolve()), threading.Lock())
    with lock, open(path.with_name(f".{path.name}.lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _claim(out: Path, stem: str) -> Path:
    """Create the draft file exclusively. Two concurrent saves of the same title get different
    names instead of both picking the first free one and overwriting each other."""
    n = 1
    while True:
        path = out / (f"{stem}.md" if n == 1 else f"{stem}-{n}.md")
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            return path
        except FileExistsError:
            n += 1


# Requests: one row per delivery, so a webhook retried by n8n or ClickUp returns the draft it
# already paid for instead of calling the model again. SQLite gives the atomicity: every change
# runs in a write transaction and is conditional on the caller's owner token, so a stale worker
# can never complete or release a reservation another worker has taken over.
STALE_AFTER = 15 * 60   # a reservation older than this belongs to a crashed run


class InProgress(Exception):
    """The same request is already being drafted."""


class LostReservation(Exception):
    """This worker ran past STALE_AFTER and another worker took the request over."""


def request_key(task_id: str | None, event_id: str | None, inputs: dict) -> str | None:
    """The delivery's identity. An event ID (one per task status change) is best. Without one,
    the task plus everything that shapes the draft (title, tags and the parsed brief), so editing
    any of them is a new request rather than a duplicate. No task and no event: nothing to key on."""
    if event_id:
        raw = f"event:{event_id}"
    elif task_id:
        digest = hashlib.sha256(json.dumps(inputs, sort_keys=True, default=str).encode()).hexdigest()
        raw = f"task:{task_id}:{digest}"
    else:
        return None
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def _requests(out_dir: str | Path) -> sqlite3.Connection:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(out / ".requests.db", timeout=30, isolation_level=None)
    # received: when the request first arrived. It survives a takeover, so it orders a task's
    # revisions: an edit always arrives after the brief it replaces.
    db.execute("CREATE TABLE IF NOT EXISTS requests (key TEXT PRIMARY KEY, owner TEXT NOT NULL, "
               "started REAL NOT NULL, finished REAL, response TEXT, draft TEXT, received REAL)")
    for column in ("draft TEXT", "received REAL"):   # a requests table from before these columns
        try:
            db.execute(f"ALTER TABLE requests ADD COLUMN {column}")
        except sqlite3.OperationalError:
            pass
    # The winning draft per task: what /decide acts on. Recorded in the same transaction that
    # publishes the draft, so a reviewer never sees a copy written by a worker that lost its claim.
    # Upgrades: the table may be absent, or present in the old shape with no revision column;
    # either way it must end up current and backfilled, or the next _record_task fails on the
    # missing column.
    if _task_drafts_shape(db) != "current":
        db.execute("BEGIN IMMEDIATE")   # re-check under the write lock: another process may have just migrated
        try:
            shape = _task_drafts_shape(db)
            if shape == "absent":
                db.execute("CREATE TABLE task_drafts (task_id TEXT PRIMARY KEY, draft TEXT NOT NULL, "
                           "updated REAL NOT NULL, revision REAL)")
                _backfill(db, out)
            elif shape == "no-revision":
                db.execute("ALTER TABLE task_drafts ADD COLUMN revision REAL")
                # Old rows have revision NULL and tasks recorded before task_drafts existed are
                # missing entirely; the backfill fills both (its upsert always wins over NULL).
                _backfill(db, out)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    return db


def _task_drafts_shape(db: sqlite3.Connection) -> str:
    """How current the task_drafts table is: 'absent', 'no-revision' (pre-revision shape), 'current'."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'task_drafts'").fetchone() is None:
        return "absent"
    columns = [row[1] for row in db.execute("PRAGMA table_info(task_drafts)")]
    return "current" if "revision" in columns else "no-revision"


def _backfill(db: sqlite3.Connection, out: Path) -> None:
    """An upgrade from before task_drafts: rebuild it from the requests already finished, so a task
    whose draft is still in the queue can be decided. Newest revision per task wins."""
    rows = db.execute("SELECT response, COALESCE(received, started) FROM requests "
                      "WHERE response IS NOT NULL ORDER BY 2").fetchall()
    for response, revision in rows:
        try:
            r = json.loads(response)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("task_id") and r.get("draft_file") and (out / r["draft_file"]).exists():
            _record_task(db, str(r["task_id"]), r["draft_file"], revision)


def reserve(out_dir: str | Path, key: str, now: float | None = None) -> tuple[str | None, dict | None]:
    """Claim a request before spending on it. Returns (owner, None) when this caller now owns it,
    (None, response) when it already finished, and raises InProgress while another caller has it."""
    now = time.time() if now is None else now
    owner = uuid.uuid4().hex
    db = _requests(out_dir)
    try:
        db.execute("BEGIN IMMEDIATE")   # one writer at a time: read-then-claim can't interleave
        row = db.execute("SELECT owner, started, response FROM requests WHERE key = ?", (key,)).fetchone()
        if row is None:
            db.execute("INSERT INTO requests (key, owner, started, received) VALUES (?, ?, ?, ?)",
                       (key, owner, now, now))
        elif row[2] is not None:
            done = json.loads(row[2])
            # A redelivery after a newer edit has won must not hand back the old copy to repost.
            task_id, draft_file = done.get("task_id"), done.get("draft_file")
            if task_id and draft_file:
                current = db.execute("SELECT draft FROM task_drafts WHERE task_id = ?", (task_id,)).fetchone()
                if current and current[0] != draft_file:
                    done = {"task_id": task_id, "superseded": True}
            db.execute("COMMIT")
            return None, done
        elif now - row[1] < STALE_AFTER:
            db.execute("ROLLBACK")
            raise InProgress("This request is already being drafted; retry later.")
        else:   # crashed run: take it over, conditional on it still being the old owner
            db.execute("UPDATE requests SET owner = ?, started = ? WHERE key = ? AND owner = ?",
                       (owner, now, key, row[0]))
        db.execute("COMMIT")
        return owner, None
    finally:
        db.close()


def _finish(db: sqlite3.Connection, key: str, owner: str, response: dict, task_id: str | None) -> dict:
    """Record the response and the winning draft; return what the caller should report.
    Caller holds the write transaction. When a newer edit of the task has already finished, this
    completion is superseded: its copy is not the task's current draft, so the report carries the
    flag and no draft body — nothing for a dispatcher to post back as the latest copy."""
    draft_file = response.get("draft_file")
    if task_id and draft_file:
        revision = db.execute("SELECT COALESCE(received, started) FROM requests WHERE key = ?",
                              (key,)).fetchone()[0]
        if not _record_task(db, task_id, draft_file, revision):
            response = {"task_id": task_id, "superseded": True}
    cur = db.execute("UPDATE requests SET response = ?, finished = ?, draft = ? WHERE key = ? AND owner = ? "
                     "AND response IS NULL", (json.dumps(response, ensure_ascii=False), time.time(),
                                              draft_file, key, owner))
    if cur.rowcount != 1:
        raise LostReservation("Another worker took this request over; its result stands.")
    return response

def _record_task(db: sqlite3.Connection, task_id: str, draft_file: str, revision: float) -> bool:
    """Make this the task's draft unless a newer revision of the task already finished. An edited
    task is a new request; if the older request finishes last, its draft must not replace the
    newer one, or a reviewer would approve copy written for the superseded brief.
    Returns True when this draft is (or becomes) the task's current one, False when superseded."""
    cur = db.execute("INSERT INTO task_drafts (task_id, draft, updated, revision) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT(task_id) DO UPDATE SET draft = excluded.draft, updated = excluded.updated, "
                     "revision = excluded.revision "
                     "WHERE task_drafts.revision IS NULL OR excluded.revision >= task_drafts.revision",
                     (task_id, draft_file, time.time(), revision))
    return cur.rowcount == 1


def complete_request(out_dir: str | Path, key: str, owner: str, response: dict) -> dict:
    """Store the finished response (it names the draft file) in one write, only if still the owner.
    Returns what was recorded: a superseded completion stores and returns the flag, not its copy."""
    db = _requests(out_dir)
    try:
        db.execute("BEGIN IMMEDIATE")
        try:
            final = _finish(db, key, owner, response, response.get("task_id"))
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")
        return final
    finally:
        db.close()


def publish(out_dir: str | Path, staged: Path, key: str, owner: str) -> tuple[Path, dict]:
    """Move a staged draft into the review queue, fenced by the reservation.

    Ownership is checked and the draft moved while this worker holds SQLite's write lock, and the
    response and winning draft are recorded before the lock is released. A takeover needs that
    same lock, so it either happens before (this worker sees it, discards its copy and raises
    LostReservation) or after (the request is already finished). A stale worker's draft never
    reaches the queue.

    Returns the queue path and the response to report: the superseded flag with no copy when a
    newer edit of the task already finished first."""
    db = _requests(out_dir)
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT owner, response FROM requests WHERE key = ?", (key,)).fetchone()
        if row is None or row[0] != owner or row[1] is not None:
            db.execute("ROLLBACK")
            discard(staged)
            raise LostReservation("Another worker took this request over; its result stands.")
        try:
            path = _enqueue(Path(out_dir), staged)
            response = response_for(path)
            final = _finish(db, key, owner, response, response.get("task_id"))
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")
        return path, final
    finally:
        db.close()


def release(out_dir: str | Path, key: str, owner: str) -> None:
    """Free a reservation after a failure so a retry can take it over at once. The row stays and
    keeps the original receipt time: a retried request must rank as its first arrival, or an old
    retry could outrank a newer edit of the same task. Only the owner's own unfinished row."""
    db = _requests(out_dir)
    try:
        # A freed row reads as long-stale (-STALE_AFTER is stale under any clock, even one at 0),
        # so the retry takes over immediately — and the row keeps its original `received`.
        db.execute("UPDATE requests SET started = ? WHERE key = ? AND owner = ? AND response IS NULL",
                   (-STALE_AFTER, key, owner))
    finally:
        db.close()


def response_for(path: Path) -> dict:
    """The /draft response, rebuilt from a saved draft. Used when a run saved its draft but stopped
    before recording the response: the retry returns that draft instead of paying for another."""
    meta, body = read(path)
    return {"task_id": meta.get("task_id"), "title": meta.get("title"),
            "passed": meta.get("status") != "qa-failed", "status": meta.get("status"),
            "draft_file": path.name, "draft": body, "qa": meta.get("qa"), "qa_text": meta.get("qa_text", "")}


def draft_for_request(out_dir: str | Path, key: str) -> Path | None:
    for p in drafts(out_dir):
        if read(p)[0].get("request") == key:
            return p
    return None


def stage(result: Result, brief_text: str, out_dir: str | Path, now: datetime | None = None,
          task_id: str | None = None, request: str | None = None) -> Path:
    """Write a draft and its brief (and schema, for a blog) to a private staging folder.
    Nothing there is in the review queue until publish() or save() moves it."""
    now = now or datetime.now(timezone.utc)
    staged = Path(out_dir) / ".staging" / uuid.uuid4().hex
    staged.mkdir(parents=True)
    meta = {
        "title": result.brief.title,
        "task_id": task_id,
        "channel": result.brief.channel,
        "status": "in-review" if result.report.passed else "qa-failed",
        "qa": result.report.as_dict(),
        "qa_text": result.report.text(),
        "request": request,
        "sources": result.sources,
        "model": result.model,
        "attempts": result.attempts,
        "created": now.isoformat(timespec="seconds"),
    }
    (staged / "stem").write_text(f"{now:%Y-%m-%d}-{result.brief.channel}-{slugify(result.brief.title)}")
    (staged / "brief.md").write_text(brief_text)
    _write(staged / "draft.md", meta, result.draft)
    if result.brief.channel == "blog":
        (staged / "schema.json").write_text(seo.schema_json(result.draft) + "\n")
    return staged


def discard(staged: Path) -> None:
    shutil.rmtree(staged, ignore_errors=True)


def _enqueue(out: Path, staged: Path) -> Path:
    """Claim a queue filename and move the staged files under it (the draft last, so a draft in
    the queue always has its brief beside it)."""
    path = _claim(out, (staged / "stem").read_text())
    os.replace(staged / "brief.md", out / f"{path.stem}.brief.md")
    if (staged / "schema.json").exists():
        os.replace(staged / "schema.json", out / f"{path.stem}.schema.json")
    os.replace(staged / "draft.md", path)
    discard(staged)
    return path


def save(result: Result, brief_text: str, out_dir: str | Path, now: datetime | None = None,
         task_id: str | None = None, request: str | None = None) -> Path:
    """Stage and enqueue in one step, for drafts with no request to fence (the CLI, or a call
    with neither task nor event ID). A task's draft is still recorded as its current one."""
    out = Path(out_dir)
    path = _enqueue(out, stage(result, brief_text, out, now, task_id, request))
    if task_id:
        db = _requests(out)
        try:
            _record_task(db, task_id, path.name, time.time())
        finally:
            db.close()
    return path


def drafts(out_dir: str | Path) -> list[Path]:
    # Only real drafts: not briefs, and not an empty file another save has just claimed.
    return sorted(p for p in Path(out_dir).glob("*.md")
                  if not p.name.endswith(".brief.md") and p.stat().st_size > 0)


def draft_for_task(out_dir: str | Path, task_id: str) -> Path | None:
    """The task's recorded winning draft: what a reviewer approves or rejects from the task board.
    Looked up by identity, never by "newest file", so a stray file can't be the one approved."""
    db = _requests(out_dir)
    try:
        row = db.execute("SELECT draft FROM task_drafts WHERE task_id = ?", (task_id,)).fetchone()
    finally:
        db.close()
    if row is None:
        return None
    path = Path(out_dir) / row[0]
    return path if path.exists() else None


def decide(path: str | Path, decision: str, reason: str | None = None, note: str = "") -> Path | None:
    """Approve or reject a draft. Returns the replacement brief's path on a rejection."""
    path = Path(path)
    with _draft_lock(path):   # read-modify-write of the draft and its log entry happen together
        return _decide(path, decision, reason, note)


def _decide(path: Path, decision: str, reason: str | None, note: str) -> Path | None:
    meta, body = read(path)
    if decision == "approve":
        if meta.get("status") != "in-review":
            raise ValueError(f'Only drafts in review can be approved; this one is "{meta.get("status")}". Fix QA first.')
        meta["status"] = "approved"
    elif decision == "reject":
        if reason not in REJECTION_REASONS:
            raise ValueError(f"Reason must be one of: {', '.join(REJECTION_REASONS)}")
        meta["status"] = "rejected"
    else:
        raise ValueError("Decision must be approve or reject.")

    meta["decision"] = {"by": "reviewer", "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "reason": reason, "note": note}
    _write(path, meta, body)
    # An append-only log: the record of what reviewers accept and why they reject.
    with open(path.parent / "decisions.jsonl", "a") as f:
        f.write(json.dumps({"draft": path.name, "channel": meta.get("channel"), "decision": decision,
                            "reason": reason, "note": note, "at": meta["decision"]["at"]}) + "\n")

    if decision == "reject":
        brief_path = path.parent / f"{path.stem}.brief.md"
        text = brief_path.read_text() if brief_path.exists() else f"# {meta['title']}\n**Channel:** {meta['channel']}\n"
        text = re.sub(r"^[ \t]*(?:\*\*)?Rejection Context(?:\*\*)?:.*\n?", "", text, flags=re.M | re.I).rstrip()
        replacement = path.parent / f"{path.stem}.replacement.brief.md"
        replacement.write_text(f"{text}\n**Rejection Context:** {reason}{(' (' + note + ')') if note else ''}\n")
        return replacement
    return None
