"""No-clobber atomic publishing and Markdown export (moved from pdf_to_markdown.py)."""
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import socket
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from ._deps import get_docx

def numbered_paths(target):
    yield target
    number = 2
    while True:
        yield target.with_name(f"{target.stem} ({number}){target.suffix}")
        number += 1


def new_images_directory(output_path):
    for folder in numbered_paths(output_path.with_name(output_path.stem + "_images")):
        try:
            folder.mkdir(parents=True)
            return folder
        except FileExistsError:
            continue


_CURRENT = object()


def file_identity(path):
    """``(st_dev, st_ino)`` of whatever is at ``path`` (a link itself, not its
    target), or None if nothing is there."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino


def require_replaceable(path):
    """Raise unless ``path`` is absent or a regular file.

    ``--overwrite`` replaces a previous output file only: never a folder, a
    link or anything else that happens to sit at the output path.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode):
        raise FileExistsError(errno.EEXIST, "Existing output is not a regular file; it was kept", str(path))


def _is_regular(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


@dataclass
class ExportRecord:
    """Manifest proof for the prior file and hash of the bytes we actually staged."""
    prior: str | None = None
    digest: str | None = None

    def matches(self, path):
        if not self.prior:
            return False
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                        and hashlib.file_digest(stream, "sha256").hexdigest() == self.prior)
        except OSError:
            return False


def publish_output(source, target, content, output_format="markdown", *, overwrite=False, unique=False,
                   expected=_CURRENT, record=None):
    """Publish a complete file atomically, refusing collisions by default.

    With ``overwrite``, only the file the caller checked is replaced:
    ``expected`` is its :func:`file_identity` from before the conversion
    (None: nothing was there, so the file is created exclusively). A file
    created or swapped in meanwhile is kept and ``FileExistsError`` is raised.
    Without ``expected`` the identity is taken now. CLI and MCP supply an
    ExportRecord to require a matching digest as well as filesystem identity.

    The file is staged privately first; the checks are repeated and the file
    is placed while this process holds the destination's publish lock.
    """
    source, target = Path(source), Path(target)
    if source.resolve() == target.resolve() or (target.exists() and source.samefile(target)):
        raise ValueError("Input and output refer to the same file")
    if isinstance(content, str):
        if not content.strip():
            raise ValueError("Conversion produced no content")
    elif not hasattr(content, "iter_markdown"):
        raise ValueError("Conversion produced no content")
    target.parent.mkdir(parents=True, exist_ok=True)
    if overwrite:
        require_replaceable(target)
        if expected is not None and record is not None and not record.matches(target):
            raise FileExistsError(errno.EEXIST, "Not an unmodified doc2md export", str(target))
    elif not unique and os.path.lexists(target):
        raise FileExistsError(errno.EEXIST, "Output exists", str(target))
    stage = _Stage.create(target.parent)
    try:
        staged = stage.path / (".new-" + target.name)
        _write_output(staged, content, output_format)
        if record is not None:
            with staged.open("rb") as stream:
                record.digest = hashlib.file_digest(stream, "sha256").hexdigest()
        with destination_lock(target.parent):
            recovered = _sweep_stages(target.parent, keep=stage.path)
            for path in recovered:
                _log.warning("Kept a file from an interrupted publish for review: %s", path)
            if overwrite:
                require_replaceable(target)
                if expected is _CURRENT:
                    expected = file_identity(target)
                _replace_verified(staged, target, expected, stage, record)
                return target
            # A preflight existence check alone races concurrent writers.
            for candidate in numbered_paths(target):
                try:
                    _create_exclusive(staged, candidate)
                    return candidate
                except FileExistsError:
                    if not unique:
                        raise
    finally:
        stage.cleanup()


def _write_output(staged, content, output_format):
    if output_format == "markdown":
        if isinstance(content, str):
            staged.write_text(content, encoding="utf-8")
        else:
            # Streamed from page checkpoints: the whole text is never in memory.
            with open(staged, "xb") as stream:
                visible = False
                for chunk in content.iter_markdown():
                    stream.write(chunk.encode("utf-8"))
                    visible = visible or bool(chunk.strip())
            if not visible:
                raise ValueError("Conversion produced no content")
    else:
        text = content if isinstance(content, str) else "".join(content.iter_markdown())
        export = {"html": ExportManager.to_html, "txt": ExportManager.to_txt,
                  "docx": ExportManager.to_docx}[output_format]
        if not export(text, str(staged)):
            raise ValueError("Export failed")
    if not staged.stat().st_size or (output_format != "docx" and not _has_text(staged)):
        raise ValueError("Export produced an empty file")


