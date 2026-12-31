"""Caller-owned AI checkpoint stores.

``doc2md.convert`` never persists anything itself. A caller that wants to
resume AI cleanup after a crash passes ``ConvertOptions(checkpoint_store=...)``:
any object with ``load() -> dict | None`` and ``save(state: dict)``. The core
calls ``save`` after each completed AI chunk and ``load`` once at the start.

:class:`FileCheckpointStore` is the v2 file layout used by the Flask job
folders (``<folder>/checkpoint.json``). It pins a real private folder by
descriptor, stages each write in a private, exclusively created temporary
file and renames it into place, so neither a planted link at a fixed name nor
a folder swapped for a link can redirect a read or a write.
"""
from __future__ import annotations

import json
import os
import secrets
import stat
import tempfile
from pathlib import Path
from typing import Optional, Protocol


class CheckpointStore(Protocol):
    def load(self) -> Optional[dict]: ...

    def save(self, state: dict) -> None: ...


class MemoryCheckpointStore:
    """Keeps the last checkpoint in memory (tests, MCP job stores)."""

    def __init__(self, state: Optional[dict] = None):
        self.state = state
        self.saves = 0

    def load(self):
        return self.state

    def save(self, state):
        self.state = json.loads(json.dumps(state))
        self.saves += 1


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_PINNED = hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd and os.rename in os.supports_dir_fd


def _is_empty(folder) -> bool:
    if folder is None:
        return True
    if isinstance(folder, bytes):
        folder = folder.decode(errors="replace")
    return isinstance(folder, str) and not folder.strip()


class FileCheckpointStore:
    """``checkpoint.json`` in a caller-owned folder (the v2 job layout).

    The folder must be a real, private folder: not a link, owned by this user
    and not writable by group or others. It is opened once (``O_NOFOLLOW``)
    and pinned by that descriptor; every later read and write is relative to
    it and never follows a link, so swapping the folder or the file for a link
    redirects nothing. An empty folder name is refused (it is never the
    working directory).
    """

    NAME = "checkpoint.json"

    def __init__(self, folder):
        if _is_empty(folder):
            raise ValueError("Checkpoint folder must be a non-empty path")
        self.folder = Path(folder)
        self.path = self.folder / self.NAME
        self._fd = None

    def _pin(self, create):
        """The pinned folder descriptor, or None if the folder does not exist yet."""
        if self._fd is not None:
            return self._fd
        if create and not os.path.lexists(self.folder):
            self.folder.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.mkdir(self.folder, 0o700)
            except FileExistsError:
                pass
        try:
            fd = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW)
        except FileNotFoundError:
            if create:
                raise
            return None
        except OSError as error:  # ELOOP (a link), ENOTDIR
            raise ValueError("Checkpoint folder must be a real folder, not a link") from error
        info = os.fstat(fd)
        owner_ok = not hasattr(os, "geteuid") or info.st_uid == os.geteuid()
        if not owner_ok or info.st_mode & 0o022:
            os.close(fd)
            raise ValueError("Checkpoint folder must be private (owned by you, not group or world writable)")
        self._fd = fd
        return fd

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def load(self):
        if not _PINNED:
            return self._load_by_path()
        try:
            folder = self._pin(create=False)
        except ValueError:
            return None
        if folder is None:
            return None
        try:
            fd = os.open(self.NAME, os.O_RDONLY | _NOFOLLOW, dir_fd=folder)
        except OSError:
            return None
        try:
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return None
                state = json.loads(stream.read().decode("utf-8"))
        except (OSError, ValueError):
            return None
        return state if isinstance(state, dict) else None

    def save(self, state):
        payload = json.dumps(state)
        if not _PINNED:
            return self._save_by_path(payload)
        folder = self._pin(create=True)
        # Exclusive, 0600, random name, relative to the pinned folder; the
        # rename replaces a link at checkpoint.json instead of following it.
        staged = f".checkpoint-{secrets.token_hex(8)}.tmp"
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
            os.rename(staged, self.NAME, src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException:
            try:
                os.unlink(staged, dir_fd=folder)
            except OSError:
                pass
            raise

    # Platforms without dir_fd support (Windows): path-based, links refused.
    def _load_by_path(self):
        if self.folder.is_symlink() or self.path.is_symlink() or not self.path.is_file():
            return None
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return state if isinstance(state, dict) else None

    def _save_by_path(self, payload):
        if self.folder.is_symlink():
            raise ValueError("Checkpoint folder must be a real folder, not a link")
        if not self.folder.is_dir():
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, staged = tempfile.mkstemp(prefix=".checkpoint-", suffix=".tmp", dir=self.folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
            os.replace(staged, self.path)
        except BaseException:
            try:
                os.unlink(staged)
            except OSError:
                pass
            raise
