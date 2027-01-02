"""Durable MCP queue and isolated spawned workers. No document bytes in futures or logs."""
import asyncio
import json
import logging
import multiprocessing
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from pathlib import Path

from . import _safe_files as fs

import psutil

from ._hardening import local_network
from .errors import Cancelled, Doc2MdError, InvalidOptions
from .security import private_dir, private_file, sweep_snapshots

ACTIVE = ("queued", "running")
SEGMENT_PAGES = 100   # pages per stored Markdown segment (read_markdown pages through them)
RESUMABLE = ("cancelled", "interrupted", "error")


class JobNotFound(Doc2MdError):
    code = "JOB_NOT_FOUND"


def error_code(exc):
    if isinstance(exc, Doc2MdError):
        return exc.code
    if isinstance(exc, FileExistsError):
        return "OUTPUT_EXISTS"
    return "CONVERSION_FAILED"


def _owns_job(pid, started):
    # Legacy rows lack proof of ownership. Never signal or trust a recycled PID.
    if started is None or not pid or pid < 1:
        return False
    try:
        if not fs.WINDOWS:
            os.kill(pid, 0)
        process = psutil.Process(pid)
        return process.create_time() == started and process.status() != psutil.STATUS_ZOMBIE
    except (OSError, psutil.Error, OverflowError):
        return False