# -- the destination's publish lock -------------------------------------------
#
# Publication into one folder is serialized across processes and threads by a
# lock file created with O_EXCL. Exclusive creation is atomic on APFS, HFS+,
# exFAT and SMB, unlike flock, which exFAT and some SMB servers emulate or
# ignore. The file names its owner (host, process ID and process start time).
# A lock is broken only when its owner is provably gone: same host, and that
# process no longer exists (or the ID now belongs to a newer process). A lock
# from another computer is never broken automatically; after the timeout the
# error names the file so a person can remove it. Breaking itself is
# serialized by a second O_EXCL file, so two waiters never both break one lock
# and remove a newer one. flock is still taken where it works, as a fast
# liveness hint, never as the only evidence.

PUBLISH_LOCK = ".doc2md-publish.lock"
PUBLISH_LOCK_TIMEOUT = 300.0
_log = logging.getLogger(__name__)
_HOST = socket.gethostname()


def _process_started(pid):
    try:
        import psutil
        return psutil.Process(pid).create_time()
    except Exception:
        return None


def _owner_record(**extra):
    return dict(extra, pid=os.getpid(), host=_HOST, started=_process_started(os.getpid()))


def _owner_gone(owner):
    """True only if ``owner`` (a lock's JSON) names a process on this host that has exited."""
    if not isinstance(owner, dict) or owner.get("host") != _HOST or type(owner.get("pid")) is not int:
        return False
    pid = owner["pid"]
    if pid == os.getpid():
        return False   # another thread of this process: alive
    try:
        import psutil
        if not psutil.pid_exists(pid):
            return True
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return True   # killed, not yet reaped by its parent
        started = process.create_time()
    except Exception as error:
        return type(error).__name__ == "NoSuchProcess"
    recorded = owner.get("started")
    return isinstance(recorded, (int, float)) and abs(started - recorded) > 1.0   # ID reused


