"""Caller-owned AI checkpoint stores.

``doc2md.convert`` never persists anything itself. A caller that wants to
resume AI cleanup after a crash passes ``ConvertOptions(checkpoint_store=...)``:
any object with ``load() -> dict | None`` and ``save(state: dict)``. The core
calls ``save`` after each completed AI chunk and ``load`` once at the start.

:class:`FileCheckpointStore` is the v2 file layout used by the Flask job
folders (``<folder>/checkpoint.json``). It stages each write in a private,
exclusively created temporary file and renames it into place, so a planted
link at a fixed name cannot redirect the write.
"""
from __future__ import annotations

import json
import os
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


class FileCheckpointStore:
    """``checkpoint.json`` in a caller-owned folder (the v2 job layout)."""

    NAME = "checkpoint.json"

    def __init__(self, folder):
        self.folder = Path(folder)
        self.path = self.folder / self.NAME

    def load(self):
        if self.path.is_symlink() or not self.path.is_file():
            return None
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return state if isinstance(state, dict) else None

    def save(self, state):
        if not self.folder.is_dir():
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = json.dumps(state)
        # mkstemp: O_CREAT|O_EXCL, mode 0600, random name. os.replace renames
        # over a link at checkpoint.json instead of following it.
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