class JobStore:
    def __init__(self, data_root):
        self.folder = private_dir(Path(data_root) / ".doc2md-mcp")
        sweep_snapshots(self.folder)
        self.db = self.folder / "jobs.sqlite3"
        fs.close(private_file(self.db))
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs(
                    id TEXT PRIMARY KEY, spec TEXT, status TEXT, owner INTEGER,
                    started REAL, updated REAL, current INTEGER DEFAULT 0, total INTEGER DEFAULT 1,
                    cancel INTEGER DEFAULT 0, error TEXT);
                CREATE TABLE IF NOT EXISTS files(
                    job TEXT, idx INTEGER, result TEXT, markdown TEXT, checkpoint TEXT,
                    PRIMARY KEY(job, idx));
                CREATE TABLE IF NOT EXISTS segments(
                    job TEXT, idx INTEGER, seg INTEGER, first_page INTEGER, last_page INTEGER,
                    start INTEGER, chars INTEGER, markdown TEXT,
                    PRIMARY KEY(job, idx, seg));
            """)
            # Serialize the migration and recovery with concurrent claims and resumes.
            db.execute("BEGIN IMMEDIATE")
            if "owner_start" not in {r["name"] for r in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN owner_start REAL")
            active = db.execute("SELECT id,owner,owner_start FROM jobs WHERE status IN ('running','queued')")
            for row in active.fetchall():
                if not _owns_job(row["owner"], row["owner_start"]):
                    db.execute("UPDATE jobs SET status='interrupted',updated=? WHERE id=?",
                               (time.time(), row["id"]))

            expired = self._expire(db) or []
        self.remove_page_checkpoints(expired)
        self._sweep_orphan_pages()

    def _sweep_orphan_pages(self):
        """Page checkpoints whose job no longer exists (crash between delete and cleanup)."""
        folder = self.folder / "pages"
        if not folder.is_dir() or fs.linked(folder):
            return
        with self.connect() as db:
            known = {row[0] for row in db.execute("SELECT id FROM jobs")}
        orphans = {name.split("-", 1)[0] for name in fs.listdir(folder)} - known
        if orphans:
            self.remove_page_checkpoints(orphans)
        # Page workers' scratch (OCR temporaries) left by a killed server: remove it now,
        # not when the job is resumed or expires. Live conversions hold their scratch lock.
        from .engine.store import PageCheckpointStore
        for name in fs.listdir(folder):
            child = folder / name
            if re.fullmatch(r"[a-f0-9]{32}-\d+", name) and child.is_dir() and not fs.linked(child):
                try:
                    PageCheckpointStore(child).sweep_scratch()
                except OSError:
                    pass

    @staticmethod
    def _expire(db):
        from . import config

        try:
            days = config.load_config()["retention_days"]
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            return  # Unreadable settings must never cause deletion.
        if type(days) is not int or not 1 <= days <= 365:
            return
        cutoff = time.time() - days * 86400
        db.execute("PRAGMA secure_delete=ON")
        expired = db.execute("SELECT id FROM jobs WHERE updated < ? AND status NOT IN ('running','queued')",
                             (cutoff,)).fetchall()
        db.executemany("DELETE FROM files WHERE job=?", expired)
        db.executemany("DELETE FROM segments WHERE job=?", expired)
        db.executemany("DELETE FROM jobs WHERE id=?", expired)
        return [row[0] for row in expired]

    def page_store(self, job_id, idx):
        """Private page checkpoints of one file of one job (deleted with the job)."""
        from .engine.store import PageCheckpointStore
        return PageCheckpointStore(self.folder / "pages" / f"{job_id}-{idx}")

    def remove_page_checkpoints(self, job_ids):
        """Delete page checkpoints of expired jobs (plaintext derived data)."""
        from .engine.store import _remove_tree
        folder = self.folder / "pages"
        try:
            fd = fs.open(folder, os.O_RDONLY | fs.DIRECTORY | fs.NOFOLLOW)
        except OSError:
            return
        try:
            wanted = set(job_ids)
            for name in fs.listdir(fd):
                if name.split("-", 1)[0] in wanted:
                    child = fs.open(name, os.O_RDONLY | fs.DIRECTORY | fs.NOFOLLOW, dir_fd=fd)
                    try:
                        for key in fs.listdir(child):
                            _remove_tree(child, key)
                    finally:
                        fs.close(child)
                    try:
                        fs.rmdir(name, dir_fd=fd)
                    except OSError:
                        pass
        finally:
            fs.close(fd)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, spec):
        job_id = uuid.uuid4().hex
        now = time.time()
        with self.connect() as db:
            db.execute("""INSERT INTO jobs(id,spec,status,owner,owner_start,started,updated,total)
                          VALUES(?,?,'queued',?,?,?,?,?)""",
                       (job_id, json.dumps(spec), os.getpid(), psutil.Process().create_time(),
                        now, now, len(spec["items"]) if spec.get("folder") else 100))
        return job_id

    def row(self, job_id, policy=None):
        with self.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise JobNotFound()
        row = dict(row)
        spec = row["spec"] = json.loads(row["spec"])
        if policy:
            # Jobs are not bearer tokens. Reauthorize even when reading a cached result.
            for item in spec["items"]:
                for key in ("source", "target"):
                    if item.get(key):
                        path = Path(item[key])
                        policy.authorize_stored(path, write=key == "target")
            if spec.get("folder"):
                policy.check(spec["folder"], directory=True, missing=True)
                policy.check(spec["output_dir"], directory=True, write=True)
        return row

    def ids(self, status=None):
        with self.connect() as db:
            return [r[0] for r in db.execute(
                "SELECT id FROM jobs WHERE (? IS NULL OR status=?) ORDER BY updated DESC",
                (status, status))]

    def claim(self, job_id, owner):
        # Once running, the worker owns the job. It may outlive its stdio
        # parent. A second server must not replay it while it is publishing.
        with self.connect() as db:
            changed = db.execute("""UPDATE jobs SET owner=?,owner_start=?,status='running',updated=?
                                    WHERE id=? AND owner=? AND status='queued'""",
                                 (os.getpid(), psutil.Process().create_time(), time.time(), job_id, owner))
            return changed.rowcount == 1

    def resume(self, job_id):
        with self.connect() as db:
            changed = db.execute("""UPDATE jobs SET status='queued',owner=?,owner_start=?,current=0,cancel=0,error=NULL,updated=?
                                    WHERE id=? AND status IN ('cancelled','interrupted','error')""",
                                 (os.getpid(), psutil.Process().create_time(), time.time(), job_id))
            if not changed.rowcount:
                raise InvalidOptions()

    def cancel(self, job_id):
        with self.connect() as db:
            db.execute("""UPDATE jobs SET cancel=1,updated=? WHERE id=? AND status IN ('queued','running')""",
                       (time.time(), job_id))

    def cancelled(self, job_id):
        with self.connect() as db:
            return bool(db.execute("SELECT cancel FROM jobs WHERE id=?", (job_id,)).fetchone()[0])

    def update(self, job_id, status, current=None, total=None, error=None):
        with self.connect() as db:
            db.execute("""UPDATE jobs SET status=?,current=coalesce(?,current),
                          total=coalesce(?,total),updated=?,error=?
                          WHERE id=? AND status IN ('queued','running')""",
                       (status, current, total, time.time(), error, job_id))

    def results(self, job_id):
        with self.connect() as db:
            return {row[0]: json.loads(row[1]) for row in db.execute(
                "SELECT idx,result FROM files WHERE job=? AND result IS NOT NULL ORDER BY idx", (job_id,))}

    def complete(self, job_id, idx, result, body):
        """Store a file's result. ``body`` (a result body or None) is stored as
        page-aligned segments so reads never load the whole document."""
        if isinstance(body, str):
            from .results import TextBody
            body = TextBody(body)
        with self.connect() as db:
            db.execute("DELETE FROM segments WHERE job=? AND idx=?", (job_id, idx))
            start = 0
            if body is not None:
                for seg, (first, last, text) in enumerate(body.segments(SEGMENT_PAGES)):
                    db.execute("INSERT INTO segments VALUES(?,?,?,?,?,?,?,?)",
                               (job_id, idx, seg, first, last, start, len(text), text))
                    start += len(text)
            db.execute("""INSERT INTO files(job,idx,result,markdown) VALUES(?,?,?,?)
                          ON CONFLICT(job,idx) DO UPDATE SET result=excluded.result,
                          markdown=excluded.markdown,
                          checkpoint=CASE WHEN excluded.markdown IS NULL THEN checkpoint END""",
                       (job_id, idx, json.dumps(result), None if body is None else ""))

    def segments(self, job_id, idx):
        """``[(seg, first_page, last_page, start, chars)]``; empty for v3.0 rows."""
        with self.connect() as db:
            return [tuple(row) for row in db.execute(
                "SELECT seg,first_page,last_page,start,chars FROM segments WHERE job=? AND idx=? ORDER BY seg",
                (job_id, idx))]

    def segment_text(self, job_id, idx, seg):
        with self.connect() as db:
            row = db.execute("SELECT markdown FROM segments WHERE job=? AND idx=? AND seg=?",
                             (job_id, idx, seg)).fetchone()
        if not row:
            raise JobNotFound()
        return row[0]

    def markdown(self, job_id, idx):
        """The whole stored Markdown (v3.0 rows kept it in ``files.markdown``)."""
        segments = self.segments(job_id, idx)
        if segments:
            return "".join(self.segment_text(job_id, idx, seg[0]) for seg in segments)
        with self.connect() as db:
            row = db.execute("SELECT markdown FROM files WHERE job=? AND idx=?", (job_id, idx)).fetchone()
            if not row or not row[0]:
                raise JobNotFound()
            return row[0]

    def head(self, job_id, idx, chars):
        """The first ``chars`` characters, reading only the segments needed."""
        parts, total = [], 0
        segments = self.segments(job_id, idx)
        if not segments:
            with self.connect() as db:
                row = db.execute("SELECT substr(markdown,1,?) FROM files WHERE job=? AND idx=?",
                                 (chars, job_id, idx)).fetchone()
            return row[0] if row and row[0] else ""
        for seg, _, _, _, size in segments:
            if total >= chars:
                break
            text = self.segment_text(job_id, idx, seg)[:chars - total]
            parts.append(text)
            total += len(text)
        return "".join(parts)


class Checkpoint:
    def __init__(self, store, job_id, idx):
        self.store, self.key = store, (job_id, idx)

    def load(self):
        with self.store.connect() as db:
            row = db.execute("SELECT checkpoint FROM files WHERE job=? AND idx=?", self.key).fetchone()
            return json.loads(row[0]) if row and row[0] else None

    def save(self, state):
        with self.store.connect() as db:
            db.execute("INSERT OR REPLACE INTO files(job,idx,checkpoint) VALUES(?,?,?)",
                       (*self.key, json.dumps(state)))


class JobToken:
    def __init__(self, store, job_id):
        self.store, self.job_id = store, job_id

    @property
    def cancelled(self):
        return self.store.cancelled(self.job_id)

    def raise_if_cancelled(self):
        if self.cancelled:
            raise Cancelled()


def _output_present(policy, spec, target):
    """True if ``target`` exists, after clearing what a killed publish left in its folder.

    Works inside the folder pinned by the path policy, and only within the job's
    destination. When that cannot be established the earlier decision stands
    (publication re-validates the path anyway).
    """
    from ._paths import is_within
    from .export import recover
    target = Path(target)
    dest = spec.get("output_dir")
    if dest and not is_within(target.parent, dest):
        return True
    try:
        with policy.output_directory(target.parent):
            recover(Path("."))
            return os.path.lexists(target.name)
    except Exception:
        return True


def _still_complete(policy, spec, item, result):
    """Whether a result recorded by an earlier run still holds: its output files exist."""
    if not item.get("target"):
        return True
    if result.get("status") == "skipped":
        return _output_present(policy, spec, item["target"])
    # Recover first: an overwrite killed after claiming this name leaves an empty placeholder
    # there, which is not this result's output.
    paths = [p for p in [result.get("output_path"), *(result.get("volumes") or [])] if p]
    return all(_output_present(policy, spec, p) for p in paths)


def _run(store, job_id, policy, egress, owner):
    from .mcp_documents import convert_one
    if not store.claim(job_id, owner):
        return
    token = JobToken(store, job_id)
    try:
        spec = store.row(job_id, policy)["spec"]
        completed = store.results(job_id)
        folder = bool(spec.get("folder"))
        total = len(spec["items"]) if folder else 100
        last = 0
        previous = 0.0
        phase_start = 0

        def progress(event):
            nonlocal last, previous, phase_start
            if folder:
                return
            if event.phase in ("classify", "extract", "estimate"):
                # Page-window engine: triage 0-10, pages 10-99, publication 100.
                if event.phase == "estimate":
                    return
                value = (int(10 * event.fraction) if event.phase == "classify"
                         else 10 + int(89 * event.fraction))
                if value > last:
                    store.update(job_id, "running", value, total)
                    last = phase_start = value
                    previous = 1.0
                return
            # The reader restarts page numbering for extraction after table
            # detection and can restart again for AI chunks. Each pass gets
            # half the remaining range, leaving 100 for durable publication.
            if event.fraction < previous:
                phase_start = last
            previous = event.fraction
            value = phase_start + int((100 - phase_start) * previous / 2)
            if value > last:
                store.update(job_id, "running", value, total)
                last = value

        errors = []
        for idx, item in enumerate(spec["items"]):
            token.raise_if_cancelled()
            if idx in completed and completed[idx]["status"] != "error":
                if _still_complete(policy, spec, item, completed[idx]):
                    continue
                item = dict(item, skip=False, expected=None)   # its output is gone: produce it
            store.update(job_id, "running", idx, total)

            try:
                if item.get("error") == "OUTPUT_EXISTS":
                    raise FileExistsError()
                if item.get("skip") and item.get("target") and not _output_present(policy, spec, item["target"]):
                    # The skip was decided when the job was planned; its output is gone now
                    # (or was only a placeholder a killed publish left): produce it.
                    item = dict(item, skip=False, expected=None)
                if item.get("skip"):
                    result, body = {"status": "skipped", "error_code": item.get("reason")}, None
                else:
                    result, body = convert_one(policy, egress, spec, item, token, progress,
                                               Checkpoint(store, job_id, idx))
            except Cancelled:
                raise
            except Exception as exc:
                errors.append(error_code(exc))
                result, body = {"status": "error", "error_code": errors[-1], **getattr(exc, "details", {})}, None
            store.complete(job_id, idx, result, body)
            if body is not None:
                body.release()  # stored and published: drop this file's page checkpoints
        if errors and not folder:
            store.update(job_id, "error", error=errors[0])
        else:
            store.update(job_id, "error" if errors else "done", total, total, errors[0] if errors else None)
    except Cancelled:
        store.update(job_id, "cancelled")
    except Exception as exc:
        store.update(job_id, "error", error=error_code(exc))


# Bound at import: an audit hook must never import (imports raise audit events).
_local_network = local_network


def _watch_parent():
    # The spawn sentinel closes even if only the server PID is killed. Workers
    # blocked in the executor queue would otherwise keep the tracker alive.
    multiprocessing.parent_process().join()
    os._exit(1)


def _worker():
    # Discard native-library diagnostics too. They can contain document fragments.
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    sys.addaudithook(_local_network)
    threading.Thread(target=_watch_parent, daemon=True).start()


class Runner:
    """Bound work across conversions and PDF utilities. Workers persist results themselves."""
    def __init__(self, store, egress, limits):
        self.store, self.egress, self.limits = store, egress, limits
        self.pool = self._new_pool()

    def _new_pool(self):
        return ProcessPoolExecutor(max_workers=self.limits.max_workers, initializer=_worker,
                                   mp_context=multiprocessing.get_context("spawn"))

    def _submit(self, func, *args):
        try:
            return self.pool.submit(func, *args)
        except BrokenProcessPool:
            self.pool.shutdown(wait=False)
            self.pool = self._new_pool()
            return self.pool.submit(func, *args)

    async def call(self, func, *args):
        try:
            return await asyncio.wrap_future(self._submit(func, *args))
        except BrokenProcessPool:
            self._interrupted()
            raise

    def _interrupted(self):
        try:
            sweep_snapshots(self.store.folder)
            os.write(2, b"doc2md-mcp: WORKER_INTERRUPTED\n")
        except OSError:
            pass

    def start(self, policy, spec=None, job_id=None):
        if job_id:
            self.store.row(job_id, policy)
            self.store.resume(job_id)
        else:
            job_id = self.store.create(spec)

        def finished(future):
            if future.cancelled() or future.exception():
                self._interrupted()
                self.store.update(job_id, "interrupted")

        self._submit(_run, self.store, job_id, policy, self.egress, os.getpid()).add_done_callback(finished)
        return job_id