def _read_owner(path):
    """``(identity, raw bytes, owner dict or None, age seconds, flock held)`` of a lock file, or None."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except OSError:
        return (None, b"", None, 0.0, True)   # unreadable: treat as live
    try:
        info = os.fstat(fd)
        raw = os.read(fd, 4096)
        held = False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except BlockingIOError:
            held = True
        except OSError:
            pass   # flock unsupported here: the owner record decides
    finally:
        os.close(fd)
    try:
        owner = json.loads(raw)
    except ValueError:
        owner = None
    return (info.st_dev, info.st_ino), raw, owner, time.time() - info.st_mtime, held


def _lock_is_stale(found):
    identity, raw, owner, age, held = found
    if held or identity is None:
        return False
    if owner is None:
        return not raw and age > 60   # created, then killed before its owner was written
    return _owner_gone(owner)


def _create_lock_file(path, owner):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, json.dumps(owner).encode("utf-8"))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            pass   # unsupported, or a waiter is probing it this instant: the owner record suffices
    except BaseException:
        os.close(fd)
        os.unlink(path)
        raise
    return fd


def _break_stale(path):
    """Remove the lock at ``path`` if its owner is gone. True if the caller should retry at once."""
    found = _read_owner(path)
    if found is None:
        return True
    if not _lock_is_stale(found):
        return False
    breaker = path.with_name(path.name + ".break")
    try:
        fd = _create_lock_file(breaker, _owner_record(breaking=True))
    except FileExistsError:
        other = _read_owner(breaker)
        if other is not None and _lock_is_stale(other):
            again = _read_owner(breaker)
            if again is not None and again[:2] == other[:2]:
                breaker.unlink(missing_ok=True)   # a breaker killed mid-break
        return False
    try:
        again = _read_owner(path)
        # Only the very file judged stale is removed; a newer lock is left alone.
        if again is not None and again[:2] == found[:2]:
            path.unlink(missing_ok=True)
    finally:
        breaker.unlink(missing_ok=True)
        os.close(fd)
    return True


class destination_lock:
    """Hold the publish lock of ``folder`` (a context manager). Raises
    ``BlockingIOError`` if a live publisher keeps it past ``timeout`` seconds."""

    def __init__(self, folder, timeout=None):
        self.path = Path(folder) / PUBLISH_LOCK
        self.timeout = PUBLISH_LOCK_TIMEOUT if timeout is None else timeout
        self.fd = None

    def __enter__(self):
        owner = _owner_record(token=secrets.token_hex(16))
        deadline, delay = time.monotonic() + self.timeout, 0.01
        while True:
            try:
                self.fd = _create_lock_file(self.path, owner)
                self.raw = json.dumps(owner).encode("utf-8")
                return self
            except FileExistsError:
                pass
            if _break_stale(self.path):
                continue
            if time.monotonic() >= deadline:
                raise BlockingIOError(errno.EBUSY, "Another doc2md process is publishing to this folder. "
                                      "If none is running, delete the lock file", str(self.path))
            time.sleep(delay)
            delay = min(delay * 2, 0.2)

    def __exit__(self, *exc):
        try:
            found = _read_owner(self.path)
            if found is not None and found[1] == self.raw:
                self.path.unlink(missing_ok=True)
        finally:
            os.close(self.fd)
            self.fd = None


# -- private stage folders ----------------------------------------------------
#
# A stage is ``.doc2md-stage-<32 hex>`` beside the output, holding a ``.lock``
# whose JSON repeats that token and names the owning process. Only folders
# that match both are ever cleaned, and inside them only names doc2md writes:
# ``.new-*`` (staged output), ``.marker``, ``.lock``, and files moved aside
# from the destination, ``.replaced-[<sha256>-]<name>`` and
# ``.stale-<sha256>-<name>``. A moved-aside file is deleted only once it is
# verified as the unmodified export the publisher meant to replace and the new
# file is in place; otherwise it is put back beside the output (under a
# numbered name if that is taken) and reported.

_STAGE_PREFIX = ".doc2md-stage-"
_STAGE_NAME = re.compile(r"\.doc2md-stage-([0-9a-f]{32})")
_ASIDE = re.compile(r"\.(replaced|stale)-(?:([0-9a-f]{64})-)?(.+)")


class _Stage:
    def __init__(self, path, lock, token):
        self.path, self.lock, self.token = path, lock, token
        self.verified = set()   # moved-aside names this process verified and replaced

    @classmethod
    def create(cls, folder):
        token = secrets.token_hex(16)
        path = Path(folder) / (_STAGE_PREFIX + token)
        os.mkdir(path, 0o700)
        try:
            lock = _create_lock_file(path / ".lock", _owner_record(stage=token))
        except BaseException:
            os.rmdir(path)
            raise
        return cls(path, lock, token)

    def __truediv__(self, name):
        return self.path / name

    def cleanup(self):
        try:
            _clean_stage(self.path, self.verified)
        finally:
            os.close(self.lock)


def _stage_owner(stage):
    """The owner record of a doc2md stage folder, or None if it is not one (never cleaned)."""
    match = _STAGE_NAME.fullmatch(stage.name)
    if match is None:
        return None
    try:
        info = os.lstat(stage)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            return None
        lock = os.lstat(stage / ".lock")
    except OSError:
        return None
    if not stat.S_ISREG(lock.st_mode) or lock.st_nlink != 1:
        return None
    found = _read_owner(stage / ".lock")
    if found is None or not isinstance(found[2], dict) or found[2].get("stage") != match[1]:
        return None
    return found


def _clean_stage(stage, verified=()):
    """Remove doc2md's own files from a stage; return files put back for review.

    Never deletes recursively and never deletes anything it cannot identify.
    The folder (and its ``.lock``) stays while anything else is left in it.
    """
    recovered = []
    try:
        names = os.listdir(stage)
    except OSError:
        return recovered
    for name in names:
        path = stage / name
        if name == ".lock" or not _is_regular(path):
            continue
        if name.startswith(".new-") or name == ".marker":
            path.unlink(missing_ok=True)
            continue
        aside = _ASIDE.fullmatch(name)
        if aside is None:
            continue   # not something doc2md wrote: left alone
        _, digest, original = aside.groups()
        target = stage.parent / original
        unmodified = bool(digest) and _file_sha256(path) == digest
        if name in verified or (unmodified and os.path.lexists(target)):
            path.unlink(missing_ok=True)   # the verified, superseded export
            continue
        # The replacement never arrived (restore the original), or the file is not
        # verifiably doc2md's: keep it beside the output, never delete it.
        try:
            restored = _put_back(path, target)
        except OSError:
            continue
        path.unlink(missing_ok=True)
        if not unmodified:
            recovered.append(restored)
    try:
        left = os.listdir(stage)
    except OSError:
        return recovered
    if left == [".lock"]:
        (stage / ".lock").unlink(missing_ok=True)
        try:
            stage.rmdir()
        except OSError:
            pass
    return recovered


def _sweep_stages(folder, keep=None):
    """Clean stages beside the output whose owner is gone. Returns files put back for review."""
    recovered = []
    try:
        names = [n for n in os.listdir(folder) if n.startswith(_STAGE_PREFIX)]
    except OSError:
        return recovered
    for name in names:
        stage = Path(folder) / name
        if keep is not None and stage == Path(keep):
            continue
        found = _stage_owner(stage)
        if found is None or not _lock_is_stale(found):
            continue   # not doc2md's, or a live publish
        recovered.extend(_clean_stage(stage))
    return recovered


def _has_text(path):
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            if block.strip():
                return True
    return False


class VolumeContent:
    """One volume of a paged result, streamed for :func:`publish_output`."""

    def __init__(self, body, volume, count):
        self.body, self.volume, self.count = body, volume, count

    def iter_markdown(self):
        return self.body.iter_markdown(self.volume, self.count)


def volume_targets(target, body, split_pages):
    """``(index path, [(volume path, Volume)])`` for ``target`` = ``name.md``."""
    from .engine.assemble import volume_names
    target = Path(target)
    volumes = body.volumes(split_pages)
    names = volume_names(target.stem, len(volumes), target.suffix)
    return (target.with_name(f"{target.stem}.index{target.suffix}"),
            [(target.with_name(name), volume) for name, volume in zip(names, volumes)])


# -- volume sets ---------------------------------------------------------------
#
# The index of a split export ends with a machine-readable block naming every
# volume and its SHA-256, then a seal: the SHA-256 of everything before it.
# A set is complete only if the seal holds, the block says "complete" and
# every listed volume is a regular file with the listed digest. While a set is
# being replaced the index is a sealed "publishing" marker that says so in
# plain words, so an interrupted publish never leaves a mixed set that looks
# complete, and a rerun can tell doc2md's own files from the user's.

_SET = "<!-- doc2md-volume-set "
_SEAL = "<!-- doc2md-index-sha256: "
_SET_LINE = re.compile(r"^<!-- doc2md-volume-set (\{.*\}) -->$", re.M)
_SEAL_LINE = re.compile(r"<!-- doc2md-index-sha256: ([0-9a-f]{64}) -->\n\Z")


def _sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sealed(text, status, volumes, previous=None):
    block = {"version": 1, "status": status, "count": len(volumes), "volumes": volumes}
    if previous:
        block["previous"] = previous
    body = text + "\n" + _SET + json.dumps(block, sort_keys=True, ensure_ascii=False) + " -->\n"
    return body + _SEAL + _sha256_text(body) + " -->\n"


def _marker_text(stem, volumes, previous):
    return _sealed(f"# Index: {stem} — INCOMPLETE\n\n"
                   "doc2md was replacing this set of volumes and did not finish. The volume files beside this "
                   "index may mix two conversions. Do not rely on them: convert again (with --overwrite) to "
                   "finish, or delete them.\n", "publishing", volumes, previous)


def _read_regular(path, limit=16 << 20):
    """``(bytes, (dev, ino))`` of a regular single-link file, never through a link; else None."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            return None
        return stream.read(limit + 1), (info.st_dev, info.st_ino)


