"""Cross-process CPU slots: a machine-wide cap on busy page workers.

A slot is an advisory ``flock`` on one of ``count`` files in a private
folder. Several MCP jobs (or a web conversion next to a CLI run) each have
their own page-worker pool; every window first takes a slot, so the total
number of windows being converted at once never exceeds ``count``. The OS
releases a slot when its holder exits, even on SIGKILL.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def default_workers(reserve: int = 2) -> int:
    """Cores minus a reserve (``DOC2MD_PAGE_WORKERS`` overrides), at least 1."""
    value = os.environ.get("DOC2MD_PAGE_WORKERS")
    if value:
        try:
            return max(1, int(value))
        except ValueError:
            pass
    return max(1, (os.cpu_count() or 2) - reserve)


class SlotPool:
    def __init__(self, folder, count: int):
        self.folder, self.count = str(folder), max(1, int(count))

    def _ensure(self):
        path = Path(self.folder)
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
        if (path.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise PermissionError("Slot folder must be private")

    def acquire(self, cancelled=lambda: False, poll=0.05):
        """Block until a slot is free; return its descriptor (or None if cancelled)."""
        import fcntl
        self._ensure()
        while True:
            for index in range(self.count):
                fd = os.open(os.path.join(self.folder, f"slot-{index}"),
                             os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fd
                except OSError:
                    os.close(fd)
            if cancelled():
                return None
            time.sleep(poll)

    @staticmethod
    def release(fd):
        if fd is not None:
            os.close(fd)
