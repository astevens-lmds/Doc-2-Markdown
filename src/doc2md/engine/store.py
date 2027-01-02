"""Private, durable page checkpoints.

Layout under a caller-owned root (``doc2md`` itself never picks one)::

    root/                         0700, owned by this user, never a link
      <key>/                      one conversion: sha256(source digest, options, engine version)
        manifest.json             source SHA-256, page count, triage, route
        w000001-000032.json       one window: its pages' Markdown (plaintext derived data)
        .lock                     held (flock) while a conversion uses this key

Every file is created exclusively with mode 0600 under a random name relative
to a pinned folder descriptor, fsynced and renamed into place, so a crash
leaves either the previous state or the new one and a planted link is never
followed. Reads refuse links, hard links and files owned by someone else.
Checkpoints are plaintext derived data: they follow the retention setting
(:meth:`PageCheckpointStore.sweep`), are removed by :meth:`RunFolder.discard`
once the caller has published the result, and are deleted with the owning
job by the CLI, MCP and web front ends.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import secrets
import stat
import time
import weakref
from pathlib import Path
from typing import Optional

from .. import _safe_files as fs
from .model import ENGINE_VERSION, PageResult

_NOFOLLOW = fs.NOFOLLOW
_DIRECTORY = fs.DIRECTORY
_WINDOW = re.compile(r"w(\d{6,7})-(\d{6,7})\.json")
_KEY = re.compile(r"[0-9a-f]{64}")


def checkpoint_key(source_sha256: str, fingerprint: dict) -> str:
    """Key of one conversion: the source bytes, page-affecting options, engine version."""
    identity = json.dumps([ENGINE_VERSION, source_sha256, fingerprint], sort_keys=True)
    return hashlib.sha256(identity.encode()).hexdigest()


def window_checkpoint_key(tier: str, route: str, engine: str, model_revision: str = "") -> str:
    """Key of one window: tier, planned route, actual engine, and Docling model revision.

    If a model revision or route changes, the key changes and the window is
    reconverted instead of mixing results across models or routes.
    """
    identity = json.dumps([ENGINE_VERSION, tier, route, engine, model_revision], sort_keys=True)
    return hashlib.sha256(identity.encode()).hexdigest()


def _open_private_dir(path, *, dir_fd=None, create=True):
    """Open (creating 0700 if asked) a real, private folder; return its descriptor."""
    if create:
        try:
            fs.mkdir(path, 0o700, dir_fd=dir_fd)
        except FileExistsError:
            pass
    fd = fs.open(path, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=dir_fd)
    info = fs.fstat(fd)
    if (not stat.S_ISDIR(info.st_mode) or not fs.private(fd, info)):
        fs.close(fd)
        raise PermissionError(errno.EPERM, "Checkpoint folder must be private (0700, owned by you)"
                              + (f" ({path}). {fs.PRIVATE_FOLDER_HINT}" if fs.WINDOWS else ""))
    return fd


def _remove_tree(fd_parent, name):
    """Delete a checkpoint folder: regular files only, never through a link."""
    try:
        fd = fs.open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=fd_parent)
    except OSError:
        return False
    try:
        for entry in sorted(fs.listdir(fd), key=lambda name: name == ".lock"):
            # Entries may vanish meanwhile: on exFAT, deleting .lock also removes
            # its AppleDouble sidecar ._.lock.
            try:
                info = fs.stat_at(entry, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                    fs.unlink(entry, dir_fd=fd)
            except FileNotFoundError:
                continue
    finally:
        fs.close(fd)
    try:
        fs.rmdir(name, dir_fd=fd_parent)
        return True
    except OSError:
        return False


def _remove_scratch_tree(fd_parent, name):
    """Delete a private worker scratch folder recursively, never following symlinks.

    Workers can create subdirectories inside scratch (for example PyTorch's
    ``torchinductor`` cache); every child directory is opened with ``O_NOFOLLOW``
    before recursing so planted symlinks are unlinked rather than traversed.
    """
    try:
        fd = fs.open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=fd_parent)
    except OSError:
        return False
    try:
        for entry in sorted(fs.listdir(fd), key=lambda name: name == ".lock"):
            try:
                info = fs.stat_at(entry, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode) and not fs.reparse(info):
                    _remove_scratch_tree(fd, entry)
                elif stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                    fs.unlink(entry, dir_fd=fd)
            except FileNotFoundError:
                continue
    finally:
        fs.close(fd)
    try:
        fs.rmdir(name, dir_fd=fd_parent)
        return True
    except OSError:
        return False


class StaleCheckpoint(OSError):
    """The checkpoint folder was removed while it was being opened: open the key again."""


class RunFolder:
    """The checkpoint folder of one conversion (one key)."""

    def __init__(self, store: "PageCheckpointStore", key: str, fd: int, temporary: bool = False):
        self.store, self.key, self.fd, self.temporary = store, key, fd, temporary
        self._lock_fd = None
        self.discarded = False
        self.finalized = set()

    # -- locking: one live conversion per key (two MCP jobs on one file share pages, not writes)
    def lock(self, wait=True):
        """Take this key's lock. Raises :class:`StaleCheckpoint` if the folder was
        removed meanwhile (open the key again), BlockingIOError if it is in use."""
        if self._lock_fd is None:
            try:
                self._lock_fd = fs.open(".lock", os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600, dir_fd=self.fd)
            except FileNotFoundError:
                raise StaleCheckpoint(getattr(errno, "ESTALE", errno.ENOENT), "Checkpoint folder was removed") from None
        try:
            fs.lock(self._lock_fd, wait=wait)
        except OSError:
            self.unlock()
            raise
        # The lock counts only if it is this key's live lock file in this key's live folder:
        # a cleanup that held the lock may have removed both just before we got it.
        try:
            live = (fs.stat_at(".lock", dir_fd=self.fd, follow_symlinks=False).st_ino == fs.fstat(self._lock_fd).st_ino
                    and fs.stat_at(self.key, dir_fd=self.store._pin(), follow_symlinks=False).st_ino
                    == fs.fstat(self.fd).st_ino)
        except FileNotFoundError:
            live = False
        if not live:
            self.unlock()
            raise StaleCheckpoint(getattr(errno, "ESTALE", errno.ENOENT), "Checkpoint folder was removed")

    def unlock(self):
        if self._lock_fd is not None:
            fs.close(self._lock_fd)
            self._lock_fd = None

    # -- files
    def write_json(self, name: str, data) -> None:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        staged = f".tmp-{secrets.token_hex(8)}"
        fd = fs.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=self.fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            fs.replace(staged, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            if not fs.WINDOWS:  # Windows flushes the file, not a directory descriptor
                os.fsync(self.fd)
        except BaseException:
            try:
                fs.unlink(staged, dir_fd=self.fd)
            except OSError:
                pass
            raise

    def read_json(self, name: str):
        try:
            fd = fs.open(name, os.O_RDONLY | _NOFOLLOW | fs.NONBLOCK, dir_fd=self.fd)
        except OSError:
            return None
        try:
            with os.fdopen(fd, "rb") as stream:
                info = fs.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not fs.private(fd, info)):
                    return None
                return json.loads(stream.read().decode("utf-8"))
        except (OSError, ValueError):
            return None

    def names(self):
        try:
            return fs.listdir(self.fd)
        except OSError:
            return []

    # -- windows
    @staticmethod
    def window_name(first: int, last: int) -> str:
        return f"w{first:06d}-{last:06d}.json"

    def save_window(self, first, last, pages, warnings, engine, *, tier: str = "",
                    route: str = "", model_revision: str = ""):
        route = route or engine
        wkey = window_checkpoint_key(tier, route, engine, model_revision)
        self.write_json(self.window_name(first, last), {
            "key": self.key, "first": first, "last": last,
            "engine": engine, "tier": tier, "route": route,
            "model_revision": model_revision, "window_key": wkey,
            "warnings": list(warnings),
            "pages": [page.to_json() for page in pages]})

    def save_final(self, name, loaded):
        # Raw windows stay immutable. A resumed job recomputes repetitions
        # against the new neighbours if a failed window had to be retried.
        first, last, engine, pages, warnings = loaded
        self.write_json("final-" + name, dict(key=self.key, first=first, last=last, engine=engine,
                                              pages=[p.to_json() for p in pages], warnings=warnings))
        self.finalized.add(name)

    def load_window(self, name):
        """``(first, last, engine, pages, warnings)`` or None if missing or invalid."""
        match = _WINDOW.fullmatch(name)
        data = self.read_json("final-" + name if name in self.finalized else name)
        if not match or not isinstance(data, dict) or data.get("key") != self.key:
            return None
        first, last = int(match[1]), int(match[2])
        try:
            pages = [PageResult.from_json(item) for item in data.get("pages", [])]
        except ValueError:
            return None
        warnings = data.get("warnings", [])
        if ([page.number for page in pages] != list(range(first, last + 1)) or data.get("first") != first
                or data.get("last") != last or not isinstance(warnings, list)
                or not all(isinstance(w, str) for w in warnings) or not isinstance(data.get("engine"), str)):
            return None
        return first, last, data["engine"], pages, warnings

    def windows(self):
        """Valid saved windows: ``{(first, last): window_key}`` (or legacy engine string)."""
        found = {}
        for name in self.names():
            match = _WINDOW.fullmatch(name)
            if match:
                data = self.read_json(name)
                if isinstance(data, dict) and data.get("key") == self.key and isinstance(data.get("engine"), str):
                    wkey = data.get("window_key") or data["engine"]
                    found[(int(match[1]), int(match[2]))] = wkey
        return found

    def remove_windows(self):
        for name in self.names():
            if _WINDOW.fullmatch(name):
                try:
                    fs.unlink(name, dir_fd=self.fd)
                except OSError:
                    pass

    def discard(self):
        """Delete this conversion's checkpoints (after the caller published).

        The folder is removed while this run still holds its lock, so another
        conversion of the same key can never start writing into it first.
        If the lock cannot be had (another live conversion), nothing is removed.
        """
        if self.discarded:
            return
        self.discarded = True
        try:
            if self._lock_fd is None:
                self.lock(wait=False)
            elif not fs.WINDOWS:
                fs.lock(self._lock_fd, wait=False)
            held = True
        except OSError:
            held = False
        try:
            if held:
                if fs.WINDOWS:
                    fs.close(self.fd)
                self.store._remove(self.key)
        finally:
            self.unlock()
            try:
                fs.close(self.fd)
            except OSError:
                pass

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def close(self):
        self.unlock()
        if not self.discarded:
            try:
                fs.close(self.fd)
            except OSError:
                pass
            self.discarded = True


class PageCheckpointStore:
    """A private folder of page checkpoints, pinned by descriptor."""

    def __init__(self, root, *, retention_days: Optional[int] = None):
        self.root = Path(root)
        self.retention_days = retention_days
        self.temporary = False
        self._fd = None

    def _pin(self):
        if self._fd is None:
            parent = self.root.parent
            fs.makedirs(parent)
            self._fd = _open_private_dir(str(self.root))
        return self._fd

    def open(self, key: str) -> RunFolder:
        if not _KEY.fullmatch(key):
            raise ValueError("Invalid checkpoint key")
        root = self._pin()
        self.sweep()
        return RunFolder(self, key, _open_private_dir(key, dir_fd=root), self.temporary)

    # -- scratch: private temporary files of page workers (OCR images, for example)
    def scratch(self):
        """A new private scratch folder for page workers: ``(path, lock fd)``.

        The caller holds the lock while workers run and passes the lock fd to
        :meth:`remove_scratch` afterwards. A folder whose owner was killed
        (its lock is free) is removed by the next :meth:`sweep_scratch`.
        """
        root = self._pin()
        self.sweep_scratch()
        name = f".scratch-{secrets.token_hex(8)}"
        fs.mkdir(name, 0o700, dir_fd=root)
        fd = _open_private_dir(name, dir_fd=root, create=False)
        try:
            lock = fs.open(".lock", os.O_RDWR | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=fd)
            fs.lock(lock)
        finally:
            fs.close(fd)
        return self.root / name, lock

    def remove_scratch(self, path, lock):
        try:
            _remove_scratch_tree(self._pin(), Path(path).name)
        finally:
            fs.close(lock)

    def sweep_scratch(self) -> int:
        """Remove scratch folders whose owner is gone (their lock is free)."""
        removed = 0
        try:
            names = [n for n in fs.listdir(self._pin()) if n.startswith(".scratch-")]
        except OSError:
            return 0
        for name in names:
            try:
                fd = fs.open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=self._pin())
            except OSError:
                continue
            try:
                lock = fs.open(".lock", os.O_RDWR | _NOFOLLOW, dir_fd=fd)
            except OSError:
                lock = None
            try:
                if lock is not None:
                    fs.lock(lock, wait=False)
                if fs.WINDOWS:
                    fs.close(fd)
                removed += _remove_scratch_tree(self._pin(), name)
            except OSError:
                pass  # a live conversion's scratch
            finally:
                if lock is not None:
                    fs.close(lock)
                fs.close(fd)
        return removed

    def exists(self, key: str) -> bool:
        try:
            return stat.S_ISDIR(fs.stat_at(key, dir_fd=self._pin(), follow_symlinks=False).st_mode)
        except OSError:
            return False

    def keys(self):
        try:
            return sorted(name for name in fs.listdir(self._pin()) if _KEY.fullmatch(name))
        except OSError:
            return []

    def _remove(self, key):
        if self._fd is not None:
            _remove_tree(self._fd, key)

    def purge(self) -> int:
        """Delete every checkpoint not in use. Returns the number removed."""
        removed = 0
        for key in self.keys():
            if self._remove_if_idle(key):
                removed += 1
        return removed

    def _remove_if_idle(self, key, older_than=None):
        try:
            fd = fs.open(key, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=self._pin())
        except OSError:
            return False
        try:
            if older_than is not None and fs.fstat(fd).st_mtime >= older_than:
                return False
            try:
                lock = fs.open(".lock", os.O_RDWR | _NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                lock = None
            except OSError:
                return False
            try:
                if lock is not None:
                    try:
                        fs.lock(lock, wait=False)
                    except OSError:
                        return False  # a live conversion
                if fs.WINDOWS:
                    fs.close(fd)
                return _remove_tree(self._pin(), key)
            finally:
                if lock is not None:
                    fs.close(lock)
        finally:
            fs.close(fd)

    def sweep(self) -> int:
        """Apply retention: delete idle checkpoints older than ``retention_days``."""
        days = self.retention_days
        if type(days) is not int or not 1 <= days <= 365:
            return 0
        cutoff = time.time() - days * 86400
        return sum(1 for key in self.keys() if self._remove_if_idle(key, older_than=cutoff))

    def close(self):
        if self._fd is not None:
            fs.close(self._fd)
            self._fd = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class TemporaryPageStore(PageCheckpointStore):
    """Private spool for callers without a store: removed when the result is released or collected."""

    def __init__(self):
        super().__init__(fs.mkdtemp(prefix="doc2md-pages-"))
        self.temporary = True
        self._finalizer = weakref.finalize(self, _remove_temporary, str(self.root))

    def _pin(self):
        if self._fd is None:
            self._fd = _open_private_dir(str(self.root), create=False)
        return self._fd

    def remove(self):
        self.close()
        self._finalizer()


def _remove_temporary(root):
    import shutil
    shutil.rmtree(root, ignore_errors=True)


def default_retention_days() -> Optional[int]:
    """The user's retention setting, or None (never delete) if it cannot be read."""
    try:
        from .. import config
        days = config.load_config()["retention_days"]
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return None
    return days if type(days) is int and 1 <= days <= 365 else None