def _file_sha256(path):
    """SHA-256 of a regular, single-link file (never followed through a link), else None."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_volume_set(index_path):
    """The sealed volume-set block of a doc2md index, or None if absent, edited or not an index.

    Returns ``{"status", "count", "volumes": {name: sha256}, "previous": {...},
    "digest": sha256 of the exact bytes validated, "identity": (st_dev, st_ino)
    of the file they were read from}``.
    """
    loaded = _read_regular(index_path)
    if loaded is None:
        return None
    return parse_volume_set(loaded[0], loaded[1])


def parse_volume_set(data, identity=None):
    """:func:`read_volume_set` for index bytes already read (a snapshot, say)."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    seal = _SEAL_LINE.search(text)
    if seal is None or _sha256_text(text[:seal.start()]) != seal[1]:
        return None
    blocks = _SET_LINE.findall(text[:seal.start()])
    try:
        block = json.loads(blocks[-1]) if blocks else None
    except ValueError:
        return None
    if (not isinstance(block, dict) or block.get("version") != 1
            or block.get("status") not in ("complete", "publishing")):
        return None
    sets = [block.get("volumes"), block.get("previous") or {}]
    if not all(isinstance(s, dict) and all(isinstance(k, str) and Path(k).name == k and isinstance(v, str)
                                           for k, v in s.items()) for s in sets):
        return None
    if block.get("count") != len(sets[0]):
        return None
    return {"status": block["status"], "count": block["count"], "volumes": sets[0], "previous": sets[1],
            "digest": hashlib.sha256(data).hexdigest(), "identity": identity}


def _index_for(path):
    """``name.index.md`` for ``name.index.md`` or ``name.volNN.md``; else None."""
    path = Path(path)
    if path.name.endswith(".index" + path.suffix):
        return path
    match = re.fullmatch(r"(.+)\.vol\d{2,}", path.stem)
    return path.with_name(f"{match[1]}.index{path.suffix}") if match else None


def verify_volume_set(path, snapshot_sha256=None):
    """What a reader may trust about the split export that ``path`` (an index or a volume) belongs to.

    ``state`` is ``complete`` (sealed index, every listed volume present with
    its recorded digest), ``publishing`` (an interrupted replacement: do not
    rely on it), ``incomplete`` (a volume is missing or changed),
    ``unverified`` (no intact doc2md index, or the set changed while it was
    checked) or ``none`` (not part of a set).

    ``snapshot_sha256`` is the digest of the exact bytes a caller read from
    ``path`` and is about to return. ``complete`` then also means those bytes
    are the ones this index generation lists (for an index: the index
    itself), and the index did not change while the set was checked.
    """
    index = _index_for(path)
    if index is None:
        return {"state": "none", "count": 0, "volumes": [], "problems": []}
    found = read_volume_set(index)
    if found is None:
        problem = "no intact doc2md index" if os.path.lexists(index) else "index missing"
        return {"state": "unverified", "count": 0, "volumes": [], "problems": [f"{index.name}: {problem}"]}
    names = sorted(found["volumes"])
    if found["status"] == "publishing":
        return {"state": "publishing", "count": found["count"], "volumes": names,
                "problems": [f"{index.name}: publishing was interrupted; the volumes may mix two conversions"]}
    name = Path(path).name
    problems = []
    for volume in names:
        digest = _file_sha256(index.with_name(volume))
        if digest is None:
            problems.append(f"{volume}: missing or not a regular file")
        elif digest != found["volumes"][volume]:
            problems.append(f"{volume}: changed since it was published")
    if name != index.name and name not in found["volumes"]:
        problems.append(f"{name}: not part of the set {index.name} lists")
    unverified = []
    if snapshot_sha256 is not None:
        listed = found["digest"] if name == index.name else found["volumes"].get(name)
        if listed is not None and snapshot_sha256 != listed:
            unverified.append(f"{name}: the text read is not the version {index.name} lists "
                              "(it changed while it was read); read it again")
    again = read_volume_set(index)
    if again is None or (again["identity"], again["digest"]) != (found["identity"], found["digest"]):
        unverified.append(f"{index.name}: the set changed while it was checked; read it again")
    if unverified:
        return {"state": "unverified", "count": found["count"], "volumes": names, "problems": unverified + problems}
    return {"state": "incomplete" if problems else "complete", "count": found["count"], "volumes": names,
            "problems": problems}


def _write_stage(staged, content, output_format):
    """Write ``content`` to the private ``staged`` path and return its SHA-256."""
    if output_format != "markdown":
        raise ValueError("Volumes are Markdown only")
    _write_output(staged, content, "markdown")
    with staged.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _snapshot(path):
    """``(identity, sha256)`` of a regular single-link file read through one descriptor, else None."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        return (info.st_dev, info.st_ino), hashlib.file_digest(stream, "sha256").hexdigest()


def publish_volumes(source, target, body, split_pages, output_format="markdown", *, overwrite=False,
                    manifest=None, unique=False):
    """Publish ``name.vol01.md`` ... and ``name.index.md`` beside ``target`` as one set.

    Every volume is staged privately first. Then, holding the destination's
    publish lock (:class:`destination_lock`, shared by every doc2md process),
    every check is repeated and the set is placed. Without ``overwrite`` the
    set is only ever created: any existing file refuses it. With
    ``overwrite``, existing files at the new names are replaced only when they
    are doc2md's own unmodified exports (their digest is in ``manifest``, name
    -> sha256, or in the intact index of the set being replaced), and only
    volumes listed by that predecessor index, still with their listed digest,
    are removed. The old index is first swapped for a sealed "publishing"
    marker, then the volumes are placed, stale predecessor volumes removed and
    the final index goes in last. A reader (and :func:`verify_volume_set`)
    therefore sees the old complete set, the new complete set, or an index
    that says the set is incomplete. With ``unique`` the whole set takes the
    first numbered name that is free for every file. Returns
    ``{"index": path, "volumes": [paths], "digests": {name: sha256},
    "recovered": [paths]}``; ``recovered`` lists files an interrupted earlier
    publish had moved aside and that were put back for review.
    """
    if not hasattr(body, "volumes"):
        raise ValueError("Volumes need a paged PDF result")
    if output_format != "markdown":
        raise ValueError("Volumes are Markdown only")
    target = Path(target)
    if Path(source).resolve() == target.resolve():
        raise ValueError("Input and output refer to the same file")
    target.parent.mkdir(parents=True, exist_ok=True)
    volumes = body.volumes(split_pages)
    if not overwrite and not unique:
        _refuse_existing(target, volumes)   # fail fast; repeated under the lock
    stage = _Stage.create(target.parent)
    try:
        fresh = [_write_stage(stage / f".new-volume-{i}", VolumeContent(body, volume, len(volumes)), "markdown")
                 for i, volume in enumerate(volumes)]
        with destination_lock(target.parent):
            recovered = _sweep_stages(target.parent, keep=stage.path)
            for candidate in numbered_paths(target) if unique else [target]:
                try:
                    published = _publish_set(candidate, body, volumes, fresh, split_pages, manifest or {}, stage,
                                             exclusive=unique or not overwrite)
                except FileExistsError:
                    if unique:
                        continue
                    raise
                published["recovered"] = recovered
                return published
    finally:
        stage.cleanup()


def _set_names(target, count):
    from .engine.assemble import volume_names
    target = Path(target)
    names = volume_names(target.stem, count, target.suffix)
    return target.with_name(f"{target.stem}.index{target.suffix}"), [target.with_name(n) for n in names]


def _refuse_existing(target, volumes):
    index_path, paths = _set_names(target, len(volumes))
    for path in [index_path, *paths]:
        if os.path.lexists(path):
            raise FileExistsError(errno.EEXIST, "Output exists", str(path))


def _publish_set(target, body, volumes, fresh_list, split_pages, manifest, stage, *, exclusive):
    """Place a staged set at ``target``. The caller holds the destination lock."""
    index_path, paths = _set_names(target, len(volumes))
    names = [path.name for path in paths]
    fresh = dict(zip(names, fresh_list))
    if exclusive:
        # Creation only: anything already there refuses the set before a file is touched.
        _refuse_existing(target, volumes)
    index_text = _sealed(body.index_markdown(volumes, names, split_pages), "complete", fresh)
    (stage / ".new-index").write_text(index_text, encoding="utf-8")
    digests = dict(fresh, **{index_path.name: _sha256_text(index_text)})

    on_disk, stale = {}, {}   # name -> (identity, digest) of files that may be replaced / removed
    if not exclusive:
        on_disk, stale = _replaceable(index_path, names, fresh, manifest)

    # Mark the set as being replaced. From here until the final index the index says so.
    previous = {name: digest for name, (_, digest) in on_disk.items() if name != index_path.name}
    previous.update({name: digest for name, (_, digest) in stale.items()})
    marker = _marker_text(index_path.stem.removesuffix(".index"), fresh, previous)
    (stage / ".marker").write_text(marker, encoding="utf-8")
    created = {}   # path -> staged file it came from (None: the marker)
    try:
        if index_path.name in on_disk:
            identity, digest = on_disk[index_path.name]
            _place(stage / ".marker", index_path, identity, stage, digest)
        else:
            _place(stage / ".marker", index_path, None, stage)
            created[index_path] = None
        marker_identity = file_identity(index_path)

        for i, (name, path) in enumerate(zip(names, paths)):
            staged = stage / f".new-volume-{i}"
            if name in on_disk:
                identity, digest = on_disk[name]
                if digest == fresh[name]:
                    continue  # already these bytes (an earlier, interrupted run)
                _place(staged, path, identity, stage, digest)
            else:
                _place(staged, path, None, stage)
                created[path] = staged
    except FileExistsError:
        if exclusive:
            # A file appeared meanwhile (not from doc2md, which holds the lock): withdraw
            # only what this call created, back into the stage, so a numbered name can follow.
            for path, staged in reversed(created.items()):
                if staged is None:
                    if _file_sha256(path) == _sha256_text(marker):
                        os.unlink(path)
                elif _file_sha256(path) == fresh.get(path.name):
                    os.rename(path, staged)
        raise

    # Stale volumes of the predecessor set: re-checked after moving them aside.
    for name, (identity, digest) in stale.items():
        aside_name = f".stale-{digest}-{name}"
        aside = stage / aside_name
        try:
            os.rename(index_path.with_name(name), aside)
        except FileNotFoundError:
            continue
        if file_identity(aside) != identity or _file_sha256(aside) != digest:
            _put_back(aside, index_path.with_name(name))
            aside.unlink(missing_ok=True)
        else:
            stage.verified.add(aside_name)

    # The final index, last: it replaces only the marker this call placed.
    _place(stage / ".new-index", index_path, marker_identity, stage, _sha256_text(marker))
    return {"index": index_path, "volumes": paths, "digests": digests}


def _replaceable(index_path, names, fresh, manifest):
    """What an overwrite may replace and remove, checked under the destination lock.

    Raises FileExistsError for anything that is not doc2md's own unmodified
    export. Returns ``(on_disk, stale)``, each ``{name: (identity, digest)}``.
    Stale volumes come from the predecessor index alone: a file whose name
    merely looks like a volume, or that the folder manifest lists from another
    export, is never removed.
    """
    current = read_volume_set(index_path)
    known = {}
    for name, digest in manifest.items():
        known.setdefault(name, set()).add(digest)
    members = {}   # predecessor set: name -> digests its index lists
    if current is not None:
        for group in (current["volumes"], current["previous"]):
            for name, digest in group.items():
                members.setdefault(name, set()).add(digest)
                known.setdefault(name, set()).add(digest)
    on_disk = {}
    if os.path.lexists(index_path):
        require_replaceable(index_path)
        found = _snapshot(index_path)
        if found is None:
            raise FileExistsError(errno.EEXIST, "Not an unmodified doc2md export", str(index_path))
        if current is not None:
            # The very bytes that were validated: an edit since then refuses the overwrite.
            if found != (current["identity"], current["digest"]):
                raise FileExistsError(errno.EEXIST, "The index changed while it was checked", str(index_path))
        elif found[1] not in known.get(index_path.name, ()):
            raise FileExistsError(errno.EEXIST, "Not an unmodified doc2md export", str(index_path))
        on_disk[index_path.name] = found
    for name in names:
        path = index_path.with_name(name)
        if os.path.lexists(path):
            require_replaceable(path)
            found = _snapshot(path)
            if found is None or (found[1] not in known.get(name, ()) and found[1] != fresh[name]):
                raise FileExistsError(errno.EEXIST, "Not an unmodified doc2md export", str(path))
            on_disk[name] = found
    stem = index_path.name[:-len(".index" + index_path.suffix)]
    pattern = re.compile(rf"{re.escape(stem)}\.vol\d{{2,}}{re.escape(index_path.suffix)}")
    stale = {}
    for name in sorted(members):
        if name in fresh or not pattern.fullmatch(name):
            continue
        found = _snapshot(index_path.with_name(name))
        if found is not None and found[1] in members[name]:
            stale[name] = found
    return on_disk, stale


def _place(staged, path, identity, stage, digest=None):
    """Publish ``staged`` at ``path``: create it exclusively (``identity`` None) or replace the
    file with that identity and digest. The staged file is moved, not linked, where the
    filesystem allows, so the published file is a single link even after a crash."""
    if identity is None:
        _create_exclusive(staged, path, move=True)
    else:
        _replace_verified(staged, path, identity, stage, ExportRecord(digest), move=True)
    staged.unlink(missing_ok=True)


def _rename_noreplace(source, target):
    """Atomically rename, failing with FileExistsError if ``target`` exists.

    True on success, False if this platform or filesystem cannot do it
    (the caller then links or copies exclusively instead).
    """
    import ctypes
    import sys
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "darwin":
            call = libc.renamex_np
            args = (os.fsencode(source), os.fsencode(target), ctypes.c_uint(0x4))   # RENAME_EXCL
        elif sys.platform.startswith("linux"):
            call = libc.renameat2
            args = (-100, os.fsencode(source), -100, os.fsencode(target), ctypes.c_uint(1))  # NOREPLACE
        else:
            return False
    except (OSError, AttributeError):
        return False
    if call(*args) == 0:
        return True
    code = ctypes.get_errno()
    if code == errno.EEXIST:
        raise FileExistsError(code, os.strerror(code), str(target))
    return False


def _replace_verified(staged, target, expected, stage, record=None, move=False):
    """Replace ``target`` with ``staged`` only if it is still ``expected``.

    The current file is first renamed into the private stage folder (atomic)
    under a name that carries the digest it must have, then checked there.
    Anything other than the expected file is put back. The verified file is
    deleted with the stage only once the new file is published; if this
    process dies first, the next publish's sweep restores or keeps it.
    """
    if expected is None:
        try:
            _create_exclusive(staged, target, move)
        except FileExistsError:
            raise FileExistsError(errno.EEXIST, "Output changed during conversion", str(target)) from None
        return
    prior = record.prior if record is not None and isinstance(record.prior, str) else None
    if prior is not None and not re.fullmatch(r"[0-9a-f]{64}", prior):
        prior = None   # a manifest value is only ever used in a name when it is a digest
    aside_name = f".replaced-{prior}-{Path(target).name}" if prior else f".replaced-{Path(target).name}"
    aside = Path(getattr(stage, "path", stage)) / aside_name
    try:
        os.rename(target, aside)
    except FileNotFoundError:
        raise FileExistsError(errno.EEXIST, "Output changed during conversion", str(target)) from None
    if (not _is_regular(aside) or file_identity(aside) != tuple(expected)
            or (record is not None and not record.matches(aside))):
        _put_back(aside, target)
        _discard_link(aside)
        raise FileExistsError(errno.EEXIST, "Output changed during conversion", str(target))
    try:
        _create_exclusive(staged, target, move)
    except BaseException:
        _put_back(aside, target)
        _discard_link(aside)
        raise
    verified = getattr(stage, "verified", None)
    if verified is not None:
        verified.add(aside_name)


def _discard_link(aside):
    """Drop the stage's name for a file that :func:`_put_back` linked back (now a second link)."""
    try:
        if _is_regular(aside) and os.lstat(aside).st_nlink > 1:
            os.unlink(aside)
    except FileNotFoundError:
        pass


def _put_back(aside, target):
    """Return a file moved aside to ``target`` (or a numbered name beside it,
    if something else has appeared there meanwhile). Nothing is replaced."""
    for candidate in numbered_paths(Path(target)):
        try:
            os.link(aside, candidate, follow_symlinks=False)
            return candidate
        except FileExistsError:
            continue
        except OSError:
            # No hard links here (exFAT, folders): rename to a free name.
            if os.path.lexists(candidate):
                continue
            os.rename(aside, candidate)
            return candidate


def _create_exclusive(staged, candidate, move=False):
    """Publish staged at candidate without ever replacing an existing file.

    With ``move``, first try an atomic no-replace rename. Otherwise prefer a
    hard link (atomic). Filesystems such as exFAT, FAT32 and some SMB shares
    refuse links; there, copy into a file opened with O_EXCL instead.
    """
    if move and _rename_noreplace(staged, candidate):
        return
    try:
        os.link(staged, candidate)
        return
    except FileExistsError:
        raise
    except OSError:
        pass  # links unsupported here: fall back to an exclusive create
    with open(candidate, "xb") as out:
        try:
            with open(staged, "rb") as src:
                shutil.copyfileobj(src, out)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            try:
                os.unlink(candidate)
            except OSError:
                pass
            raise


class ExportManager:
    """Handles exporting to different formats."""

    @staticmethod
    def to_html(markdown_content, output_path):
        """Convert markdown to HTML."""
        try:
            import markdown as md
            html = md.markdown(markdown_content, extensions=['tables', 'fenced_code'])

            # Wrap in basic HTML document
            full_html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>Converted Document</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
               max-width: 800px; margin: 40px auto; padding: 0 20px; line-height: 1.6; }}
        table {{ border-collapse: collapse; width: 100%; margin: 20px 0; }}
        th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
        th {{ background-color: #f5f5f5; }}
        code {{ background-color: #f5f5f5; padding: 2px 6px; border-radius: 3px; }}
        pre {{ background-color: #f5f5f5; padding: 15px; border-radius: 5px; overflow-x: auto; }}
        img {{ max-width: 100%; height: auto; }}
    </style>
</head>
<body>
{html}
</body>
</html>"""

            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(full_html)
            return True
        except Exception as e:
            raise Exception(f"HTML export failed: {str(e)}")

    @staticmethod
    def to_docx(markdown_content, output_path):
        """Convert markdown to DOCX."""
        Document = get_docx()
        if not Document:
            raise Exception("python-docx is required for DOCX export. Install with: pip install python-docx")

        try:
            doc = Document()

            lines = markdown_content.split('\n')
            for line in lines:
                line = line.strip()
                if not line:
                    continue

                # Headers
                if line.startswith('### '):
                    doc.add_heading(line[4:], level=3)
                elif line.startswith('## '):
                    doc.add_heading(line[3:], level=2)
                elif line.startswith('# '):
                    doc.add_heading(line[2:], level=1)
                elif line.startswith('---'):
                    doc.add_paragraph('─' * 50)
                elif line.startswith('- ') or line.startswith('* '):
                    doc.add_paragraph(line[2:], style='List Bullet')
                elif re.match(r'^\d+\. ', line):
                    doc.add_paragraph(re.sub(r'^\d+\. ', '', line), style='List Number')
                else:
                    # Handle bold and italic
                    p = doc.add_paragraph()
                    # Simple approach - just add text
                    clean_text = re.sub(r'\*{1,3}([^*]+)\*{1,3}', r'\1', line)
                    p.add_run(clean_text)

            doc.save(output_path)
            return True
        except Exception as e:
            raise Exception(f"DOCX export failed: {str(e)}")

    @staticmethod
    def to_txt(markdown_content, output_path):
        """Convert markdown to plain text."""
        try:
            # Remove markdown formatting
            text = markdown_content
            text = re.sub(r'^#{1,6}\s+', '', text, flags=re.MULTILINE)  # Headers
            text = re.sub(r'\*{1,3}([^*]+)\*{1,3}', r'\1', text)  # Bold/italic
            text = re.sub(r'`([^`]+)`', r'\1', text)  # Inline code
            text = re.sub(r'!\[([^\]]*)\]\([^)]+\)', r'[Image: \1]', text)  # Images
            text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)  # Links
            text = re.sub(r'^[-*]\s+', '  * ', text, flags=re.MULTILINE)  # Lists
            text = re.sub(r'^\|.*\|$', '', text, flags=re.MULTILINE)  # Tables

            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(text)
            return True
        except Exception as e:
            raise Exception(f"TXT export failed: {str(e)}")


